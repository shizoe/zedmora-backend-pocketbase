"""
Primary FastAPI entry-point for the Zedmora Orchestrator API.

Extends the base health application with:
  - CORS middleware for the React SPA dev-server
  - Dashboard data endpoints consumed by TanStack Query
  - Analytics endpoints querying BigQuery aggregate tables
  - Static asset serving for the production React SPA at /dashboard

Dashboard endpoints:
  GET  /api/stats                   24-hour pipeline summary from activity_log
  GET  /api/channels                per-channel scrape/upload/block counts (24 h)
  GET  /api/videos                  ingestion_ledger with optional video_id/status filter
  GET  /api/errors                  failed_videos dead-letter collection
  POST /api/retry                   remove entries from dead-letter, reset ledger status

Analytics endpoints (BigQuery):
  GET  /api/analytics/daily         rolling N-day daily aggregates
  GET  /api/analytics/hourly        rolling N-hour hourly aggregates
  GET  /api/analytics/by-channel    per-channel breakdown for date range
  GET  /api/analytics/by-error-type error classification distribution
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from google.api_core.exceptions import ResourceExhausted as _QuotaExceeded

from .health import app  # extend the existing FastAPI instance in-place

# ── Firebase Admin SDK bootstrap ───────────────────────────────────────────────
# The pipeline worker initialises Firebase inside get_firestore_client().
# When the API runs as a standalone gunicorn process that code path is never
# executed, so firebase_admin._apps stays empty and every call to
# firestore.client() raises "The default Firebase app does not exist".
# _get_db() catches that and returns None, making every dashboard endpoint
# return empty data and the health check report firestore: FAIL.
# Initialising here — at module-load time, before any request — fixes that.
import os as _os
import firebase_admin as _firebase_admin
from firebase_admin import credentials as _fb_credentials


def _init_firebase_admin() -> None:
    """Initialise Firebase Admin SDK once for the API worker process."""
    if _firebase_admin._apps:
        return  # already done (e.g. test fixtures or multiple imports)
    try:
        _creds_path = (
            _os.environ.get("FIREBASE_CREDENTIALS_PATH")
            or _os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        )
        if _creds_path:
            _firebase_admin.initialize_app(_fb_credentials.Certificate(_creds_path))
        else:
            _firebase_admin.initialize_app()  # Application Default Credentials fallback
    except Exception as _exc:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "Firebase Admin SDK init failed at API startup: %s — Firestore "
            "endpoints will return empty data until credentials are configured.",
            _exc,
        )


_init_firebase_admin()

# ── CORS ───────────────────────────────────────────────────────────────────────
# Defaults permit the Vite dev-server (5173) and localhost.
# Set CORS_ALLOWED_ORIGINS=https://dash.example.com,https://example.com in
# production to add your public domain on top of the defaults.

_DEFAULT_ORIGINS = ["http://localhost:5173", "http://localhost:8888"]
_extra = [o.strip() for o in _os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
_allowed_origins = list(dict.fromkeys(_DEFAULT_ORIGINS + _extra))  # dedup, preserve order

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
    allow_credentials=False,
)


# ── Firestore lazy accessor ────────────────────────────────────────────────────

def _get_db() -> Any | None:
    """Return a Firestore client or None when firebase_admin is unavailable."""
    try:
        from firebase_admin import firestore as _fs
        return _fs.client()
    except Exception:
        return None


# ── Request / response models ──────────────────────────────────────────────────

class RetryRequest(BaseModel):
    video_ids: list[str]


# ── GET /api/stats ─────────────────────────────────────────────────────────────

@app.get("/api/stats", tags=["dashboard"])
async def get_stats() -> dict[str, Any]:
    """
    24-hour pipeline summary computed from activity_log events.
    Returns empty stats with an error key when Firestore is unavailable.
    """
    db = _get_db()
    if db is None:
        return {
            "uploads_24h": 0, "blocked_24h": 0, "failed_24h": 0,
            "success_rate": 0.0, "uploads_per_hour": 0.0,
            "error": "firestore_unavailable",
        }

    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    try:
        events = [
            d.to_dict()
            for d in db.collection("activity_log").where("timestamp", ">=", since).stream()
        ]
    except _QuotaExceeded:
        return {
            "uploads_24h": 0, "blocked_24h": 0, "failed_24h": 0,
            "success_rate": 0.0, "uploads_per_hour": 0.0,
            "total_events": 0, "error": "quota_exceeded",
        }

    uploads = sum(1 for e in events if e.get("event_type") == "VIDEO_UPLOADED")
    blocked  = sum(1 for e in events if e.get("event_type") == "VIDEO_BLOCKED")
    failed   = sum(1 for e in events if e.get("event_type") == "SCRAPE_FAILED")
    total = uploads + blocked + failed

    return {
        "uploads_24h":      uploads,
        "blocked_24h":      blocked,
        "failed_24h":       failed,
        "success_rate":     round(uploads / total * 100 if total else 0.0, 1),
        "uploads_per_hour": round(uploads / 24, 2),
        "total_events":     len(events),
    }


# ── GET /api/channels ─────────────────────────────────────────────────────────

@app.get("/api/channels", tags=["dashboard"])
async def get_channels() -> list[dict[str, Any]]:
    """Per-channel scrape / upload / block summary for the last 24 hours."""
    db = _get_db()
    if db is None:
        return []

    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    channels: dict[str, dict[str, Any]] = {}

    try:
        docs = db.collection("activity_log").where("timestamp", ">=", since).stream()
        for doc in docs:
            e  = doc.to_dict()
            ch = e.get("channel") or "unknown"
            if ch not in channels:
                channels[ch] = {
                    "channel": ch, "scrapes": 0, "uploads": 0,
                    "blocked": 0, "last_event": "",
                }
            et = e.get("event_type", "")
            if et == "SCRAPE_COMPLETED":
                channels[ch]["scrapes"] += 1
            elif et == "VIDEO_UPLOADED":
                channels[ch]["uploads"] += 1
            elif et == "VIDEO_BLOCKED":
                channels[ch]["blocked"] += 1
            ts = e.get("timestamp", "")
            if ts > channels[ch]["last_event"]:
                channels[ch]["last_event"] = ts
    except _QuotaExceeded:
        return []

    return sorted(channels.values(), key=lambda c: c["last_event"], reverse=True)


# ── GET /api/videos ───────────────────────────────────────────────────────────

@app.get("/api/videos", tags=["dashboard"])
async def get_videos(
    video_id: str | None = Query(None, description="Prefix filter on video ID"),
    status:   str | None = Query(None, description="COMPLETED | FAILED | BLOCKED | IN_PROGRESS"),
    limit:    int        = Query(50, ge=1, le=200),
) -> list[dict[str, Any]]:
    """Ingestion ledger entries with optional ID prefix search and status filter."""
    db = _get_db()
    if db is None:
        return []

    q = db.collection("ingestion_ledger")
    if status:
        q = q.where("status", "==", status.upper())

    try:
        docs = list(q.limit(limit * 2).stream())
    except _QuotaExceeded:
        return []

    results: list[dict[str, Any]] = []
    for doc in docs:
        if video_id and not doc.id.startswith(video_id):
            continue
        d = doc.to_dict()
        results.append({
            "video_id":   doc.id,
            "status":     d.get("status", "UNKNOWN"),
            "updated_at": str(d.get("updated_at", "")),
            "error":      (d.get("error") or "")[:200],
        })
        if len(results) >= limit:
            break

    return results


# ── GET /api/errors ───────────────────────────────────────────────────────────

@app.get("/api/errors", tags=["dashboard"])
async def get_errors(
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """Dead-letter entries from the failed_videos collection."""
    db = _get_db()
    if db is None:
        return []

    results: list[dict[str, Any]] = []
    try:
        for doc in db.collection("failed_videos").limit(limit).stream():
            d = doc.to_dict()
            results.append({
                "video_id":    doc.id,
                "title":       d.get("title", ""),
                "source_url":  d.get("source_url", ""),
                "retry_count": d.get("retry_count", 0),
                "error":       (d.get("error") or "")[:500],
                "failed_at":   str(d.get("failed_at", "")),
            })
    except _QuotaExceeded:
        pass
    return results


# ── POST /api/retry ───────────────────────────────────────────────────────────

@app.post("/api/retry", tags=["dashboard"])
async def retry_videos(body: RetryRequest) -> dict[str, Any]:
    """
    Remove video(s) from failed_videos and delete their ingestion_ledger entry
    so the next pipeline run picks them up as new.

    Hard cap of 50 video IDs per request to keep Firestore batch sizes safe.
    """
    if not body.video_ids:
        return {"retried": 0}

    db = _get_db()
    if db is None:
        return {"retried": 0, "error": "firestore_unavailable"}

    ids = body.video_ids[:50]
    batch = db.batch()
    for vid in ids:
        batch.delete(db.collection("failed_videos").document(vid))
        batch.delete(db.collection("ingestion_ledger").document(vid))
    batch.commit()

    return {"retried": len(ids)}


# ── BigQuery lazy accessor ────────────────────────────────────────────────────

def _get_bq_client() -> Any | None:
    """Return a BigQuery client or None when google-cloud-bigquery is unavailable."""
    try:
        from google.cloud import bigquery as bq
        return bq.Client()
    except Exception:
        return None


# ── GET /api/analytics/daily ──────────────────────────────────────────────────

@app.get("/api/analytics/daily", tags=["analytics"])
async def get_analytics_daily(
    days: int = Query(30, ge=1, le=365, description="Number of trailing calendar days"),
) -> list[dict[str, Any]]:
    """
    Rolling N-day daily aggregates from analytics_daily BigQuery table.
    Returns empty list when BigQuery is unavailable.
    """
    bq = _get_bq_client()
    if bq is None:
        return []

    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    sql = f"""
        SELECT
          date, total_events, videos_uploaded, videos_blocked,
          scrape_failures, upload_retries, success_rate
        FROM `{bq.project}.zedmora_analytics.analytics_daily`
        WHERE date >= '{since}'
        ORDER BY date ASC
        LIMIT {days}
    """
    try:
        return [dict(row) for row in bq.query(sql).result()]
    except Exception:
        return []


# ── GET /api/analytics/hourly ─────────────────────────────────────────────────

@app.get("/api/analytics/hourly", tags=["analytics"])
async def get_analytics_hourly(
    hours: int = Query(24, ge=1, le=168, description="Number of trailing hours"),
) -> list[dict[str, Any]]:
    """Rolling N-hour aggregates from analytics_hourly BigQuery table."""
    bq = _get_bq_client()
    if bq is None:
        return []

    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    sql = f"""
        SELECT
          hour_ts, total_events, videos_uploaded, videos_blocked,
          scrape_failures, upload_retries, success_rate
        FROM `{bq.project}.zedmora_analytics.analytics_hourly`
        WHERE hour_ts >= '{since}'
        ORDER BY hour_ts ASC
        LIMIT {hours}
    """
    try:
        return [
            {**dict(row), "hour_ts": str(row["hour_ts"])}
            for row in bq.query(sql).result()
        ]
    except Exception:
        return []


# ── GET /api/analytics/by-channel ─────────────────────────────────────────────

@app.get("/api/analytics/by-channel", tags=["analytics"])
async def get_analytics_by_channel(
    days: int = Query(30, ge=1, le=365),
) -> list[dict[str, Any]]:
    """Per-channel aggregates (sum over N-day window) from analytics_by_channel."""
    bq = _get_bq_client()
    if bq is None:
        return []

    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    sql = f"""
        SELECT
          channel,
          SUM(videos_uploaded)   AS videos_uploaded,
          SUM(videos_blocked)    AS videos_blocked,
          SUM(scrapes_completed) AS scrapes_completed,
          SUM(videos_discovered) AS videos_discovered,
          AVG(success_rate)      AS avg_success_rate
        FROM `{bq.project}.zedmora_analytics.analytics_by_channel`
        WHERE date >= '{since}'
        GROUP BY channel
        ORDER BY videos_uploaded DESC
        LIMIT 50
    """
    try:
        return [dict(row) for row in bq.query(sql).result()]
    except Exception:
        return []


# ── GET /api/analytics/by-error-type ─────────────────────────────────────────

@app.get("/api/analytics/by-error-type", tags=["analytics"])
async def get_analytics_by_error_type(
    days: int = Query(30, ge=1, le=365),
) -> list[dict[str, Any]]:
    """Error classification distribution (summed over N-day window)."""
    bq = _get_bq_client()
    if bq is None:
        return []

    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    sql = f"""
        SELECT
          error_type,
          SUM(count)      AS total_count,
          AVG(percentage) AS avg_percentage
        FROM `{bq.project}.zedmora_analytics.analytics_by_error_type`
        WHERE date >= '{since}'
        GROUP BY error_type
        ORDER BY total_count DESC
    """
    try:
        return [dict(row) for row in bq.query(sql).result()]
    except Exception:
        return []


# ── Static file serving ────────────────────────────────────────────────────────
# Mount AFTER all API routes so the SPA fallback doesn't shadow them.
_FRONTEND_DIST = (
    Path(__file__).parent   # …/api/
    .parent                 # …/orchestrator/
    .parent                 # …/src/
    .parent                 # project root
    / "frontend" / "dist"
)

if _FRONTEND_DIST.exists():
    # html=True enables SPA fallback: unknown paths return index.html
    app.mount(
        "/dashboard",
        StaticFiles(directory=str(_FRONTEND_DIST), html=True),
        name="dashboard",
    )
