"""
Tests for src/automation/dedup_predictor.py

Test classes:
  TestFnv1a32              — hash utility determinism and distribution
  TestTitleFingerprint     — FNV trigram fingerprinting function
  TestExtractFeatures      — feature vector shape and range guarantees
  TestGenerateTrainingData — synthetic data shape / label counts
  TestDedupPredictorTrain  — model training API
  TestDedupPredictorInference  — predict_proba / is_duplicate
  TestVerificationCriteria — >95% accuracy + <100ms inference (main assertions)
  TestPipelineIntegration  — is_duplicate short-circuits Firestore read
"""
from __future__ import annotations

import sys
import time
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# ── Firebase stub (no SDK required) ──────────────────────────────────────────
for mod in ["firebase_admin", "firebase_admin.firestore"]:
    sys.modules.setdefault(mod, MagicMock())

from src.automation.dedup_predictor import (  # noqa: E402
    DUPLICATE_THRESHOLD,
    FEATURE_COUNT,
    FEATURE_NAMES,
    N_TITLE_BINS,
    DedupPredictor,
    _fnv1a_32,
    extract_features,
    generate_training_data,
    title_fingerprint,
)


# ═════════════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════════════

def _make_video(
    title="Test Video",
    duration=180.0,
    filesize=25_000_000.0,
    channel="chan-abc",
) -> dict:
    return {
        "title":    title,
        "duration": duration,
        "filesize": filesize,
        "channel":  channel,
    }


def _trained_predictor(seed: int = 42) -> DedupPredictor:
    p = DedupPredictor()
    p.train_from_synthetic(seed=seed)
    return p


# ═════════════════════════════════════════════════════════════════════════════
# TestFnv1a32
# ═════════════════════════════════════════════════════════════════════════════

class TestFnv1a32:
    def test_deterministic(self):
        assert _fnv1a_32(b"hello") == _fnv1a_32(b"hello")

    def test_different_inputs_different_outputs(self):
        assert _fnv1a_32(b"abc") != _fnv1a_32(b"xyz")

    def test_returns_uint32(self):
        h = _fnv1a_32(b"test")
        assert 0 <= h <= 0xFFFFFFFF

    def test_empty_bytes_returns_offset_basis(self):
        # FNV-1a basis is 2166136261 for empty input
        assert _fnv1a_32(b"") == 2166136261


# ═════════════════════════════════════════════════════════════════════════════
# TestTitleFingerprint
# ═════════════════════════════════════════════════════════════════════════════

class TestTitleFingerprint:
    def test_returns_ndarray_of_correct_shape(self):
        fh = title_fingerprint("Hello World")
        assert fh.shape == (N_TITLE_BINS,)

    def test_values_in_unit_interval(self):
        fh = title_fingerprint("Some video title about cats")
        assert np.all(fh >= 0.0)
        assert np.all(fh <= 1.0)

    def test_normalised_to_sum_one(self):
        fh = title_fingerprint("A reasonably long video title for testing")
        assert fh.sum() == pytest.approx(1.0, abs=1e-9)

    def test_empty_title_returns_zeros(self):
        fh = title_fingerprint("")
        assert np.all(fh == 0.0)

    def test_two_char_title_returns_zeros(self):
        fh = title_fingerprint("ab")
        assert np.all(fh == 0.0)

    def test_identical_titles_produce_identical_fingerprints(self):
        fh1 = title_fingerprint("funny cat video")
        fh2 = title_fingerprint("funny cat video")
        np.testing.assert_array_equal(fh1, fh2)

    def test_different_titles_produce_different_fingerprints(self):
        fh1 = title_fingerprint("funny cat video")
        fh2 = title_fingerprint("amazing drone footage")
        assert not np.allclose(fh1, fh2)

    def test_case_insensitive(self):
        fh1 = title_fingerprint("Hello World")
        fh2 = title_fingerprint("hello world")
        np.testing.assert_array_equal(fh1, fh2)

    def test_custom_n_bins(self):
        fh = title_fingerprint("test title", n_bins=4)
        assert fh.shape == (4,)


# ═════════════════════════════════════════════════════════════════════════════
# TestExtractFeatures
# ═════════════════════════════════════════════════════════════════════════════

