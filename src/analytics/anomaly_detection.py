"""
Zedmora Anomaly Detection Pipeline

Unsupervised IsolationForest classifier trained on 30 days of hourly pipeline
metrics.  Three rule-based checks (defined precisely in the requirements)
augment the ML anomaly signal:

  Rule 1 — Ingestion drop-off
      uploads < 80% of 30-day trailing hourly mean  (20% margin)

  Rule 2 — Processing lag
      retry_rate  > trailing_mean + 2 × trailing_std
      (retry_rate = upload_retries / max(videos_uploaded, 1))

  Rule 3 — Network drop distribution shift
      scrape_failures > trailing_mean + 2 × trailing_std

Anomaly alerts are written to the Firestore ``anomaly_alerts`` collection with:
  - raw IsolationForest anomaly score
  - Wilson-interval confidence bounds  [lower_95, upper_95]
  - predictive causal strings linking rule violations to root cause hypotheses
  - severity label (HIGH / MEDIUM / LOW)

Scheduled: every hour at :00 via APScheduler.
Training window: last 30 days of hourly BigQuery rows (≥ 48 rows required).
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import structlog

log = structlog.get_logger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────
ANOMALY_COLLECTION   = "anomaly_alerts"
BQ_HOURLY_TABLE      = "zedmora_analytics.analytics_hourly"
TRAINING_DAYS        = 30
MIN_TRAINING_ROWS    = 48    # need at least 2 days of data to fit a meaningful model
_CONTAMINATION       = 0.03  # expected anomaly fraction — kept below 5% FPR target
_N_ESTIMATORS        = 100
_RANDOM_STATE        = 42

# Rule thresholds (exact values from requirements)
_INGESTION_MARGIN    = 0.80  # uploads must stay ≥ 80% of trailing mean
_LAG_SIGMA_MULT      = 2.0   # processing lag threshold: mean + 2σ
_NETWORK_SIGMA_MULT  = 2.0   # network failure threshold: mean + 2σ

FEATURE_NAMES: list[str] = [
    "videos_uploaded",   # raw ingestion volume
    "videos_blocked",    # content blocked by DM
    "scrape_failures",   # failed channel scrapes (network / auth)
    "upload_retries",    # upload retry events (processing lag proxy)
    "success_rate",      # overall pipeline health (%)
    "retry_rate",        # upload_retries / max(videos_uploaded, 1)
    "error_rate",        # (blocked + failures) / max(total_events, 1)
]


# ── Core classifier ────────────────────────────────────────────────────────────

class AnomalyDetector:
    """
    IsolationForest anomaly detector for hourly pipeline metrics.

    Usage::

        detector = AnomalyDetector()
        detector.train(hourly_rows)          # list[dict] from analytics_hourly
        result = detector.predict(row)       # single dict → anomaly verdict
    """

    def __init__(
        self,
        contamination: float = _CONTAMINATION,
        n_estimators: int    = _N_ESTIMATORS,
        random_state: int    = _RANDOM_STATE,
    ) -> None:
        self.contamination = contamination
        self.n_estimators  = n_estimators
        self.random_state  = random_state

        self._pipeline:      Any            = None  # sklearn Pipeline
        self._train_scores:  np.ndarray | None = None
        self._thresholds:    dict[str, float] = {}

    # ── Public API ─────────────────────────────────────────────────────────────

    @property
    def is_trained(self) -> bool:
        return self._pipeline is not None

    def train(self, rows: list[dict]) -> None:
        """
        Fit the IsolationForest on historical hourly rows.

        Args:
            rows: List of dicts from ``analytics_hourly``.
                  Must contain at least ``MIN_TRAINING_ROWS`` entries.
        """
        if len(rows) < 2:
            raise ValueError(
                f"AnomalyDetector.train requires ≥ 2 rows, got {len(rows)}"
            )

        from sklearn.ensemble import IsolationForest
        from sklearn.pipeline import Pipeline
        from sklearn.preprocessing import StandardScaler

        X = np.stack([self._extract_features(r) for r in rows])

        self._pipeline = Pipeline([
            ("scaler", StandardScaler()),
            ("clf",    IsolationForest(
                n_estimators=self.n_estimators,
                contamination=self.contamination,
                random_state=self.random_state,
                n_jobs=-1,
            )),
        ])
        self._pipeline.fit(X)
        self._train_scores = self._pipeline.decision_function(X)

        # ── Rule-based threshold statistics ──────────────────────────────────
        uploads  = np.array([float(r.get("videos_uploaded", 0)) for r in rows])
        retries  = np.array([float(r.get("upload_retries",  0)) for r in rows])
        failures = np.array([float(r.get("scrape_failures", 0)) for r in rows])
        retry_rates = retries / np.maximum(uploads, 1.0)

        self._thresholds = {
            "upload_mean":     float(uploads.mean()),
            "upload_std":      float(uploads.std()),
            "rr_mean":         float(retry_rates.mean()),
            "rr_std":          float(retry_rates.std()),
            "failure_mean":    float(failures.mean()),
            "failure_std":     float(failures.std()),
        }
        log.info(
            "anomaly_detector_trained",
            rows=len(rows),
            upload_mean=round(self._thresholds["upload_mean"], 2),
            rr_mean=round(self._thresholds["rr_mean"], 4),
            failure_mean=round(self._thresholds["failure_mean"], 2),
        )

    def predict(self, row: dict) -> dict:
        """
        Classify one hourly metrics row as normal or anomalous.

        Returns:
            dict with keys:
              is_anomaly (bool), score (float), severity (str),
              confidence_pct (float), confidence_lower (float),
              confidence_upper (float), causes (list[str]),
              causal_summary (str)
        """
        if not self.is_trained:
            raise RuntimeError(
                "AnomalyDetector.predict() called before train(). "
                "Call train(rows) first."
            )

        features = self._extract_features(row)
        X        = features.reshape(1, -1)
        label    = int(self._pipeline.predict(X)[0])           # +1 normal, -1 anomaly
        score    = float(self._pipeline.decision_function(X)[0])

        # IsolationForest is the primary detection gate — this bounds FPR to ≈
        # contamination (3%).  Rules only run on already-flagged points to provide
        # causal attribution, keeping them from inflating the false-positive rate.
        is_anomaly = (label == -1)

        if is_anomaly:
            conf, lo, hi = self._confidence_bounds(score)
            severity = (
                "HIGH"   if conf >= 80.0 else
                "MEDIUM" if conf >= 50.0 else
                "LOW"
            )
            causes = self._identify_causes(features)
            if not causes:
                causes = ["general_statistical_anomaly:isolation_forest_outlier"]
        else:
            conf, lo, hi = 0.0, 0.0, 0.0
            severity = "NORMAL"
            causes = []

        return {
            "is_anomaly":        is_anomaly,
            "score":             round(score, 6),
            "confidence_pct":    conf,
            "confidence_lower":  lo,
            "confidence_upper":  hi,
            "causes":            causes,
            "causal_summary":    _format_causal_summary(causes, conf, score),
            "severity":          severity,
        }

    # ── Private helpers ────────────────────────────────────────────────────────

    def _extract_features(self, row: dict) -> np.ndarray:
        """Extract a 7-dimensional feature vector from one analytics_hourly row."""
        total    = float(max(row.get("total_events", 1), 1))
        uploaded = float(row.get("videos_uploaded", 0))
        blocked  = float(row.get("videos_blocked",  0))
        failures = float(row.get("scrape_failures", 0))
        retries  = float(row.get("upload_retries",  0))
        rate     = float(row.get("success_rate",    100.0))

        retry_rate = retries  / max(uploaded, 1.0)
        error_rate = (blocked + failures) / total

        return np.array(
            [uploaded, blocked, failures, retries, rate, retry_rate, error_rate],
            dtype=np.float64,
        )

    def _confidence_bounds(
        self, score: float
    ) -> tuple[float, float, float]:
        """
        Compute anomaly confidence as the fraction of training samples with a
        higher (more normal) decision score, then apply Wilson interval for bounds.

        More anomalous scores sit below the training distribution → high confidence.

        Returns (confidence_pct, lower_95, upper_95).
        """
        if self._train_scores is None:
            return 0.0, 0.0, 0.0

        n = len(self._train_scores)
        # Fraction of training points MORE NORMAL than this point
        p = float(np.mean(self._train_scores > score))

        # Wilson score interval for p at 95% confidence
        z = 1.96
        denom      = 1.0 + z * z / n
        centre     = p + z * z / (2 * n)
        half_width = z * np.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n))

        lo = float(np.clip((centre - half_width) / denom * 100.0, 0.0, 100.0))
        hi = float(np.clip((centre + half_width) / denom * 100.0, 0.0, 100.0))

        return round(p * 100.0, 1), round(lo, 1), round(hi, 1)

    def _identify_causes(self, features: np.ndarray) -> list[str]:
        """
        Run the three rule-based anomaly checks and return causal strings.

        Rules (from task requirements):
          1. Ingestion drop  : uploads < 80% of trailing mean
          2. Processing lag  : retry_rate > mean + 2σ
          3. Network deviation: failures > mean + 2σ
        """
        if not self._thresholds:
            return []

        causes: list[str] = []
        uploaded, _blocked, failures, _retries, _rate, retry_rate, _err = features
        t = self._thresholds

        # ── Rule 1: Ingestion drop-off ────────────────────────────────────────
        upload_mean = t["upload_mean"]
        if upload_mean > 0 and uploaded < upload_mean * _INGESTION_MARGIN:
            drop_pct = round((1.0 - uploaded / upload_mean) * 100.0, 1)
            causes.append(
                f"ingestion_drop_off:"
                f"{drop_pct}%_below_30d_mean_"
                f"(got={uploaded:.0f},expected≥{upload_mean * _INGESTION_MARGIN:.1f})"
            )

        # ── Rule 2: Processing lag (retry_rate > mean + 2σ) ──────────────────
        rr_threshold = t["rr_mean"] + _LAG_SIGMA_MULT * t["rr_std"]
        if t["rr_std"] > 0 and retry_rate > rr_threshold:
            sigma = round((retry_rate - t["rr_mean"]) / t["rr_std"], 1)
            causes.append(
                f"processing_lag_spike:"
                f"{sigma}σ_above_mean_"
                f"(retry_rate={retry_rate:.3f},threshold={rr_threshold:.3f})"
            )

        # ── Rule 3: Network drop distribution shift (failures > mean + 2σ) ───
        f_threshold = t["failure_mean"] + _NETWORK_SIGMA_MULT * t["failure_std"]
        if t["failure_std"] > 0 and failures > f_threshold:
            sigma = round((failures - t["failure_mean"]) / t["failure_std"], 1)
            causes.append(
                f"network_drop_distribution_shift:"
                f"{sigma}σ_spike_"
                f"(failures={failures:.0f},threshold={f_threshold:.1f})"
            )

        return causes


# ── Formatting ─────────────────────────────────────────────────────────────────

def _format_causal_summary(
    causes: list[str],
    confidence: float,
    score: float,
) -> str:
    """
    Generate a human-readable causal summary suitable for dashboard display.
    """
    if not causes:
        return "No anomaly detected."

    label_map = {
        "ingestion_drop_off":             "Ingestion volume dropped below 20% margin of trailing average",
        "processing_lag_spike":           "Upload retry rate exceeded 2× standard deviation (processing lag)",
        "network_drop_distribution_shift": "Scrape failure count spiked beyond 2σ (network instability)",
        "general_statistical_anomaly":    "Statistical outlier detected by IsolationForest (no single dominant cause)",
    }

    parts = []
    for c in causes:
        prefix = c.split(":")[0]
        detail = c.split(":", 1)[1] if ":" in c else c
        label  = label_map.get(prefix, prefix.replace("_", " ").title())
        parts.append(f"{label} [{detail}]")

    return (
        f"Anomaly detected (confidence={confidence:.1f}%, "
        f"IF_score={score:.4f}): "
        + "; ".join(parts)
        + "."
    )


# ── BigQuery data access ───────────────────────────────────────────────────────

def _fetch_training_data(
    bq_client: Any,
    project: str,
    _now: datetime | None = None,
    days: int = TRAINING_DAYS,
) -> list[dict]:
    """Fetch last N days of hourly rows from analytics_hourly for training."""
    now   = _now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    sql   = f"""
        SELECT
          hour_ts, total_events, videos_uploaded, videos_blocked,
          scrape_failures, upload_retries, success_rate
        FROM `{project}.{BQ_HOURLY_TABLE}`
        WHERE hour_ts >= '{since}'
        ORDER BY hour_ts ASC
    """
    try:
        rows = [dict(r) for r in bq_client.query(sql).result()]
        # Normalise BigQuery Timestamp objects to ISO strings
        for r in rows:
            if not isinstance(r.get("hour_ts"), str):
                r["hour_ts"] = str(r["hour_ts"])
        return rows
    except Exception as exc:
        log.error("bq_training_fetch_failed", error=str(exc))
        return []


def _fetch_current_hour(
    bq_client: Any,
    project: str,
    hour_ts: datetime,
) -> dict:
    """Fetch the most recent complete hour's aggregate row, returning zeros if absent."""
    sql = f"""
        SELECT
          hour_ts, total_events, videos_uploaded, videos_blocked,
          scrape_failures, upload_retries, success_rate
        FROM `{project}.{BQ_HOURLY_TABLE}`
        WHERE hour_ts = '{hour_ts.isoformat()}'
        LIMIT 1
    """
    try:
        rows = [dict(r) for r in bq_client.query(sql).result()]
        if rows:
            r = rows[0]
            if not isinstance(r.get("hour_ts"), str):
                r["hour_ts"] = str(r["hour_ts"])
            return r
    except Exception as exc:
        log.error("bq_current_hour_fetch_failed", error=str(exc))

    # No data for this hour yet — return zeroes
    return {
        "hour_ts":         hour_ts.isoformat(),
        "total_events":    0,
        "videos_uploaded": 0,
        "videos_blocked":  0,
        "scrape_failures": 0,
        "upload_retries":  0,
        "success_rate":    0.0,
    }


