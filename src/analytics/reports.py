"""
Zedmora Monthly Infrastructure Report

Scheduled for the 1st of every month at 00:05 UTC (5 min after the daily
warehouse job). Queries BigQuery analytics tables for the previous month's data,
computes infrastructure resource utilisation, and emits actionable optimisation
recommendations.

Recommendations are written to Firestore ``monthly_reports/{YYYY-MM}`` and
structured-logged for ingestion by downstream alerting systems.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog

from .warehouse import BQ_DATASET, TABLE_BY_CHANNEL, TABLE_BY_ERROR_TYPE, TABLE_DAILY

log = structlog.get_logger(__name__)

REPORTS_COLLECTION = "monthly_reports"

# ── Recommendation thresholds ─────────────────────────────────────────────────
_ERROR_RATE_WARN      = 10.0   # % total outcomes → recommend retry tuning
_BLOCK_RATE_WARN      = 20.0   # % per-channel outcomes → recommend channel limits
_PEAK_AVG_RATIO_WARN  = 3.0    # multiplier → recommend burst auto-scaling
_LOW_UPLOAD_THRESHOLD = 1.0    # avg uploads/day → flag idle channels
_RETRY_SATURATION     = 30.0   # % of all errors → flag retry overhead


# ── BigQuery query helpers ─────────────────────────────────────────────────────

def _month_range(year: int, month: int) -> tuple[str, str]:
    """Return (first_day_iso, exclusive_next_month_first_day_iso) for a given month."""
    first = f"{year:04d}-{month:02d}-01"
    if month == 12:
        nxt = f"{year + 1:04d}-01-01"
    else:
        nxt = f"{year:04d}-{month + 1:02d}-01"
    return first, nxt


def _query_daily(bq_client: Any, project: str, year: int, month: int) -> list[dict]:
    """Fetch all analytics_daily rows for the given month, ordered by date asc."""
    first, nxt = _month_range(year, month)
    sql = f"""
        SELECT
          date,
          total_events,
          videos_uploaded,
          videos_blocked,
          scrape_failures,
          upload_retries,
          success_rate
        FROM `{project}.{BQ_DATASET}.{TABLE_DAILY}`
        WHERE date >= '{first}' AND date < '{nxt}'
        ORDER BY date ASC
    """
    return [dict(row) for row in bq_client.query(sql).result()]


def _query_by_channel(bq_client: Any, project: str, year: int, month: int) -> list[dict]:
    """Aggregate per-channel totals across the given month."""
    first, nxt = _month_range(year, month)
    sql = f"""
        SELECT
          channel,
          SUM(videos_uploaded)   AS total_uploaded,
          SUM(videos_blocked)    AS total_blocked,
          SUM(scrapes_completed) AS total_scrapes,
          AVG(success_rate)      AS avg_success_rate
        FROM `{project}.{BQ_DATASET}.{TABLE_BY_CHANNEL}`
        WHERE date >= '{first}' AND date < '{nxt}'
        GROUP BY channel
        ORDER BY total_uploaded DESC
    """
    return [dict(row) for row in bq_client.query(sql).result()]


def _query_by_error_type(bq_client: Any, project: str, year: int, month: int) -> list[dict]:
    """Aggregate error type counts across the given month."""
    first, nxt = _month_range(year, month)
    sql = f"""
        SELECT
          error_type,
          SUM(count)      AS total_count,
          AVG(percentage) AS avg_percentage
        FROM `{project}.{BQ_DATASET}.{TABLE_BY_ERROR_TYPE}`
        WHERE date >= '{first}' AND date < '{nxt}'
        GROUP BY error_type
        ORDER BY total_count DESC
    """
    return [dict(row) for row in bq_client.query(sql).result()]


# ── Recommendation engine (pure — no I/O, public for tests) ──────────────────

def compute_optimizations(
    daily_rows: list[dict],
    channel_rows: list[dict],
    error_rows: list[dict],
) -> list[dict]:
    """
    Analyse monthly aggregates and return a list of actionable optimisation
    recommendations.  Each recommendation contains:
        priority : "HIGH" | "MEDIUM" | "LOW" | "INFO"
        category : "reliability" | "scaling" | "channel" | "health" | "data"
        title    : short human-readable heading
        detail   : specific, actionable explanation

    Public so unit tests can call it without any BigQuery or Firestore access.
    """
    if not daily_rows:
        return [{
            "priority": "INFO",
            "category": "data",
            "title":    "No analytics data for this period",
            "detail":   "The warehouse has not recorded any events for the reporting period. "
                        "Verify the warehouse scheduler is running.",
        }]

    recs: list[dict] = []
    days = len(daily_rows)

    total_uploaded = sum(int(r.get("videos_uploaded", 0)) for r in daily_rows)
    total_blocked  = sum(int(r.get("videos_blocked",  0)) for r in daily_rows)
    total_failures = sum(int(r.get("scrape_failures", 0)) for r in daily_rows)
    total_retries  = sum(int(r.get("upload_retries",  0)) for r in daily_rows)
    total_events   = sum(int(r.get("total_events",    0)) for r in daily_rows)

    avg_daily   = total_uploaded / days if days else 0
    peak_daily  = max((int(r.get("videos_uploaded", 0)) for r in daily_rows), default=0)
    total_outcomes = total_uploaded + total_blocked + total_failures

    # ── 1. Overall error rate ─────────────────────────────────────────────────
    if total_outcomes > 0:
        error_rate = (total_blocked + total_failures) / total_outcomes * 100
        if error_rate > _ERROR_RATE_WARN:
            recs.append({
                "priority": "HIGH",
                "category": "reliability",
                "title":    f"Pipeline error rate elevated: {error_rate:.1f}%",
                "detail":   (
                    f"{total_blocked} blocked + {total_failures} scrape failures "
                    f"out of {total_outcomes} total outcomes. "
                    "Actions: raise retry ceiling in retry_policy.py, "
                    "add per-channel circuit breaker, audit DM rate-limit headroom."
                ),
            })

    # ── 2. Peak-to-average upload ratio (burst pressure) ─────────────────────
    if avg_daily > 0:
        ratio = peak_daily / avg_daily
        if ratio > _PEAK_AVG_RATIO_WARN:
            recs.append({
                "priority": "MEDIUM",
                "category": "scaling",
                "title":    f"High peak-to-average ratio: {ratio:.1f}×",
                "detail":   (
                    f"Peak day: {peak_daily} uploads vs {avg_daily:.1f} daily average. "
                    "Actions: configure auto-scaling trigger at 2× average throughput, "
                    "flatten scrape schedules with randomised start times, "
                    "or add a request-queuing layer upstream of the upload worker."
                ),
            })

    # ── 3. Per-channel block rates ────────────────────────────────────────────
    for ch in channel_rows:
        up  = int(ch.get("total_uploaded", 0))
        bl  = int(ch.get("total_blocked",  0))
        tot = up + bl
        if tot < 10:
            continue  # too few samples
        block_rate = bl / tot * 100
        if block_rate > _BLOCK_RATE_WARN:
            recs.append({
                "priority": "MEDIUM",
                "category": "channel",
                "title":    f"High block rate on '{ch['channel']}': {block_rate:.1f}%",
                "detail":   (
                    f"{bl}/{tot} videos blocked on channel '{ch['channel']}'. "
                    "Actions: reduce scrape concurrency, add request jitter, "
                    "verify content-eligibility filters, check for paywall changes."
                ),
            })

        # ── 4. Low-throughput channels ────────────────────────────────────────
        if int(ch.get("total_scrapes", 0)) > 5 and (up / days if days else 0) < _LOW_UPLOAD_THRESHOLD:
            recs.append({
                "priority": "LOW",
                "category": "channel",
                "title":    f"Low-throughput channel '{ch['channel']}'",
                "detail":   (
                    f"Only {up} uploads over {days} days despite "
                    f"{ch.get('total_scrapes', 0)} scrapes. "
                    "Actions: audit channel URL patterns, validate discovery filters, "
                    "or remove from active rotation if consistently unproductive."
                ),
            })

    # ── 5. Retry saturation ───────────────────────────────────────────────────
    for et in error_rows:
        if et.get("error_type") == "UPLOAD_RETRY":
            avg_pct = float(et.get("avg_percentage", 0))
            if avg_pct > _RETRY_SATURATION:
                recs.append({
                    "priority": "HIGH",
                    "category": "reliability",
                    "title":    f"Upload retry rate critically high: {avg_pct:.1f}% of errors",
                    "detail":   (
                        f"UPLOAD_RETRY averaged {avg_pct:.1f}% of all error events. "
                        "Actions: investigate DM API latency, add an exponential "
                        "back-off ceiling to retry_policy.py, "
                        "implement pre-upload connectivity health check."
                    ),
                })

    # ── 6. Resource efficiency summary ────────────────────────────────────────
    recs.append({
        "priority": "INFO",
        "category": "health",
        "title":    "Monthly resource summary",
        "detail":   (
            f"Period: {days} active days. "
            f"Throughput: {total_uploaded} uploads, {avg_daily:.1f}/day average, "
            f"peak {peak_daily}/day. "
            f"Reliability: {(total_uploaded / total_outcomes * 100) if total_outcomes else 0:.1f}% success rate. "
            f"Retries: {total_retries}. Events processed: {total_events:,}."
        ),
    })

    return recs


# ── Report runner ──────────────────────────────────────────────────────────────

def generate_monthly_report(
    db: Any,
    bq_client: Any,
    _now: datetime | None = None,
) -> dict:
    """
    Generate the monthly infrastructure report for the previous calendar month.

    Persists the full report to Firestore ``monthly_reports/{YYYY-MM}`` and
    returns the report dict.

    Args:
        db:        Firestore client (or None — skips Firestore write).
        bq_client: BigQuery client with .project and .query() available.
        _now:      Override current UTC time for deterministic tests.
    """
    t_start = time.monotonic()
    now = _now or datetime.now(timezone.utc)

    # Report covers the PREVIOUS calendar month
    first_this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_last  = first_this_month - timedelta(seconds=1)
    year  = last_month_last.year
    month = last_month_last.month
    key   = f"{year:04d}-{month:02d}"
    project = bq_client.project

    log.info("monthly_report_start", period=key)

    daily_rows   = _query_daily(bq_client, project, year, month)
    channel_rows = _query_by_channel(bq_client, project, year, month)
    error_rows   = _query_by_error_type(bq_client, project, year, month)
    recs         = compute_optimizations(daily_rows, channel_rows, error_rows)

    report = {
        "period":        key,
        "year":          year,
        "month":         month,
        "generated_at":  now.isoformat(),
        "summary": {
            "days_with_data":  len(daily_rows),
            "total_uploaded":  sum(int(r.get("videos_uploaded", 0)) for r in daily_rows),
            "total_blocked":   sum(int(r.get("videos_blocked",  0)) for r in daily_rows),
            "total_failures":  sum(int(r.get("scrape_failures", 0)) for r in daily_rows),
            "active_channels": len(channel_rows),
            "total_events":    sum(int(r.get("total_events",    0)) for r in daily_rows),
        },
        "recommendations": recs,
        "daily_data":      daily_rows,
        "channel_data":    channel_rows,
        "error_data":      error_rows,
    }

    if db is not None:
        db.collection(REPORTS_COLLECTION).document(key).set(report)
        log.info("monthly_report_saved", period=key)

    duration_ms = round((time.monotonic() - t_start) * 1000)
    log.info("monthly_report_done",
             period=key, recommendations=len(recs), duration_ms=duration_ms)
    return report


# ── Scheduler bootstrap ────────────────────────────────────────────────────────

def start_report_scheduler(db: Any, bq_client: Any) -> Any:
    """
    Start an APScheduler BackgroundScheduler for the monthly report job.

    Runs on the 1st of every month at 00:05 UTC (after the daily warehouse job).
    Returns the running scheduler; call .shutdown() to stop.
    """
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        generate_monthly_report,
        trigger="cron", day=1, hour=0, minute=5,
        args=[db, bq_client],
        id="monthly_report", replace_existing=True, max_instances=1,
    )
    scheduler.start()
    log.info("report_scheduler_started")
    return scheduler