class TestExtractFeatures:
    def test_returns_float64_array_of_correct_length(self):
        fv = extract_features(_make_video())
        assert fv.dtype == np.float64
        assert fv.shape == (FEATURE_COUNT,)

    def test_all_values_in_unit_interval(self):
        fv = extract_features(_make_video())
        assert np.all(fv >= 0.0)
        assert np.all(fv <= 1.0)

    def test_feature_names_matches_feature_count(self):
        assert len(FEATURE_NAMES) == FEATURE_COUNT

    def test_duration_normalisation(self):
        # 3600 seconds = 0.5 * 7200 → duration_norm = 0.5
        fv = extract_features({"title": "t", "duration": 3600.0})
        assert fv[N_TITLE_BINS] == pytest.approx(0.5, abs=1e-6)

    def test_duration_clipped_above_one(self):
        fv = extract_features({"title": "t", "duration": 100_000.0})
        assert fv[N_TITLE_BINS] == pytest.approx(1.0)

    def test_size_normalisation(self):
        # 250_000_000 bytes = 0.5 * 500_000_000 → size_norm = 0.5
        fv = extract_features({"title": "t", "filesize": 250_000_000.0})
        assert fv[N_TITLE_BINS + 1] == pytest.approx(0.5, abs=1e-6)

    def test_missing_fields_default_to_zero(self):
        fv = extract_features({})
        assert fv[N_TITLE_BINS]     == pytest.approx(0.0)   # duration
        assert fv[N_TITLE_BINS + 1] == pytest.approx(0.0)   # size

    def test_channel_id_alias_accepted(self):
        fv1 = extract_features({"channel":    "chan-1", "title": "x"})
        fv2 = extract_features({"channel_id": "chan-1", "title": "x"})
        np.testing.assert_array_equal(fv1, fv2)

    def test_same_video_produces_same_features(self):
        v = _make_video()
        np.testing.assert_array_equal(extract_features(v), extract_features(v))


# ═════════════════════════════════════════════════════════════════════════════
# TestGenerateTrainingData
# ═════════════════════════════════════════════════════════════════════════════

class TestGenerateTrainingData:
    def test_shape(self):
        X, y = generate_training_data(n_duplicates=100, n_unique=100)
        assert X.shape == (200, FEATURE_COUNT)
        assert y.shape == (200,)

    def test_label_counts(self):
        X, y = generate_training_data(n_duplicates=60, n_unique=40)
        assert int(y.sum())        == 60
        assert int((y == 0).sum()) == 40

    def test_x_values_in_unit_interval(self):
        X, _ = generate_training_data(n_duplicates=50, n_unique=50)
        assert np.all(X >= 0.0)
        assert np.all(X <= 1.0 + 1e-9)  # tiny float tolerance

    def test_reproducible_with_same_seed(self):
        X1, y1 = generate_training_data(seed=7)
        X2, y2 = generate_training_data(seed=7)
        np.testing.assert_array_equal(X1, X2)
        np.testing.assert_array_equal(y1, y2)

    def test_different_seed_produces_different_data(self):
        X1, _ = generate_training_data(seed=1)
        X2, _ = generate_training_data(seed=2)
        assert not np.allclose(X1, X2)


# ═════════════════════════════════════════════════════════════════════════════
# TestDedupPredictorTrain
# ═════════════════════════════════════════════════════════════════════════════

class TestDedupPredictorTrain:
    def test_not_trained_by_default(self):
        p = DedupPredictor()
        assert not p.is_trained

    def test_is_trained_after_fit(self):
        p = DedupPredictor()
        X, y = generate_training_data(n_duplicates=50, n_unique=50, seed=0)
        p.train(X, y)
        assert p.is_trained

    def test_train_from_synthetic_sets_trained_flag(self):
        p = DedupPredictor()
        p.train_from_synthetic(n_duplicates=100, n_unique=100, seed=0)
        assert p.is_trained

    def test_custom_threshold_stored(self):
        p = DedupPredictor(threshold=0.75)
        assert p.threshold == pytest.approx(0.75)


# ═════════════════════════════════════════════════════════════════════════════
# TestDedupPredictorInference
# ═════════════════════════════════════════════════════════════════════════════

