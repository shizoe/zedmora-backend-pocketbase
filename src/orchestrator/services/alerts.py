"""
Alert evaluation engine for the Zedmora pipeline.

Runs every 5 minutes via APScheduler (BackgroundScheduler).
Alert rules are persisted in the Firestore `alert_rules` collection so they
can be managed without redeploying the orchestrator.

Rule document schema (Firestore `alert_rules/<rule_id>`):
  condition       str   — one of AlertCondition enum values
  enabled         bool  — false to disable without deleting
  webhook_url     str   — Slack or Discord incoming-webhook URL
  webhook_type    str   — "slack" | "discord"  (default: "slack")
  threshold       float — condition-specific numeric threshold (optional)
  last_triggered  str   — ISO-8601 of last fire time (written by engine)
  last_message    str   — last alert message (written by engine)

Supported conditions:
  ERROR_RATE          — pipeline error rate > 10 % over rolling 1-hour window
  PIPELINE_STALLED    — zero uploads in rolling 2-hour window
  FIRESTORE_QUOTA     — estimated Firestore ops/min > 1 000
  DM_RATE_LIMIT       — Dailymotion daily upload count approaching depletion
  DEAD_LETTER_OVERFLOW — failed_videos collection count > 50

Alert delivery:
  Slack  — POST {"text": "<message>"} to webhook URL
  Discord — POST {"content": "<message>"} to webhook URL
  Delivery errors are logged but never raise (so the scheduler keeps running).

All check functions accept an optional `_now` parameter so tests can inject
a deterministic "current time" without patching datetime globally.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

import requests

from ..utils.logger import get_logger

log = get_logger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

ALERT_RULES_COLLECTION   = "alert_rules"
ACTIVITY_LOG_COLLECTION  = "activity_log"
FAILED_VIDEOS_COLLECTION = "failed_videos"

DEFAULT_ERROR_RATE_THRESHOLD   = 0.10   # 10 %
DEFAULT_STALL_HOURS            = 2
DEFAULT_FIRESTORE_OPS_PER_MIN  = 1_000
DEFAULT_DM_DAILY_LIMIT         = 1_000  # typical Dailymotion partner cap
DEFAULT_DM_WARN_PCT            = 0.90   # alert at 90 % usage
DEFAULT_DEAD_LETTER_THRESHOLD  = 50


# ── Alert condition registry ──────────────────────────────────────────────────

class AlertCondition(str, Enum):
    ERROR_RATE           = "ERROR_RATE"
    PIPELINE_STALLED     = "PIPELINE_STALLED"
    FIRESTORE_QUOTA      = "FIRESTORE_QUOTA"
    DM_RATE_LIMIT        = "DM_RATE_LIMIT"
    DEAD_LETTER_OVERFLOW = "DEAD_LETTER_OVERFLOW"


# ── Shared query helper ────────────────────────────────────────────────────────

def _query_window(db: Any, since_iso: str) -> list[dict[str, Any]]:
    """
    Return all activity_log event dicts with timestamp >= since_iso.
    Firestore range query; event_type filtering happens in Python to avoid
    requiring composite indexes.
    """
    docs = (
        db.collection(ACTIVITY_LOG_COLLECTION)
        .where("timestamp", ">=", since_iso)
        .stream()
    )
    return [d.to_dict() for d in docs]


# ── Condition evaluators ──────────────────────────────────────────────────────

def _check_error_rate(
    db: Any, rule: dict[str, Any], _now: datetime
) -> tuple[bool, str]:
    """Error rate (blocked + scrape_failed) / total > threshold over 1-hour window."""
    since = (_now - timedelta(hours=1)).isoformat()
    events = _query_window(db, since)

    uploaded = sum(1 for e in events if e.get("event_type") == "VIDEO_UPLOADED")
    failed   = sum(
        1 for e in events
        if e.get("event_type") in {"VIDEO_BLOCKED", "SCRAPE_FAILED"}
    )
    total = uploaded + failed
    if total == 0:
        return False, ""

    rate = failed / total
    threshold = float(rule.get("threshold", DEFAULT_ERROR_RATE_THRESHOLD))
    if rate > threshold:
        return True, (
            f"Pipeline error rate {rate:.1%} exceeds {threshold:.1%} threshold "
            f"(last 1 h: {failed} errors, {uploaded} successes)"
        )
    return False, ""


def _check_pipeline_stalled(
    db: Any, rule: dict[str, Any], _now: datetime
) -> tuple[bool, str]:
    """Zero VIDEO_UPLOADED events in the rolling stall_hours window."""
    stall_hours = int(rule.get("stall_hours", DEFAULT_STALL_HOURS))
    since = (_now - timedelta(hours=stall_hours)).isoformat()
    events = _query_window(db, since)

    uploads = [e for e in events if e.get("event_type") == "VIDEO_UPLOADED"]
    if not uploads:
        return True, (
            f"Zero videos uploaded in the last {stall_hours} hours — "
            "pipeline may be stalled"
        )
    return False, ""


def _check_firestore_quota(
    db: Any, rule: dict[str, Any], _now: datetime
) -> tuple[bool, str]:
    """
    Estimate Firestore ops/min from activity_log events in the last 60 s.
    Each pipeline event represents approximately 4 Firestore reads/writes.
    """
    since = (_now - timedelta(minutes=1)).isoformat()
    events = _query_window(db, since)
    estimated_ops = len(events) * 4
    threshold = int(rule.get("threshold", DEFAULT_FIRESTORE_OPS_PER_MIN))

    if estimated_ops > threshold:
        return True, (
            f"Estimated Firestore ops/min ({estimated_ops}) "
            f"exceeds quota threshold ({threshold})"
        )
    return False, ""


def _check_dm_rate_limit(
    db: Any, rule: dict[str, Any], _now: datetime
) -> tuple[bool, str]:
    """Dailymotion daily upload count approaching depletion (rolling 24-hour window)."""
    since = (_now - timedelta(hours=24)).isoformat()
    events = _query_window(db, since)

    upload_events = {EventType.UPLOAD_VIA_DIRECT_URL, EventType.UPLOAD_VIA_LOCAL}
    count = sum(1 for e in events if e.get("event_type") in upload_events)

    daily_limit = int(rule.get("dm_daily_limit", DEFAULT_DM_DAILY_LIMIT))
    warn_pct    = float(rule.get("threshold", DEFAULT_DM_WARN_PCT))
    pct         = count / daily_limit if daily_limit else 0.0

    if pct >= warn_pct:
        return True, (
            f"Dailymotion API usage {count}/{daily_limit} ({pct:.1%}) "
            f"is approaching the daily rate limit (threshold: {warn_pct:.0%})"
        )
    return False, ""


def _check_dead_letter_overflow(
    db: Any, rule: dict[str, Any], _now: datetime  # noqa: ARG001
) -> tuple[bool, str]:
    """failed_videos collection document count exceeds threshold."""
    threshold = int(rule.get("threshold", DEFAULT_DEAD_LETTER_THRESHOLD))
    # Fetch one more than the threshold to detect overflow cheaply.
    docs = list(
        db.collection(FAILED_VIDEOS_COLLECTION).limit(threshold + 1).stream()
    )
    if len(docs) > threshold:
        return True, (
            f"Dead-letter queue has {len(docs)}+ entries "
            f"(threshold: {threshold}) — manual intervention required"
        )
    return False, ""


# ── Alert dispatch ─────────────────────────────────────────────────────────────

def _dispatch_webhook(url: str, webhook_type: str, message: str) -> None:
    """POST an alert message to a Slack or Discord incoming-webhook URL."""
    if webhook_type == "discord":
        payload: dict[str, str] = {"content": message}
    else:
        payload = {"text": message}
    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
    except Exception as exc:
        log.warning("webhook_delivery_failed", url=url, error=str(exc))


def _fire_alert(
    db: Any, rule: dict[str, Any], message: str, now: datetime
) -> None:
    """Dispatch the webhook and persist last_triggered / last_message in Firestore."""
    webhook_url  = rule.get("webhook_url", "")
    webhook_type = rule.get("webhook_type", "slack")

    if webhook_url:
        _dispatch_webhook(webhook_url, webhook_type, message)

    db.collection(ALERT_RULES_COLLECTION).document(rule["id"]).update(
        {"last_triggered": now.isoformat(), "last_message": message[:512]}
    )
    log.info(
        "alert_fired",
        stage="catalog",
        rule_id=rule.get("id"),
        condition=rule.get("condition"),
        message=message,
    )


# ── Evaluation orchestration ──────────────────────────────────────────────────

_CONDITION_FNS = {
    AlertCondition.ERROR_RATE:           _check_error_rate,
    AlertCondition.PIPELINE_STALLED:     _check_pipeline_stalled,
    AlertCondition.FIRESTORE_QUOTA:      _check_firestore_quota,
    AlertCondition.DM_RATE_LIMIT:        _check_dm_rate_limit,
    AlertCondition.DEAD_LETTER_OVERFLOW: _check_dead_letter_overflow,
}

# Import here to keep Enum names available in _check_dm_rate_limit
from ..utils.events import EventType  # noqa: E402 (post-definition import is intentional)


def _evaluate_rule(
    db: Any, rule: dict[str, Any], now: datetime
) -> None:
    condition = rule.get("condition")
    check_fn = _CONDITION_FNS.get(condition)  # type: ignore[arg-type]
    if check_fn is None:
        log.warning("alert_unknown_condition", condition=condition, rule_id=rule.get("id"))
        return
    try:
        triggered, message = check_fn(db, rule, now)
        if triggered:
            _fire_alert(db, rule, message, now)
    except Exception as exc:
        log.warning(
            "alert_eval_error",
            rule_id=rule.get("id"),
            condition=condition,
            error=str(exc),
        )


def evaluate_all_alerts(
    db: Any,
    _now: datetime | None = None,
) -> None:
    """
    Evaluate every enabled alert rule and dispatch webhooks for triggered conditions.
    Called by APScheduler every 5 minutes; `_now` allows deterministic testing.
    """
    now = _now or datetime.now(timezone.utc)
    try:
        rule_docs = list(db.collection(ALERT_RULES_COLLECTION).stream())
    except Exception as exc:
        log.warning("alert_rules_load_failed", error=str(exc))
        return

    for doc in rule_docs:
        rule = doc.to_dict()
        rule["id"] = doc.id
        if not rule.get("enabled", True):
            continue
        _evaluate_rule(db, rule, now)


# ── Scheduler lifecycle ────────────────────────────────────────────────────────

def start_scheduler(db: Any) -> Any:
    """
    Start the APScheduler BackgroundScheduler that runs evaluate_all_alerts
    every 5 minutes. Returns the scheduler so callers can stop() it if needed.
    """
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler()
    scheduler.add_job(
        evaluate_all_alerts,
        trigger="interval",
        minutes=5,
        args=[db],
        id="alert_evaluator",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.start()
    log.info("alert_scheduler_started", stage="catalog", interval_minutes=5)
    return scheduler
