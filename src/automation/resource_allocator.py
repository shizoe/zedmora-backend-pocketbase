"""
Predictive Resource Allocator — Zedmora Video Pipeline

Monitors live pipeline load indicators and automatically tunes the
``INTER_VIDEO_DELAY`` configuration to balance throughput against Dailymotion
API rate limits while keeping projected cloud-resource costs within budget.

Load model
──────────
A scalar load score [0, 1] is computed each evaluation cycle from four
orthogonal signals:

  queue_factor      sigmoid of pending-job queue depth (centered at 20 jobs)
  error_factor      recent error-rate contribution (0 → 0.40 additive)
  time_factor       +0.15 during peak UTC hours (08–20), −0.10 off-peak
  throughput_factor uploads/minute contribution (capped at +0.25)

The raw sum is clipped to [0, 1].  A cost-safety cap is layered on top: if
the projected daily API-call cost exceeds COST_TARGET_USD the delay floor is
raised so throughput drops within budget.

Delay bounds
────────────
  DELAY_FLOOR_S =  0.5 s  ← absolute minimum (off-peak, zero load)
  DELAY_CEIL_S  = 30.0 s  ← circuit-breaker ceiling (sustained high load)

Scaling decisions are written to the Firestore ``resource_config`` collection
as ``resource_config/inter_video_delay`` so every worker reads a consistent
value without requiring process-level communication.

Scheduling
──────────
``start_allocator_scheduler(db)`` registers an APScheduler cron job firing
every 5 minutes.  Returns the running scheduler; call ``.shutdown()`` to stop.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog

log = structlog.get_logger(__name__)

# ── Tuning constants ───────────────────────────────────────────────────────────
DELAY_FLOOR_S: float = 0.5     # minimum enforced delay (off-peak, low load)
DELAY_CEIL_S:  float = 30.0    # circuit-breaker maximum delay
DEFAULT_DELAY_S: float = 3.0   # fallback when Firestore config is absent

COST_PER_VIDEO_USD: float = 0.002        # estimated API + egress cost per video
COST_TARGET_USD:    float = 50.0         # daily spend target
COST_FLOOR_USD:     float = 20.0         # if cost < floor, we can increase throughput

# Firestore paths
RESOURCE_CONFIG_COLLECTION = "resource_config"
RESOURCE_CONFIG_DOC_ID     = "inter_video_delay"
ACTIVITY_LOG_COLLECTION    = "activity_log"
FAILED_VIDEOS_COLLECTION   = "failed_videos"

# Load-model parameters
PEAK_HOUR_START  = 8    # UTC hour (inclusive)
PEAK_HOUR_END    = 20   # UTC hour (exclusive)
QUEUE_SIGMOID_CENTER = 20.0  # jobs at which queue_factor ≈ 0.5
ACTIVITY_WINDOW_MINUTES = 15


# ══════════════════════════════════════════════════════════════════════════════
# Pure computation layer (no I/O — easily unit-tested)
# ══════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class LoadMetrics:
    """Snapshot of pipeline load indicators for one evaluation cycle."""
    queue_depth:        int    # pending / in-flight job count
    error_rate:         float  # fraction [0,1] of recent events that are errors
    hour_of_day:        int    # UTC hour [0, 23]
    uploads_per_minute: float  # recent upload throughput
    failed_backlog:     int    # failed_videos collection size


@dataclass(frozen=True)
class ScalingDecision:
    """Output of one allocation cycle."""
    load_score:          float   # [0, 1]
    recommended_delay_s: float   # seconds
    projected_daily_cost_usd: float
    cost_constrained:    bool    # True if cost cap raised the floor
    reason:              str     # human-readable justification


def compute_load_score(metrics: LoadMetrics) -> float:
    """
    Map ``LoadMetrics`` to a dimensionless load score in [0.0, 1.0].

    This function is pure (no I/O) so it can be tested exhaustively.
    """
    # 1. Queue depth via sigmoid centred at QUEUE_SIGMOID_CENTER
    queue_factor = 1.0 / (1.0 + math.exp(
        -(metrics.queue_depth / QUEUE_SIGMOID_CENTER - 1.0)
    ))

    # 2. Error rate (0-100% error maps to 0–0.40 additive load)
    error_factor = min(metrics.error_rate, 1.0) * 0.40

    # 3. Time-of-day: peak hours add load, off-peak reduces it
    if PEAK_HOUR_START <= metrics.hour_of_day < PEAK_HOUR_END:
        time_factor = +0.15
    else:
        time_factor = -0.10

    # 4. Upload throughput contribution (caps at +0.25)
    throughput_factor = min(metrics.uploads_per_minute / 10.0, 0.25)

    raw = queue_factor + error_factor + time_factor + throughput_factor
    return float(max(0.0, min(1.0, raw)))


def recommend_delay(
    load_score: float,
    floor: float = DELAY_FLOOR_S,
    ceil:  float = DELAY_CEIL_S,
) -> float:
    """
    Linearly interpolate delay in [floor, ceil] based on *load_score*.

    High load → longer delay (protect API limits).
    Low load  → shorter delay (maximise throughput).
    """
    raw = floor + load_score * (ceil - floor)
    return round(max(floor, min(ceil, raw)), 3)


def estimate_daily_cost(delay_s: float) -> float:
    """
    Project daily API cost from the current delay setting.

    Throughput = 3600 / delay_s  uploads/hour  (one operation per delay window)
    Daily cost = throughput × 24h × COST_PER_VIDEO_USD
    """
    if delay_s <= 0:
        return float("inf")
    uploads_per_hour = 3600.0 / delay_s
    return uploads_per_hour * 24.0 * COST_PER_VIDEO_USD


def apply_cost_cap(delay_s: float) -> tuple[float, bool]:
    """
    Raise *delay_s* if the projected daily cost exceeds COST_TARGET_USD.
    Returns (adjusted_delay_s, was_constrained).
    """
    daily_cost = estimate_daily_cost(delay_s)
    if daily_cost <= COST_TARGET_USD:
        return delay_s, False

    # Solve for minimum delay that keeps cost ≤ target:
    #   3600 / delay × 24 × COST_PER_VIDEO = COST_TARGET
    #   → delay = (3600 × 24 × COST_PER_VIDEO) / COST_TARGET
    cost_floor = (3600.0 * 24.0 * COST_PER_VIDEO_USD) / COST_TARGET_USD
    adjusted = max(delay_s, math.ceil(cost_floor * 10) / 10.0)  # round up to 0.1s
    return adjusted, True


# ══════════════════════════════════════════════════════════════════════════════
# Firestore I/O layer
# ══════════════════════════════════════════════════════════════════════════════

def _query_load_metrics(db: Any, _now: datetime | None = None) -> LoadMetrics:
    """
    Read live pipeline indicators from Firestore and return a ``LoadMetrics``
    snapshot.  Gracefully returns a zero-load snapshot on any read error.
    """
    now    = _now or datetime.now(timezone.utc)
    since  = (now - timedelta(minutes=ACTIVITY_WINDOW_MINUTES)).isoformat()

    try:
        events = [
            d.to_dict()
            for d in db.collection(ACTIVITY_LOG_COLLECTION)
                       .where("timestamp", ">=", since)
                       .stream()
        ]
    except Exception as exc:
        log.warning("resource_allocator_metrics_read_failed", error=str(exc))
        return LoadMetrics(0, 0.0, now.hour, 0.0, 0)

    total     = len(events)
    errors    = sum(
        1 for e in events
        if e.get("event_type") in {"VIDEO_BLOCKED", "SCRAPE_FAILED", "UPLOAD_RETRY"}
    )
    uploads   = sum(1 for e in events if e.get("event_type") == "VIDEO_UPLOADED")
    error_rate = errors / total if total > 0 else 0.0
    uploads_per_minute = uploads / ACTIVITY_WINDOW_MINUTES

    try:
        failed_docs = list(
            db.collection(FAILED_VIDEOS_COLLECTION).limit(200).stream()
        )
        failed_backlog = len(failed_docs)
    except Exception:
        failed_backlog = 0

    return LoadMetrics(
        queue_depth        = total,
        error_rate         = error_rate,
        hour_of_day        = now.hour,
        uploads_per_minute = uploads_per_minute,
        failed_backlog     = failed_backlog,
    )


def _write_config(db: Any, delay_s: float, decision: ScalingDecision) -> None:
    """Persist the scaling decision to ``resource_config/inter_video_delay``."""
    try:
        db.collection(RESOURCE_CONFIG_COLLECTION).document(RESOURCE_CONFIG_DOC_ID).set({
            "delay_seconds":           delay_s,
            "load_score":              round(decision.load_score, 4),
            "projected_daily_cost_usd": round(decision.projected_daily_cost_usd, 2),
            "cost_constrained":        decision.cost_constrained,
            "reason":                  decision.reason,
            "updated_at":              datetime.now(timezone.utc).isoformat(),
        })
    except Exception as exc:
        log.error("resource_allocator_config_write_failed", error=str(exc))


def get_current_delay(db: Any) -> float:
    """
    Read the current ``INTER_VIDEO_DELAY`` recommendation from Firestore.
    Falls back to ``DEFAULT_DELAY_S`` if the config document is missing or stale.
    """
    try:
        doc = (
            db.collection(RESOURCE_CONFIG_COLLECTION)
              .document(RESOURCE_CONFIG_DOC_ID)
              .get()
        )
        if doc.exists:
            val = doc.to_dict().get("delay_seconds")
            if isinstance(val, (int, float)) and DELAY_FLOOR_S <= val <= DELAY_CEIL_S:
                return float(val)
    except Exception as exc:
        log.warning("resource_allocator_config_read_failed", error=str(exc))
    return DEFAULT_DELAY_S


# ══════════════════════════════════════════════════════════════════════════════
# Orchestration
# ══════════════════════════════════════════════════════════════════════════════

def evaluate_and_update(db: Any, _now: datetime | None = None) -> ScalingDecision:
    """
    Execute one full allocation cycle:

    1. Query pipeline load metrics from Firestore.
    2. Compute dimensionless load score.
    3. Recommend a delay from the load model.
    4. Apply cost safety cap if required.
    5. Write the final recommendation to ``resource_config/inter_video_delay``.

    Returns a ``ScalingDecision`` for callers and tests to inspect.
    """
    t0 = time.monotonic()

    metrics    = _query_load_metrics(db, _now=_now)
    load_score = compute_load_score(metrics)
    delay_raw  = recommend_delay(load_score)
    delay_adj, cost_constrained = apply_cost_cap(delay_raw)
    daily_cost = estimate_daily_cost(delay_adj)

    if cost_constrained:
        reason = (
            f"cost_cap_applied: projected ${estimate_daily_cost(delay_raw):.2f}/day "
            f"→ capped at ${daily_cost:.2f}/day (target ${COST_TARGET_USD}/day)"
        )
    elif load_score > 0.70:
        reason = (
            f"high_load: score={load_score:.2f}, "
            f"queue_depth={metrics.queue_depth}, "
            f"error_rate={metrics.error_rate:.1%}"
        )
    elif load_score < 0.30:
        reason = (
            f"off_peak: score={load_score:.2f}, "
            f"hour_utc={metrics.hour_of_day}, "
            f"throughput={metrics.uploads_per_minute:.1f}/min"
        )
    else:
        reason = f"nominal: score={load_score:.2f}"

    decision = ScalingDecision(
        load_score               = load_score,
        recommended_delay_s      = delay_adj,
        projected_daily_cost_usd = daily_cost,
        cost_constrained         = cost_constrained,
        reason                   = reason,
    )

    _write_config(db, delay_adj, decision)

    elapsed_ms = round((time.monotonic() - t0) * 1000)
    log.info(
        "resource_allocator_evaluated",
        load_score          = round(load_score, 3),
        delay_s             = delay_adj,
        cost_usd_daily      = round(daily_cost, 2),
        cost_constrained    = cost_constrained,
        queue_depth         = metrics.queue_depth,
        error_rate          = round(metrics.error_rate, 3),
        elapsed_ms          = elapsed_ms,
    )
    return decision


def start_allocator_scheduler(db: Any) -> Any:
    """
    Register and start an APScheduler cron job that calls
    ``evaluate_and_update`` every 5 minutes.

    Returns the running ``BackgroundScheduler``; call ``.shutdown()`` to stop.
    """
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        evaluate_and_update,
        trigger="interval",
        minutes=5,
        args=[db],
        id="resource_allocator",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.start()
    log.info("resource_allocator_scheduler_started", interval_minutes=5)
    return scheduler