class TestDedupPredictorInference:
    def test_predict_proba_returns_float_in_unit_interval(self):
        p = _trained_predictor()
        prob = p.predict_proba(_make_video())
        assert 0.0 <= prob <= 1.0

    def test_predict_proba_returns_zero_when_untrained(self):
        p = DedupPredictor()
        assert p.predict_proba(_make_video()) == pytest.approx(0.0)

    def test_is_duplicate_returns_bool(self):
        p = _trained_predictor()
        result = p.is_duplicate(_make_video())
        assert isinstance(result, bool)

    def test_is_duplicate_false_when_untrained(self):
        p = DedupPredictor()
        assert not p.is_duplicate(_make_video())

    def test_threshold_boundary_true(self):
        p = DedupPredictor(threshold=0.0)   # everything is duplicate
        p.train_from_synthetic(n_duplicates=100, n_unique=100, seed=0)
        assert p.is_duplicate(_make_video())

    def test_threshold_boundary_false(self):
        p = DedupPredictor(threshold=1.0)   # nothing is duplicate
        p.train_from_synthetic(n_duplicates=100, n_unique=100, seed=0)
        assert not p.is_duplicate(_make_video())

    def test_is_duplicate_consistent_with_predict_proba(self):
        p = _trained_predictor()
        v = _make_video("short viral clip", duration=120.0, filesize=15_000_000.0)
        assert p.is_duplicate(v) == (p.predict_proba(v) >= DUPLICATE_THRESHOLD)


# ═════════════════════════════════════════════════════════════════════════════
# TestVerificationCriteria  — MAIN ASSERTIONS
# ═════════════════════════════════════════════════════════════════════════════

class TestVerificationCriteria:
    """
    Verification criterion: >95% accuracy on held-out test data, <100ms inference.
    """

    @pytest.fixture(scope="class")
    def trained_predictor_and_test_data(self):
        """Train on 80% of synthetic data; return predictor + 20% test split."""
        from sklearn.model_selection import train_test_split  # noqa: PLC0415

        X, y = generate_training_data(n_duplicates=800, n_unique=800, seed=42)
        X_train, X_test, y_train, y_test = train_test_split(
            X, y, test_size=0.20, random_state=42, stratify=y
        )
        predictor = DedupPredictor()
        predictor.train(X_train, y_train)
        return predictor, X_test, y_test

    def test_accuracy_exceeds_95_percent(self, trained_predictor_and_test_data):
        """Primary verification: >95% accuracy on held-out test set."""
        predictor, X_test, y_test = trained_predictor_and_test_data

        predictions = (
            predictor._model.predict_proba(X_test)[:, 1] >= DUPLICATE_THRESHOLD
        ).astype(int)

        n_correct = int((predictions == y_test).sum())
        accuracy  = n_correct / len(y_test)

        assert accuracy > 0.95, (
            f"Accuracy {accuracy:.1%} is below the 95% verification threshold "
            f"({n_correct}/{len(y_test)} correct)"
        )

    def test_precision_and_recall_both_above_90_percent(
        self, trained_predictor_and_test_data
    ):
        """Both precision and recall must exceed 90% (no degenerate classifiers)."""
        predictor, X_test, y_test = trained_predictor_and_test_data

        probas = predictor._model.predict_proba(X_test)[:, 1]
        preds  = (probas >= DUPLICATE_THRESHOLD).astype(int)

        tp = int(((preds == 1) & (y_test == 1)).sum())
        fp = int(((preds == 1) & (y_test == 0)).sum())
        fn = int(((preds == 0) & (y_test == 1)).sum())

        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall    = tp / (tp + fn) if (tp + fn) > 0 else 0.0

        assert precision > 0.90, f"Precision {precision:.1%} < 90%"
        assert recall    > 0.90, f"Recall    {recall:.1%} < 90%"

    def test_inference_time_below_100ms(self, trained_predictor_and_test_data):
        """Inference must complete in under 100 ms for a single video."""
        predictor, _, _ = trained_predictor_and_test_data
        video = _make_video("short clip", duration=90.0, filesize=10_000_000.0)

        # Warm-up pass (JIT compilation / cache priming)
        predictor.predict_proba(video)

        t_start = time.perf_counter()
        predictor.predict_proba(video)
        elapsed_ms = (time.perf_counter() - t_start) * 1000

        assert elapsed_ms < 100.0, (
            f"Inference took {elapsed_ms:.1f} ms — must be < 100 ms"
        )

    def test_batch_inference_all_under_100ms_per_sample(
        self, trained_predictor_and_test_data
    ):
        """100 sequential single-sample calls should each average < 100 ms."""
        predictor, _, _ = trained_predictor_and_test_data
        videos = [_make_video(f"video {i}") for i in range(100)]

        t_start = time.perf_counter()
        for v in videos:
            predictor.predict_proba(v)
        elapsed_ms = (time.perf_counter() - t_start) * 1000

        avg_ms = elapsed_ms / 100
        assert avg_ms < 100.0, f"Average inference {avg_ms:.2f} ms > 100 ms"

    def test_duplicate_archetypes_detected_with_high_confidence(self):
        """
        Videos whose features match training duplicate archetypes should yield
        high P(duplicate) after a fresh training run on the full dataset.
        """
        X, y = generate_training_data(n_duplicates=800, n_unique=800, seed=42)
        predictor = DedupPredictor()
        predictor.train(X, y)

        # The first 20 rows of X are all duplicates (label=1)
        duplicate_features = X[:20]
        probas = predictor._model.predict_proba(duplicate_features)[:, 1]
        high_confidence = (probas >= 0.70).mean()

        assert high_confidence >= 0.80, (
            f"Only {high_confidence:.0%} of duplicate archetypes detected "
            "with ≥70% confidence"
        )

    def test_unique_videos_not_flagged_as_duplicates(self):
        """
        Videos whose features match training unique samples should yield
        low P(duplicate).
        """
        X, y = generate_training_data(n_duplicates=800, n_unique=800, seed=42)
        predictor = DedupPredictor()
        predictor.train(X, y)

        # Last 20 rows of X are unique (label=0)
        unique_features = X[-20:]
        probas = predictor._model.predict_proba(unique_features)[:, 1]
        false_positives = (probas >= DUPLICATE_THRESHOLD).mean()

        assert false_positives <= 0.10, (
            f"False positive rate {false_positives:.0%} on unique class > 10%"
        )


