"""
Zedmora Analytics Warehouse — BigQuery aggregation cron worker.

Reads raw Firestore activity_log events and materialises four analytical tables
inside the ``zedmora_analytics`` BigQuery dataset:

  analytics_daily       — daily throughput + failure summaries
  analytics_hourly      — sub-day granularity upload trends
  analytics_by_channel  — per-source-node track histories
  analytics_by_error_type — error classification distributions

Scheduled via APScheduler (UTC):
  hourly  :00  — run_hourly_aggregation  (covers the previous complete hour)
  daily 00:00  — run_daily_aggregation   (covers the previous UTC day)
"""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog

log = structlog.get_logger(__name__)

# ── BigQuery config ────────────────────────────────────────────────────────────
BQ_DATASET = "zedmora_analytics"

TABLE_DAILY          = "analytics_daily"
TABLE_HOURLY         = "analytics_hourly"
TABLE_BY_CHANNEL     = "analytics_by_channel"
TABLE_BY_ERROR_TYPE  = "analytics_by_error_type"

FIRESTORE_COLLECTION = "activity_log"

_ERROR_TYPES           = frozenset({"SCRAPE_FAILED", "VIDEO_BLOCKED"})
_UPLOAD_SUCCESS_TYPES  = frozenset({"VIDEO_UPLOADED", "UPLOAD_VIA_DIRECT_URL", "UPLOAD_VIA_LOCAL"})


# ── BigQuery schema helpers ────────────────────────────────────────────────────

def _schema_daily():
    from google.cloud import bigquery as bq
    return [
        bq.SchemaField("date",            "DATE",      mode="REQUIRED"),
        bq.SchemaField("total_events",    "INTEGER"),
        bq.SchemaField("videos_uploaded", "INTEGER"),
        bq.SchemaField("videos_blocked",  "INTEGER"),
        bq.SchemaField("scrape_failures", "INTEGER"),
        bq.SchemaField("upload_retries",  "INTEGER"),
        bq.SchemaField("success_rate",    "FLOAT"),
        bq.SchemaField("created_at",      "TIMESTAMP"),
    ]


def _schema_hourly():
    from google.cloud import bigquery as bq
    return [
        bq.SchemaField("hour_ts",         "TIMESTAMP", mode="REQUIRED"),
        bq.SchemaField("total_events",    "INTEGER"),
        bq.SchemaField("videos_uploaded", "INTEGER"),
        bq.SchemaField("videos_blocked",  "INTEGER"),
        bq.SchemaField("scrape_failures", "INTEGER"),
        bq.SchemaField("upload_retries",  "INTEGER"),
        bq.SchemaField("success_rate",    "FLOAT"),
        bq.SchemaField("created_at",      "TIMESTAMP"),
    ]


def _schema_by_channel():
    from google.cloud import bigquery as bq
    return [
        bq.SchemaField("date",              "DATE",   mode="REQUIRED"),
        bq.SchemaField("channel",           "STRING", mode="REQUIRED"),
        bq.SchemaField("scrapes_completed", "INTEGER"),
        bq.SchemaField("videos_discovered", "INTEGER"),
        bq.SchemaField("videos_uploaded",   "INTEGER"),
        bq.SchemaField("videos_blocked",    "INTEGER"),
        bq.SchemaField("success_rate",      "FLOAT"),
        bq.SchemaField("created_at",        "TIMESTAMP"),
    ]


def _schema_by_error_type():
    from google.cloud import bigquery as bq
    return [
        bq.SchemaField("date",       "DATE",   mode="REQUIRED"),
        bq.SchemaField("error_type", "STRING", mode="REQUIRED"),
        bq.SchemaField("count",      "INTEGER"),
        bq.SchemaField("percentage", "FLOAT"),
        bq.SchemaField("created_at", "TIMESTAMP"),
    ]


# ── Table / dataset provisioning ───────────────────────────────────────────────

def _ensure_dataset(bq_client: Any) -> None:
    from google.cloud import bigquery as bq
    from google.api_core.exceptions import Conflict
    dataset = bq.Dataset(f"{bq_client.project}.{BQ_DATASET}")
    dataset.location = "US"
    try:
        bq_client.create_dataset(dataset)
        log.info("bq_dataset_created", dataset=BQ_DATASET)
    except Conflict:
        pass  # Already exists


def _ensure_tables(bq_client: Any) -> None:
    """Create all four analytics tables if they don't already exist."""
    from google.cloud import bigquery as bq
    from google.api_core.exceptions import Conflict
    _ensure_dataset(bq_client)
    project = bq_client.project
    for name, schema in [
        (TABLE_DAILY,         _schema_daily()),
        (TABLE_HOURLY,        _schema_hourly()),
        (TABLE_BY_CHANNEL,    _schema_by_channel()),
        (TABLE_BY_ERROR_TYPE, _schema_by_error_type()),
    ]:
        ref = bq.Table(f"{project}.{BQ_DATASET}.{name}", schema=schema)
        try:
            bq_client.create_table(ref)
            log.info("bq_table_created", table=name)
        except Conflict:
            pass