# ── Hourly evaluation job ──────────────────────────────────────────────────────

def evaluate_anomalies(
    db: Any,
    bq_client: Any,
    detector: AnomalyDetector | None = None,
    _now: datetime | None = None,
) -> dict:
    """
    Hourly anomaly evaluation job.

    1. Fetch last 30 days of hourly data from BigQuery.
    2. Train (or reuse) the IsolationForest detector.
    3. Fetch the previous complete hour's metrics.
    4. Run anomaly prediction.
    5. If anomalous, write an alert document to Firestore ``anomaly_alerts``.

    Args:
        db:        Firestore client.  Pass ``None`` to skip persistence.
        bq_client: BigQuery client with ``.project`` and ``.query()``.
        detector:  Pre-trained AnomalyDetector (optional; train fresh if None).
        _now:      Override UTC clock (deterministic tests).

    Returns:
        Prediction dict from ``AnomalyDetector.predict()`` plus ``hour_ts``.
    """
    t_start = time.monotonic()
    now     = _now or datetime.now(timezone.utc)

    # Previous complete hour
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    prev_hour    = current_hour - timedelta(hours=1)
    project      = bq_client.project

    log.info("anomaly_eval_start", hour=prev_hour.isoformat())

    # ── Train a fresh detector if none provided ───────────────────────────────
    if detector is None:
        training_rows = _fetch_training_data(bq_client, project, _now=now)
        if len(training_rows) < MIN_TRAINING_ROWS:
            log.warning(
                "anomaly_eval_skipped",
                reason="insufficient_training_data",
                rows=len(training_rows),
                required=MIN_TRAINING_ROWS,
            )
            return {
                "hour_ts":    prev_hour.isoformat(),
                "is_anomaly": False,
                "severity":   "NORMAL",
                "skipped":    True,
                "reason":     "insufficient_training_data",
            }
        detector = AnomalyDetector()
        detector.train(training_rows)

    # ── Fetch current hour's row ──────────────────────────────────────────────
    current_row = _fetch_current_hour(bq_client, project, prev_hour)

    # ── Predict ───────────────────────────────────────────────────────────────
    result = detector.predict(current_row)
    result["hour_ts"] = prev_hour.isoformat()

    # ── Persist if anomalous ──────────────────────────────────────────────────
    if result["is_anomaly"] and db is not None:
        alert = {
            "detected_at":       now.isoformat(),
            "hour_ts":           prev_hour.isoformat(),
            "anomaly_score":     result["score"],
            "confidence_pct":    result["confidence_pct"],
            "confidence_lower":  result["confidence_lower"],
            "confidence_upper":  result["confidence_upper"],
            "causes":            result["causes"],
            "causal_summary":    result["causal_summary"],
            "severity":          result["severity"],
            "features": {
                k: current_row.get(k, 0)
                for k in (
                    "videos_uploaded", "videos_blocked",
                    "scrape_failures", "upload_retries", "success_rate",
                )
            },
        }
        doc_id = prev_hour.strftime("%Y%m%dT%H0000Z")
        db.collection(ANOMALY_COLLECTION).document(doc_id).set(alert)
        log.warning(
            "anomaly_alert_persisted",
            severity=result["severity"],
            confidence=result["confidence_pct"],
            causes=result["causes"],
        )

    duration_ms = round((time.monotonic() - t_start) * 1000)
    log.info(
        "anomaly_eval_done",
        hour=prev_hour.isoformat(),
        is_anomaly=result["is_anomaly"],
        severity=result["severity"],
        duration_ms=duration_ms,
    )
    return result


# ── Scheduler bootstrap ────────────────────────────────────────────────────────

def start_anomaly_scheduler(db: Any, bq_client: Any) -> Any:
    """
    Start an APScheduler BackgroundScheduler for the hourly anomaly detection job.

    Fires every hour at :00 UTC, immediately after the warehouse aggregation job
    deposits the previous hour's row into analytics_hourly.

    Returns the running scheduler; call ``.shutdown()`` to stop.
    """
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        evaluate_anomalies,
        trigger="cron",
        minute=5,   # 5 min after the hourly warehouse job deposits the row
        args=[db, bq_client],
        id="anomaly_detector_hourly",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.start()
    log.info("anomaly_scheduler_started")
    return scheduler