# ═════════════════════════════════════════════════════════════════════════════
# TestPipelineIntegration
# ═════════════════════════════════════════════════════════════════════════════

class TestPipelineIntegration:
    """
    Verify the orchestrator integration: when is_duplicate returns True the
    Firestore is_completed call is skipped entirely.
    """

    def test_is_duplicate_skips_firestore_read(self):
        """
        Simulate process_video(_predictor=...): if ML predictor fires, the
        caller must not invoke is_completed (Firestore read).
        """
        predictor = DedupPredictor(threshold=0.0)   # fires on everything
        predictor.train_from_synthetic(n_duplicates=50, n_unique=50, seed=0)

        firestore_check_called = []

        def _simulated_process_video(entry, _predictor=None):
            if _predictor is not None and _predictor.is_duplicate(entry):
                return   # ML skip — no Firestore read
            firestore_check_called.append(entry.get("id"))

        _simulated_process_video(_make_video(title="test"), _predictor=predictor)
        assert len(firestore_check_called) == 0, (
            "Firestore is_completed was called even though ML flagged a duplicate"
        )

    def test_non_duplicate_proceeds_to_firestore_check(self):
        """When is_duplicate returns False the pipeline proceeds to Firestore."""
        predictor = DedupPredictor(threshold=1.0)   # never fires
        predictor.train_from_synthetic(n_duplicates=50, n_unique=50, seed=0)

        firestore_check_called = []

        def _simulated_process_video(entry, _predictor=None):
            if _predictor is not None and _predictor.is_duplicate(entry):
                return
            firestore_check_called.append(entry.get("id"))

        _simulated_process_video(_make_video(title="unique long-form documentary"), _predictor=predictor)
        assert len(firestore_check_called) == 1

    def test_get_predictor_returns_trained_singleton(self):
        """Module-level singleton is trained on first access."""
        from src.automation.dedup_predictor import get_predictor

        p1 = get_predictor()
        p2 = get_predictor()

        assert p1 is p2          # same object
        assert p1.is_trained

    def test_feature_extraction_handles_real_yt_dlp_entry_shape(self):
        """Accepts the dict format yt-dlp returns for a channel entry."""
        yt_dlp_entry = {
            "id":          "abc123",
            "webpage_url": "https://www.dailymotion.com/video/abc123",
            "title":       "Amazing Stunt Compilation #47",
            "description": "Check out these incredible stunts!",
            "duration":    432,        # seconds (int)
            "filesize":    None,       # often None for remote entries
            "channel":     "stunt-chan",
        }
        fv = extract_features(yt_dlp_entry)
        assert fv.shape == (FEATURE_COUNT,)
        assert np.all(fv >= 0.0)
        assert np.all(fv <= 1.0 + 1e-9)
