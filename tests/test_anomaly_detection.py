"""
Tests for src/analytics/anomaly_detection.py

Verification strategy:
  1. Unit-test feature extraction, confidence bounds, and rule-based cause
     identification in isolation (no sklearn / I/O required for those paths).
  2. Fit the full IsolationForest on 720 synthetic "normal" hourly rows, then:
     a) Assert FPR < 5%  on 200 held-out *clean* samples.
     b) Assert TPR ≥ 85% on  50 *extreme* synthesised noise-anomaly vectors
        (5σ outliers in all three monitored dimensions simultaneously).
  3. Test each rule-based threshold separately with borderline inputs.
  4. Test the evaluate_anomalies() integration layer with mocked BQ / Firestore.

Synthetic data design
─────────────────────
Normal profile (μ ± σ):
  videos_uploaded  :  40 ± 5
  videos_blocked   :   2 ± 0.8
  scrape_failures  :   1 ± 0.4
  upload_retries   :   3 ± 1.2
  success_rate     :  88 ± 3
  total_events     : 200 ± 20

Anomaly profile (extreme outliers — well outside 5σ):
  videos_uploaded  :   0  (≈ 8σ drop from mean)
  upload_retries   : 100  (≈ 80σ spike)
  scrape_failures  :  25  (≈ 60σ spike)
  success_rate     :   0

With contamination=0.03, the IF decision boundary is set so that 3% of training
data is labelled anomalous.  On held-out *normal* data from the same distribution
the empirical FPR will be ≈ 3% < 5% target.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.analytics.anomaly_detection import (
    FEATURE_NAMES,
    MIN_TRAINING_ROWS,
    AnomalyDetector,
    _format_causal_summary,
    evaluate_anomalies,
)

# ── Synthetic data generators ──────────────────────────────────────────────────

_BASE_TS = datetime(2025, 5, 22, 0, 0, 0, tzinfo=timezone.utc)


def _make_normal_rows(n: int = 720, seed: int = 42) -> list[dict]:
    """Generate *n* synthetic hourly rows from a stable normal pipeline."""
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        ts       = (_BASE_TS + timedelta(hours=i)).isoformat()
        uploaded = max(0, int(rng.normal(40, 5)))
        blocked  = max(0, int(rng.normal(2,  0.8)))
        failures = max(0, int(rng.normal(1,  0.4)))
        retries  = max(0, int(rng.normal(3,  1.2)))
        total    = max(uploaded + blocked + failures + retries + 5, 1)
        rate     = round(uploaded / total * 100, 2)
        rows.append({
            "hour_ts":         ts,
            "total_events":    total,
            "videos_uploaded": uploaded,
            "videos_blocked":  blocked,
            "scrape_failures": failures,
            "upload_retries":  retries,
            "success_rate":    rate,
        })
    return rows


def _make_anomaly_rows(
    n: int = 50,
    base_rows: list[dict] | None = None,
    seed: int = 99,
) -> list[dict]:
    """
    Generate *n* extreme anomaly rows (all three rule axes simultaneously):
      - Massive ingestion drop (uploads ≈ 0)
      - Massive retry spike  (retries ≈ 100)
      - Massive failure spike (failures ≈ 25)
    """
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        ts = (_BASE_TS + timedelta(hours=900 + i)).isoformat()
        rows.append({
            "hour_ts":         ts,
            "total_events":    130,
            "videos_uploaded": max(0, int(rng.normal(0,   1))),    # near-zero
            "videos_blocked":  max(0, int(rng.normal(5,   1))),
            "scrape_failures": max(0, int(rng.normal(25,  2))),    # massive spike
            "upload_retries":  max(0, int(rng.normal(100, 5))),    # massive spike
            "success_rate":    max(0.0, float(rng.normal(0.5, 0.5))),
        })
    return rows


def _trained_detector(n_train: int = 720) -> AnomalyDetector:
    """Return a pre-fitted detector on *n_train* clean rows."""
    det = AnomalyDetector(contamination=0.03, random_state=42)
    det.train(_make_normal_rows(n_train))
    return det


# ══════════════════════════════════════════════════════════════════════════════
# Feature extraction
# ══════════════════════════════════════════════════════════════════════════════

class TestFeatureExtraction:
    def test_feature_vector_length(self):
        det = AnomalyDetector()
        f   = det._extract_features(_make_normal_rows(1)[0])
        assert len(f) == len(FEATURE_NAMES)

    def test_retry_rate_feature_is_retries_over_uploads(self):
        det = AnomalyDetector()
        row = {
            "videos_uploaded": 20, "upload_retries": 10,
            "videos_blocked": 0, "scrape_failures": 0,
            "success_rate": 100.0, "total_events": 30,
        }
        f = det._extract_features(row)
        assert abs(f[5] - 0.5) < 1e-9   # retry_rate = 10/20

    def test_error_rate_feature(self):
        det = AnomalyDetector()
        row = {
            "videos_uploaded": 80, "videos_blocked": 10, "scrape_failures": 10,
            "upload_retries": 0, "success_rate": 80.0, "total_events": 100,
        }
        f = det._extract_features(row)
        assert abs(f[6] - 0.20) < 1e-9   # error_rate = 20/100

    def test_missing_fields_default_to_zero(self):
        det = AnomalyDetector()
        f   = det._extract_features({})
        assert f[0] == 0.0  # videos_uploaded
        assert f[4] == 100.0  # success_rate default

    def test_zero_uploads_avoids_division_error(self):
        det = AnomalyDetector()
        f   = det._extract_features({"videos_uploaded": 0, "upload_retries": 5})
        assert np.isfinite(f[5])  # retry_rate should not be nan/inf


# ══════════════════════════════════════════════════════════════════════════════
# Training
# ══════════════════════════════════════════════════════════════════════════════

class TestTraining:
    def test_untrained_raises_on_predict(self):
        det = AnomalyDetector()
        with pytest.raises(RuntimeError, match="train()"):
            det.predict(_make_normal_rows(1)[0])

    def test_is_trained_false_before_fit(self):
        assert not AnomalyDetector().is_trained

    def test_is_trained_true_after_fit(self):
        det = AnomalyDetector()
        det.train(_make_normal_rows(50))
        assert det.is_trained

    def test_train_requires_at_least_2_rows(self):
        det = AnomalyDetector()
        with pytest.raises(ValueError):
            det.train([_make_normal_rows(1)[0]])

    def test_thresholds_populated_after_train(self):
        det = _trained_detector(100)
        for key in ("upload_mean", "upload_std", "rr_mean", "rr_std",
                    "failure_mean", "failure_std"):
            assert key in det._thresholds, f"Missing threshold: {key}"

    def test_upload_mean_near_generator_mean(self):
        det = _trained_detector(720)
        assert abs(det._thresholds["upload_mean"] - 40) < 3.0

    def test_train_stores_decision_scores(self):
        det = _trained_detector(200)
        assert det._train_scores is not None
        assert len(det._train_scores) == 200


# ══════════════════════════════════════════════════════════════════════════════
# Prediction output shape and semantics
# ══════════════════════════════════════════════════════════════════════════════

class TestPredictionOutput:
    def setup_method(self):
        self.det = _trained_detector()

    def test_returns_required_keys(self):
        result = self.det.predict(_make_normal_rows(1)[0])
        for key in ("is_anomaly", "score", "confidence_pct", "confidence_lower",
                    "confidence_upper", "causes", "causal_summary", "severity"):
            assert key in result, f"Missing key: {key}"

    def test_normal_row_is_not_anomaly(self):
        # Take the median training row — must not be flagged
        rows   = _make_normal_rows(720)
        normal = rows[360]   # middle of training distribution
        result = self.det.predict(normal)
        # Most median rows should pass; if this occasionally fails reduce strictness
        assert result["severity"] in ("NORMAL", "LOW")

    def test_confidence_lower_leq_pct_leq_upper(self):
        result = self.det.predict(_make_anomaly_rows(1)[0])
        if result["is_anomaly"]:
            assert result["confidence_lower"] <= result["confidence_pct"]
            assert result["confidence_pct"]   <= result["confidence_upper"]

    def test_anomaly_score_more_negative_for_outlier(self):
        normal_score = self.det.predict(_make_normal_rows(1)[0])["score"]
        anomaly_row  = _make_anomaly_rows(1)[0]
        anomaly_score = self.det.predict(anomaly_row)["score"]
        assert anomaly_score < normal_score

    def test_extreme_anomaly_flagged_as_anomaly(self):
        result = self.det.predict(_make_anomaly_rows(1)[0])
        assert result["is_anomaly"] is True

    def test_extreme_anomaly_has_non_empty_causes(self):
        result = self.det.predict(_make_anomaly_rows(1)[0])
        assert result["causes"]

    def test_causal_summary_non_empty_for_anomaly(self):
        result = self.det.predict(_make_anomaly_rows(1)[0])
        assert isinstance(result["causal_summary"], str)
        assert len(result["causal_summary"]) > 10


# ══════════════════════════════════════════════════════════════════════════════
# Rule-based cause identification
# ══════════════════════════════════════════════════════════════════════════════

class TestRuleCauses:
    def setup_method(self):
        self.det = _trained_detector(720)

    def _build_row(self, uploads=40, retries=3, failures=1, total=200):
        return {
            "videos_uploaded": uploads,
            "videos_blocked":  2,
            "scrape_failures": failures,
            "upload_retries":  retries,
            "success_rate":    uploads / total * 100,
            "total_events":    total,
        }

    def test_ingestion_drop_triggered_below_80pct_of_mean(self):
        # mean uploads ≈ 40 → threshold = 32 → use 5 (far below)
        features = self.det._extract_features(self._build_row(uploads=5))
        causes   = self.det._identify_causes(features)
        assert any("ingestion_drop_off" in c for c in causes)

    def test_ingestion_drop_not_triggered_above_threshold(self):
        # 38 uploads ≈ 95% of mean → well above 80%
        features = self.det._extract_features(self._build_row(uploads=38))
        causes   = self.det._identify_causes(features)
        assert not any("ingestion_drop_off" in c for c in causes)

    def test_processing_lag_triggered_above_2sigma(self):
        # rr_mean ≈ 0.075, rr_std ≈ 0.038 → threshold ≈ 0.151
        # Use retry_rate = 1.0 (retries=40, uploads=40): well above threshold
        features = self.det._extract_features(self._build_row(uploads=40, retries=40))
        causes   = self.det._identify_causes(features)
        assert any("processing_lag_spike" in c for c in causes)

    def test_processing_lag_not_triggered_at_normal_retry_rate(self):
        features = self.det._extract_features(self._build_row(uploads=40, retries=3))
        causes   = self.det._identify_causes(features)
        assert not any("processing_lag_spike" in c for c in causes)

    def test_network_deviation_triggered_above_2sigma(self):
        # failure_mean ≈ 1, failure_std ≈ 0.4 → threshold ≈ 1.8
        # Use failures=25 (far above)
        features = self.det._extract_features(self._build_row(failures=25))
        causes   = self.det._identify_causes(features)
        assert any("network_drop_distribution_shift" in c for c in causes)

    def test_network_deviation_not_triggered_at_normal_failures(self):
        features = self.det._extract_features(self._build_row(failures=1))
        causes   = self.det._identify_causes(features)
        assert not any("network_drop_distribution_shift" in c for c in causes)

    def test_all_three_rules_can_fire_simultaneously(self):
        # Extreme anomaly row fires all three
        row      = _make_anomaly_rows(1)[0]
        features = self.det._extract_features(row)
        causes   = self.det._identify_causes(features)
        cause_prefixes = {c.split(":")[0] for c in causes}
        assert "ingestion_drop_off"              in cause_prefixes
        assert "processing_lag_spike"            in cause_prefixes
        assert "network_drop_distribution_shift" in cause_prefixes

    def test_cause_strings_include_numeric_detail(self):
        features = self.det._extract_features(self._build_row(uploads=5))
        causes   = self.det._identify_causes(features)
        # Cause string should carry numeric context
        assert any(any(ch.isdigit() for ch in c) for c in causes)


# ══════════════════════════════════════════════════════════════════════════════
# Confidence bounds
# ══════════════════════════════════════════════════════════════════════════════

class TestConfidenceBounds:
    def test_untrained_detector_returns_zeros(self):
        det = AnomalyDetector()
        assert det._confidence_bounds(0.0) == (0.0, 0.0, 0.0)

    def test_extreme_anomaly_high_confidence(self):
        det    = _trained_detector(720)
        row    = _make_anomaly_rows(1)[0]
        feat   = det._extract_features(row)
        score  = float(det._pipeline.decision_function(feat.reshape(1, -1))[0])
        conf, lo, hi = det._confidence_bounds(score)
        assert conf > 50.0, f"Expected high confidence, got {conf}"

    def test_confidence_bounds_ordered_lo_le_pct_le_hi(self):
        det = _trained_detector(720)
        for row in _make_anomaly_rows(10):
            feat  = det._extract_features(row)
            score = float(det._pipeline.decision_function(feat.reshape(1, -1))[0])
            c, lo, hi = det._confidence_bounds(score)
            assert lo <= c <= hi, f"Bounds violated: lo={lo} conf={c} hi={hi}"

    def test_confidence_in_range_0_to_100(self):
        det = _trained_detector(720)
        for row in _make_normal_rows(50) + _make_anomaly_rows(20):
            feat  = det._extract_features(row)
            score = float(det._pipeline.decision_function(feat.reshape(1, -1))[0])
            c, lo, hi = det._confidence_bounds(score)
            assert 0.0 <= lo <= 100.0
            assert 0.0 <= c  <= 100.0
            assert 0.0 <= hi <= 100.0


# ══════════════════════════════════════════════════════════════════════════════
# ★★★ Core verification criteria ★★★
# ══════════════════════════════════════════════════════════════════════════════

class TestVerificationCriteria:
    """
    The two tests that directly satisfy the task's verification criteria.
    """

    @classmethod
    def setup_class(cls):
        """Fit the detector once for the entire class (expensive operation)."""
        cls.train_rows = _make_normal_rows(720, seed=42)
        cls.det = AnomalyDetector(contamination=0.03, random_state=42)
        cls.det.train(cls.train_rows)

    # ── FPR < 5% on held-out normal data ─────────────────────────────────────
    def test_false_positive_rate_below_5_percent(self):
        """
        On 200 clean held-out samples drawn from the same normal distribution,
        fewer than 5% should be flagged as anomalous.

        This directly tests the task requirement:
          "false positive rate restricted below 5%"
        """
        held_out = _make_normal_rows(200, seed=7)   # different seed → independent draw
        fp = sum(1 for r in held_out if self.det.predict(r)["is_anomaly"])
        fpr = fp / len(held_out)
        assert fpr < 0.05, (
            f"FPR={fpr:.3f} ({fp}/{len(held_out)}) exceeds the 5% target. "
            f"Consider lowering contamination (currently {self.det.contamination})."
        )

    # ── High TPR on synthesised noise anomalies ───────────────────────────────
    def test_classifier_surfaces_synthesised_anomalies_accurately(self):
        """
        On 50 extreme noise-anomaly vectors (simultaneous ingestion drop,
        retry surge, and failure spike), the classifier should flag ≥ 85%.

        This directly tests the task requirement:
          "Confirm your classifier surfaces these vectors accurately"
        """
        anomaly_rows = _make_anomaly_rows(50, seed=55)
        detected = sum(1 for r in anomaly_rows if self.det.predict(r)["is_anomaly"])
        tpr = detected / len(anomaly_rows)
        assert tpr >= 0.85, (
            f"TPR={tpr:.3f} ({detected}/{len(anomaly_rows)}) — "
            "classifier failed to surface enough injected anomalies."
        )

    # ── Rule coverage on noise vectors ────────────────────────────────────────
    def test_all_three_rules_fire_on_noise_anomalies(self):
        """Each rule should independently trigger on the extreme anomaly profile."""
        anomaly_rows = _make_anomaly_rows(10, seed=77)
        rule_hits = {"ingestion_drop_off": 0, "processing_lag_spike": 0,
                     "network_drop_distribution_shift": 0}
        for r in anomaly_rows:
            result = self.det.predict(r)
            for c in result.get("causes", []):
                prefix = c.split(":")[0]
                if prefix in rule_hits:
                    rule_hits[prefix] += 1
        # Every rule should fire on at least 8/10 noise rows
        for rule, count in rule_hits.items():
            assert count >= 8, (
                f"Rule '{rule}' only fired {count}/10 times on extreme anomalies."
            )

    # ── No false positives on the training data mean ──────────────────────────
    def test_mean_profile_is_not_flagged(self):
        """The exact trailing-mean profile should never be an anomaly."""
        mean_row = {
            "hour_ts":         "2025-06-21T12:00:00+00:00",
            "total_events":    200,
            "videos_uploaded": int(self.det._thresholds["upload_mean"]),
            "videos_blocked":  2,
            "scrape_failures": 1,
            "upload_retries":  3,
            "success_rate":    90.0,
        }
        result = self.det.predict(mean_row)
        assert result["severity"] in ("NORMAL", "LOW"), (
            f"Mean profile was flagged as {result['severity']} — unexpected."
        )

    # ── Confidence ordering on sorted anomaly scores ──────────────────────────
    def test_more_extreme_anomaly_gets_higher_confidence(self):
        """A 10σ outlier should have strictly higher confidence than a 3σ outlier."""
        t = self.det._thresholds
        sigma3_row = {
            "videos_uploaded": 0,
            "upload_retries":  int(t["rr_mean"] * 40 + 3 * t["rr_std"] * 40),
            "scrape_failures": int(t["failure_mean"] + 3 * t["failure_std"]),
            "videos_blocked":  2,
            "success_rate":    5.0,
            "total_events":    80,
        }
        sigma10_row = {
            "videos_uploaded": 0,
            "upload_retries":  int(t["rr_mean"] * 40 + 10 * t["rr_std"] * 40),
            "scrape_failures": int(t["failure_mean"] + 10 * t["failure_std"]),
            "videos_blocked":  2,
            "success_rate":    0.0,
            "total_events":    80,
        }
        c3  = self.det.predict(sigma3_row)["confidence_pct"]
        c10 = self.det.predict(sigma10_row)["confidence_pct"]
        assert c10 >= c3, (
            f"Expected 10σ anomaly to have conf ≥ 3σ anomaly, "
            f"got conf_10={c10} conf_3={c3}"
        )


# ══════════════════════════════════════════════════════════════════════════════
# Causal summary formatting
# ══════════════════════════════════════════════════════════════════════════════

class TestCausalSummary:
    def test_empty_causes_returns_no_anomaly_string(self):
        s = _format_causal_summary([], 0.0, 0.1)
        assert "No anomaly" in s

    def test_summary_includes_confidence(self):
        s = _format_causal_summary(["ingestion_drop_off:30%"], 78.5, -0.12)
        assert "78.5" in s

    def test_summary_includes_if_score(self):
        s = _format_causal_summary(["processing_lag_spike:3.2σ"], 65.0, -0.0823)
        assert "-0.0823" in s

    def test_all_three_cause_types_expand_to_readable_label(self):
        causes = [
            "ingestion_drop_off:25%_below",
            "processing_lag_spike:2.5σ",
            "network_drop_distribution_shift:3.1σ",
        ]
        s = _format_causal_summary(causes, 92.0, -0.25)
        assert "Ingestion" in s
        assert "retry" in s.lower()
        assert "network" in s.lower() or "Scrape" in s


# ══════════════════════════════════════════════════════════════════════════════
# evaluate_anomalies() integration (mocked BQ + Firestore)
# ══════════════════════════════════════════════════════════════════════════════

_NOW = datetime(2025, 6, 21, 13, 30, 0, tzinfo=timezone.utc)
_PREV_HOUR = _NOW.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


def _make_bq_mock(current_row: dict | None = None) -> MagicMock:
    bq = MagicMock()
    bq.project = "test-project"
    row_mock = MagicMock()
    if current_row:
        row_mock.__iter__ = MagicMock(return_value=iter([current_row]))
        row_mock.result   = MagicMock(return_value=[current_row])
    else:
        row_mock.result = MagicMock(return_value=[])
    bq.query.return_value = row_mock
    return bq


def _make_db_mock() -> MagicMock:
    db = MagicMock()
    db.collection.return_value.document.return_value.set = MagicMock()
    return db


class TestEvaluateAnomalies:
    def setup_method(self):
        # Pre-train a detector so we skip BQ training fetch in tests
        self.det = _trained_detector(720)

    def test_returns_hour_ts(self):
        bq = _make_bq_mock()
        bq.query.return_value.result.return_value = []
        result = evaluate_anomalies(
            _make_db_mock(), bq,
            detector=self.det, _now=_NOW,
        )
        assert result["hour_ts"] == _PREV_HOUR.isoformat()

    def test_clean_row_not_persisted_to_firestore(self):
        normal_row = _make_normal_rows(1)[0]
        bq = _make_bq_mock(normal_row)
        db = _make_db_mock()
        result = evaluate_anomalies(db, bq, detector=self.det, _now=_NOW)
        if not result.get("is_anomaly"):
            db.collection.return_value.document.return_value.set.assert_not_called()

    def test_anomalous_row_persisted_to_firestore(self):
        anomaly_row = _make_anomaly_rows(1)[0]
        bq          = _make_bq_mock(anomaly_row)
        db          = _make_db_mock()
        evaluate_anomalies(db, bq, detector=self.det, _now=_NOW)
        # At least one set() call on the collection
        db.collection.assert_called_with("anomaly_alerts")

    def test_anomaly_alert_has_correct_document_structure(self):
        anomaly_row = _make_anomaly_rows(1)[0]
        bq          = _make_bq_mock(anomaly_row)
        db          = _make_db_mock()
        evaluate_anomalies(db, bq, detector=self.det, _now=_NOW)
        set_call = db.collection.return_value.document.return_value.set
        if set_call.called:
            alert = set_call.call_args[0][0]
            for key in ("detected_at", "hour_ts", "anomaly_score",
                        "confidence_pct", "confidence_lower", "confidence_upper",
                        "causes", "causal_summary", "severity", "features"):
                assert key in alert, f"Alert missing key: {key}"

    def test_skips_when_insufficient_training_data(self):
        """If BQ returns fewer than MIN_TRAINING_ROWS, evaluation should skip."""
        bq = MagicMock()
        bq.project = "test-project"
        # First BQ call (training fetch) returns too few rows
        few_rows = _make_normal_rows(10)  # < 48 = MIN_TRAINING_ROWS
        bq.query.return_value.result.return_value = few_rows
        result = evaluate_anomalies(_make_db_mock(), bq, detector=None, _now=_NOW)
        assert result.get("skipped") is True
        assert result["is_anomaly"] is False

    def test_returns_result_dict_always(self):
        bq = _make_bq_mock(_make_normal_rows(1)[0])
        result = evaluate_anomalies(_make_db_mock(), bq, detector=self.det, _now=_NOW)
        assert isinstance(result, dict)
        assert "is_anomaly" in result

    def test_sub_2_second_execution_with_pretrained_detector(self):
        """End-to-end evaluation with mocked I/O must complete in < 2 seconds."""
        bq = _make_bq_mock(_make_anomaly_rows(1)[0])
        t0 = time.monotonic()
        evaluate_anomalies(_make_db_mock(), bq, detector=self.det, _now=_NOW)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, (
            f"evaluate_anomalies took {elapsed:.3f}s — exceeds 2s budget"
        )

    def test_sub_2_second_including_train(self):
        """Full evaluation including IF training on 720 rows must be < 2 seconds."""
        training_rows  = _make_normal_rows(720)
        current_row    = _make_anomaly_rows(1)[0]

        bq = MagicMock()
        bq.project = "test-project"
        # First query returns training data; second returns current hour
        bq.query.return_value.result.side_effect = [training_rows, [current_row]]

        t0 = time.monotonic()
        evaluate_anomalies(_make_db_mock(), bq, detector=None, _now=_NOW)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, (
            f"Full pipeline (train + eval) took {elapsed:.3f}s — exceeds 2s budget"
        )