# ── Firestore fetch ────────────────────────────────────────────────────────────

def _fetch_events(db: Any, since_iso: str, until_iso: str) -> list[dict]:
    """Return all activity_log documents in the half-open interval [since, until)."""
    t0 = time.monotonic()
    stream = (
        db.collection(FIRESTORE_COLLECTION)
        .where("timestamp", ">=", since_iso)
        .where("timestamp", "<",  until_iso)
        .stream()
    )
    events = [d.to_dict() for d in stream]
    log.info("firestore_events_fetched",
             count=len(events),
             duration_ms=round((time.monotonic() - t0) * 1000))
    return events


# ── Pure aggregation functions (no I/O) ───────────────────────────────────────

def _count_by_type(events: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for e in events:
        counts[e.get("event_type", "UNKNOWN")] += 1
    return dict(counts)


def _success_rate(uploaded: int, blocked: int, failed: int) -> float:
    total = uploaded + blocked + failed
    return round(uploaded / total * 100, 2) if total else 0.0


def aggregate_daily(events: list[dict], date_str: str, created_at: str) -> dict:
    """
    Compute one analytics_daily row from a batch of events.

    All fields are serialisable to BigQuery (str dates, int/float counts).
    Public so unit tests can call it directly without I/O.
    """
    counts   = _count_by_type(events)
    uploaded = counts.get("VIDEO_UPLOADED", 0)
    blocked  = counts.get("VIDEO_BLOCKED",  0)
    failures = counts.get("SCRAPE_FAILED",  0)
    retries  = counts.get("UPLOAD_RETRY",   0)
    return {
        "date":            date_str,
        "total_events":    len(events),
        "videos_uploaded": uploaded,
        "videos_blocked":  blocked,
        "scrape_failures": failures,
        "upload_retries":  retries,
        "success_rate":    _success_rate(uploaded, blocked, failures),
        "created_at":      created_at,
    }


def aggregate_hourly(events: list[dict], hour_ts: str, created_at: str) -> dict:
    """Compute one analytics_hourly row from a batch of events."""
    counts   = _count_by_type(events)
    uploaded = counts.get("VIDEO_UPLOADED", 0)
    blocked  = counts.get("VIDEO_BLOCKED",  0)
    failures = counts.get("SCRAPE_FAILED",  0)
    retries  = counts.get("UPLOAD_RETRY",   0)
    return {
        "hour_ts":         hour_ts,
        "total_events":    len(events),
        "videos_uploaded": uploaded,
        "videos_blocked":  blocked,
        "scrape_failures": failures,
        "upload_retries":  retries,
        "success_rate":    _success_rate(uploaded, blocked, failures),
        "created_at":      created_at,
    }


def aggregate_by_channel(events: list[dict], date_str: str, created_at: str) -> list[dict]:
    """
    Compute one analytics_by_channel row per channel from a batch of events.

    Events without a ``channel`` field are bucketed as ``"unknown"``.
    """
    cmap: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for e in events:
        ch = e.get("channel") or "unknown"
        et = e.get("event_type", "")
        cmap[ch]["total"] += 1
        if et == "SCRAPE_COMPLETED": cmap[ch]["scrapes_completed"] += 1
        if et == "VIDEO_DISCOVERED": cmap[ch]["videos_discovered"] += 1
        if et == "VIDEO_UPLOADED":   cmap[ch]["videos_uploaded"]   += 1
        if et == "VIDEO_BLOCKED":    cmap[ch]["videos_blocked"]    += 1

    rows = []
    for channel, c in cmap.items():
        up = c["videos_uploaded"]
        bl = c["videos_blocked"]
        rows.append({
            "date":              date_str,
            "channel":           channel,
            "scrapes_completed": c["scrapes_completed"],
            "videos_discovered": c["videos_discovered"],
            "videos_uploaded":   up,
            "videos_blocked":    bl,
            "success_rate":      _success_rate(up, bl, 0),
            "created_at":        created_at,
        })
    return rows


def aggregate_by_error_type(events: list[dict], date_str: str, created_at: str) -> list[dict]:
    """
    Compute one analytics_by_error_type row per error category from a batch of events.

    Tracked error types: SCRAPE_FAILED, VIDEO_BLOCKED, UPLOAD_RETRY.
    """
    counted: dict[str, int] = defaultdict(int)
    for e in events:
        et = e.get("event_type", "")
        if et in _ERROR_TYPES or et == "UPLOAD_RETRY":
            counted[et] += 1

    total = sum(counted.values())
    return [
        {
            "date":       date_str,
            "error_type": et,
            "count":      cnt,
            "percentage": round(cnt / total * 100, 2) if total else 0.0,
            "created_at": created_at,
        }
        for et, cnt in counted.items()
    ]


# ── BigQuery streaming insert ──────────────────────────────────────────────────

def _stream_to_bq(bq_client: Any, table_name: str, rows: list[dict]) -> list:
    """Insert rows via BigQuery streaming API. Returns BQ error list (empty = OK)."""
    if not rows:
        return []
    table_ref = f"{bq_client.project}.{BQ_DATASET}.{table_name}"
    errors = bq_client.insert_rows_json(table_ref, rows)
    if errors:
        log.error("bq_insert_errors", table=table_name, sample=errors[:2])
    else:
        log.info("bq_rows_inserted", table=table_name, count=len(rows))
    return errors


# ── Job runners ────────────────────────────────────────────────────────────────

def run_daily_aggregation(
    db: Any,
    bq_client: Any,
    _now: datetime | None = None,
) -> dict:
    """
    Aggregate the previous UTC calendar day into:
      analytics_daily, analytics_by_channel, analytics_by_error_type.

    Args:
        db:        Firestore client.
        bq_client: BigQuery client (project attribute required).
        _now:      Override the current UTC time (for deterministic tests).

    Returns:
        Summary dict with event/row counts and wall-clock duration_ms.
    """
    t_start = time.monotonic()
    now = _now or datetime.now(timezone.utc)

    today     = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    since_iso  = yesterday.isoformat()
    until_iso  = today.isoformat()
    date_str   = yesterday.date().isoformat()
    created_at = now.isoformat()

    log.info("warehouse_daily_start", date=date_str)
    _ensure_tables(bq_client)

    events       = _fetch_events(db, since_iso, until_iso)
    daily_row    = aggregate_daily(events, date_str, created_at)
    channel_rows = aggregate_by_channel(events, date_str, created_at)
    error_rows   = aggregate_by_error_type(events, date_str, created_at)

    _stream_to_bq(bq_client, TABLE_DAILY,         [daily_row])
    _stream_to_bq(bq_client, TABLE_BY_CHANNEL,    channel_rows)
    _stream_to_bq(bq_client, TABLE_BY_ERROR_TYPE, error_rows)

    duration_ms = round((time.monotonic() - t_start) * 1000)
    log.info("warehouse_daily_done",
             date=date_str, events=len(events),
             channels=len(channel_rows), error_types=len(error_rows),
             duration_ms=duration_ms)

    return {
        "date":       date_str,
        "events":     len(events),
        "channels":   len(channel_rows),
        "error_rows": len(error_rows),
        "duration_ms": duration_ms,
    }


def run_hourly_aggregation(
    db: Any,
    bq_client: Any,
    _now: datetime | None = None,
) -> dict:
    """
    Aggregate the previous complete UTC hour into analytics_hourly.

    Args:
        _now: Override the current UTC time (for deterministic tests).

    Returns:
        Summary dict with event count and wall-clock duration_ms.
    """
    t_start = time.monotonic()
    now = _now or datetime.now(timezone.utc)

    current_hour = now.replace(minute=0, second=0, microsecond=0)
    prev_hour    = current_hour - timedelta(hours=1)
    since_iso    = prev_hour.isoformat()
    until_iso    = current_hour.isoformat()
    hour_ts      = prev_hour.isoformat()
    created_at   = now.isoformat()

    log.info("warehouse_hourly_start", hour=hour_ts)
    _ensure_tables(bq_client)

    events     = _fetch_events(db, since_iso, until_iso)
    hourly_row = aggregate_hourly(events, hour_ts, created_at)
    _stream_to_bq(bq_client, TABLE_HOURLY, [hourly_row])

    duration_ms = round((time.monotonic() - t_start) * 1000)
    log.info("warehouse_hourly_done",
             hour=hour_ts, events=len(events), duration_ms=duration_ms)

    return {"hour_ts": hour_ts, "events": len(events), "duration_ms": duration_ms}


# ── Scheduler bootstrap ────────────────────────────────────────────────────────

def start_warehouse_scheduler(db: Any, bq_client: Any) -> Any:
    """
    Start an APScheduler BackgroundScheduler for warehouse cron jobs.

    Jobs:
      warehouse_daily  — every day at 00:00 UTC
      warehouse_hourly — every hour at :00

    Returns the running scheduler; call .shutdown() to stop.
    """
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        run_daily_aggregation,
        trigger="cron", hour=0, minute=0,
        args=[db, bq_client],
        id="warehouse_daily", replace_existing=True, max_instances=1,
    )
    scheduler.add_job(
        run_hourly_aggregation,
        trigger="cron", minute=0,
        args=[db, bq_client],
        id="warehouse_hourly", replace_existing=True, max_instances=1,
    )
    scheduler.start()
    log.info("warehouse_scheduler_started")
    return scheduler
