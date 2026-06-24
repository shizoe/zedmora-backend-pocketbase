#!/usr/bin/env python3
"""
Video Orchestration Pipeline
--------------------------------------------------------------
Scrapes Dailymotion source channels via yt-dlp, deduplicates
against a Firestore ledger, re-hosts each asset to the Internet
Archive (archive.org), and writes a production catalog card to
Firestore with a direct HLS/MP4 stream URL for ExoPlayer.

Upload strategy:
  1. Download via yt-dlp to a local temp file (handles HLS, DASH, MP4).
  2. PUT the file to Archive.org via the S3-compatible API.
  3. Write a catalog card to Firestore `movies` collection with
     the direct stream URL and Archive.org item identifier.

Archive.org enforces per-account rate limits via HTTP 503 SlowDown responses.
The MAX_DAILY_UPLOADS env var caps uploads per run; INTER_VIDEO_DELAY adds a
courtesy pause between successive uploads to stay within Archive.org limits.
"""
from __future__ import annotations

import os
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yt_dlp
import firebase_admin
from firebase_admin import credentials, firestore

from .utils.logger import bind_context, clear_context, get_logger
from .utils.metrics import (
    firestore_latency_seconds,
    upload_duration_seconds,
    videos_blocked_or_failed,
    videos_scraped_per_channel,
    videos_uploaded,
)
from .retry_policy import (
    ArchiveRateLimitError,
    FailedVideoError,
    send_to_dead_letter,
    video_upload_retry,
)
from .api.health import record_scrape, start_server as _start_health_server
from .utils.events import EventType, configure as _configure_events, emit, emit_event
from .services.alerts import start_scheduler as _start_alert_scheduler
from ..automation.dedup_predictor import get_predictor as _get_dedup_predictor
from ..automation.resource_allocator import get_current_delay as _get_current_delay

log = get_logger(__name__)

# ─── Config ───────────────────────────────────────────────────────────────────

def _require(key: str) -> str:
    value = os.environ.get(key)
    if not value:
        raise EnvironmentError(f"Required environment variable '{key}' is not set.")
    return value


FIREBASE_CREDENTIALS_PATH = _require("FIREBASE_CREDENTIALS_PATH")

# Archive.org S3-like API credentials.
# Obtain for free at: https://archive.org/account/s3.php
# Anonymous uploads (no key) land in the test_collection and may be rate-limited.
IA_ACCESS_KEY: str = os.environ.get("IA_ACCESS_KEY", "")
IA_SECRET_KEY: str = os.environ.get("IA_SECRET_KEY", "")

# Archive.org collection the uploaded items belong to.
# "opensource_movies" is the standard public collection for freely redistributable video.
IA_COLLECTION: str = os.environ.get("IA_COLLECTION", "opensource_movies")

# Source channels to scrape.
SOURCE_CHANNELS: list[str] = [
    "https://www.dailymotion.com/user/TheMorningShoot/videos",
    "https://www.dailymotion.com/user/Glacier.Motion/videos",
    "https://www.dailymotion.com/user/Voltage.Cinema/videos",
    "https://www.dailymotion.com/user/Velvet.Memories/videos",
]

# Local staging path for yt-dlp downloads before Archive.org upload.
TMP_FILE = Path("/tmp/current_download.mp4")

# Courtesy inter-video delay (seconds). Archive.org has no hard rate limit,
# but this prevents hammering their ingest queue.
INTER_VIDEO_DELAY: int = int(os.environ.get("INTER_VIDEO_DELAY", "10"))

# Maximum uploads per pipeline run. Not an API-enforced limit — acts as a
# per-run cap to avoid flooding Archive.org's ingest queue on first run.
MAX_DAILY_UPLOADS: int = int(os.environ.get("MAX_DAILY_UPLOADS", "50"))

# ─── Firebase ─────────────────────────────────────────────────────────────────

_firebase_app = None


def get_firestore_client() -> firestore.Client:
    global _firebase_app
    if _firebase_app is None:
        cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
        _firebase_app = firebase_admin.initialize_app(cred)
    return firestore.client()


def is_completed(db: firestore.Client, video_id: str) -> bool:
    from google.api_core.exceptions import ResourceExhausted
    t0 = time.perf_counter()
    try:
        doc = db.collection("ingestion_ledger").document(video_id).get()
        firestore_latency_seconds.labels(operation="read").observe(time.perf_counter() - t0)
        return doc.exists and doc.to_dict().get("status") == "COMPLETED"
    except ResourceExhausted:
        raise  # let run() catch and exit cleanly


def set_ledger_status(
    db: firestore.Client,
    video_id: str,
    status: str,
    error: str | None = None,
) -> None:
    payload: dict = {
        "status": status,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }
    if error:
        payload["error"] = error[:2000]
    t0 = time.perf_counter()
    db.collection("ingestion_ledger").document(video_id).set(payload, merge=True)
    firestore_latency_seconds.labels(operation="write").observe(time.perf_counter() - t0)


def _best_thumbnail(thumbnails: list[dict], preferred_height: int) -> str:
    """
    Pick the thumbnail URL closest to preferred_height from a yt-dlp thumbnails list.
    Falls back to the last entry (typically highest quality) if no match.
    """
    if not thumbnails:
        return ""
    by_height = sorted(
        (t for t in thumbnails if t.get("url")),
        key=lambda t: abs((t.get("height") or int(t.get("id", 0))) - preferred_height),
    )
    return by_height[0].get("url", "") if by_height else ""


def write_movie_card(
    db: firestore.Client,
    *,
    title: str,
    description: str,
    category_id: str,
    source_video_id: str,
    archive_identifier: str,
    stream_url: str,
    embed_url: str,
    thumbnail_url: str = "",
    thumbnail_small_url: str = "",
    duration_seconds: int = 0,
    view_count: int = 0,
    tags: list[str] | None = None,
    upload_date: str = "",
) -> None:
    """
    Write a catalog card to the Firestore `movies` collection.

    Playback fields:
      stream_url          — direct MP4 URL, playable immediately in ExoPlayer
      archive_identifier  — Archive.org item ID; HLS URL once derived:
                            https://archive.org/download/{id}/{id}.mp4.m3u8
      embed_url           — iframe embed for web players

    Display fields (for Netflix-style UI):
      thumbnail_url       — highest quality thumbnail (~1080p), use as hero/backdrop
      thumbnail_small_url — medium thumbnail (~480p), use for card grid images
      duration_seconds    — video length in seconds (format as "44 min" in the app)
      view_count          — Dailymotion view count at time of ingestion
      tags                — list of tags from the source video
      upload_date         — original upload date as YYYYMMDD string
    """
    t0 = time.perf_counter()
    db.collection("movies").add({
        "title":               title,
        "description":         description,
        "category_id":         category_id,
        "source_video_id":     source_video_id,
        "archive_identifier":  archive_identifier,
        "stream_url":          stream_url,
        "embed_url":           embed_url,
        "thumbnail_url":       thumbnail_url,
        "thumbnail_small_url": thumbnail_small_url,
        "duration_seconds":    duration_seconds,
        "view_count":          view_count,
        "tags":                tags or [],
        "upload_date":         upload_date,
        "created_at":          firestore.SERVER_TIMESTAMP,
    })
    firestore_latency_seconds.labels(operation="write").observe(time.perf_counter() - t0)
    emit_event(db, EventType.CATALOG_CARD_WRITTEN, extra={"identifier": archive_identifier})
    log.info(
        "catalog_card_written",
        stage="catalog",
        status="COMPLETED",
        archive_identifier=archive_identifier,
        stream_url=stream_url,
        thumbnail_url=thumbnail_url[:80] if thumbnail_url else "",
    )

# ─── Scraping tier ────────────────────────────────────────────────────────────

def _channel_label(channel_url: str) -> str:
    parts = channel_url.rstrip("/").split("/")
    try:
        idx = parts.index("user")
        return parts[idx + 1] if idx + 1 < len(parts) else "unknown"
    except ValueError:
        return "unknown"


def list_channel_videos(channel_url: str) -> list[dict]:
    ydl_opts = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(channel_url, download=False)

    entries = (info or {}).get("entries") or []
    channel = _channel_label(channel_url)
    videos_scraped_per_channel.labels(channel=channel).set(len(entries))
    record_scrape(channel)
    log.info(
        "channel_scraped",
        stage="scrape",
        status="COMPLETED",
        channel=channel,
        count=len(entries),
    )
    return entries

# ─── Metadata / download tier ─────────────────────────────────────────────────

def _yt_dlp_bin() -> str:
    import sys
    return str(Path(sys.executable).parent / "yt-dlp")


def fetch_video_metadata(video_url: str) -> dict:
    """
    Fetch full video metadata (title, description, duration, …) via yt-dlp
    without downloading any media.

    Called when the flat channel listing returns an entry with a missing or
    empty title — which is common for Dailymotion because extract_flat=True
    only fetches the playlist index page, not each video's detail page.
    """
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(video_url, download=False)
    return info or {}


def download_video(video_url: str) -> bool:
    """
    Download a video to TMP_FILE via yt-dlp.
    Handles HLS, DASH, and direct MP4 sources transparently.
    """
    TMP_FILE.unlink(missing_ok=True)
    ydl_opts = {
        "format": "best",
        "outtmpl": str(TMP_FILE),
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        exit_code = ydl.download([video_url])

    success = (exit_code == 0) and TMP_FILE.exists() and TMP_FILE.stat().st_size > 0
    if success:
        log.info(
            "download_complete",
            stage="upload",
            size_mb=round(TMP_FILE.stat().st_size / 1e6, 1),
        )
    else:
        log.error(
            "download_failed",
            stage="upload",
            status="FAILED",
            exit_code=exit_code,
            error_type="DOWNLOAD_ERROR",
            remediation_hint="Check yt-dlp version and source video availability.",
        )
    return success

# ─── Archive.org upload tier ──────────────────────────────────────────────────

def _ia_identifier(video_id: str) -> str:
    """
    Build a globally unique Archive.org item identifier.
    IA identifiers: 1–100 chars, alphanumeric plus hyphens/underscores, must start
    with a letter or digit, no spaces.
    """
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in video_id.lower())
    return f"zedmora-{safe}"


def upload_to_archive_org(video_id: str, title: str, description: str) -> dict:
    """
    Upload TMP_FILE to Archive.org using the S3-compatible PUT API.

    The item identifier is deterministic: zedmora-{video_id}.
    x-archive-auto-make-bucket=1 creates the item if it doesn't already exist.
    x-archive-queue-derive=1 queues the HLS/thumbnail derivative jobs after ingest.

    Returns a dict with:
      identifier  — Archive.org item ID
      stream_url  — direct MP4 download URL (available immediately)
      embed_url   — iframe embed URL for web players
      filename    — uploaded filename

    HLS is generated asynchronously by Archive.org (usually 1–12 hours post-upload).
    HLS URL once available: https://archive.org/download/{identifier}/{identifier}.mp4.m3u8
    """
    identifier = _ia_identifier(video_id)
    filename   = f"{video_id}.mp4"
    size       = TMP_FILE.stat().st_size

    headers: dict[str, str] = {
        "Content-Type":               "video/mp4",
        "Content-Length":             str(size),
        "x-archive-auto-make-bucket": "1",
        "x-archive-queue-derive":     "1",
        "x-archive-meta-title":       title[:500],
        "x-archive-meta-description": (description or title)[:1000],
        "x-archive-meta-mediatype":   "movies",
        "x-archive-meta-collection":  IA_COLLECTION,
        "x-archive-meta-subject":     "zedmora;streaming;shortfilm",
        "x-archive-meta-licenseurl":  "https://creativecommons.org/licenses/by/4.0/",
    }
    if IA_ACCESS_KEY and IA_SECRET_KEY:
        headers["Authorization"] = f"LOW {IA_ACCESS_KEY}:{IA_SECRET_KEY}"

    upload_url = f"https://s3.us.archive.org/{identifier}/{filename}"
    log.info(
        "archive_upload_starting",
        stage="upload",
        identifier=identifier,
        size_mb=round(size / 1e6, 1),
        url=upload_url,
    )

    with TMP_FILE.open("rb") as fh:
        resp = requests.put(upload_url, data=fh, headers=headers, timeout=3600)

    if resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Archive.org upload failed: HTTP {resp.status_code} — {resp.text[:400]}"
        )

    stream_url = f"https://archive.org/download/{identifier}/{filename}"
    embed_url  = f"https://archive.org/embed/{identifier}"

    log.info(
        "archive_upload_ok",
        stage="upload",
        status="COMPLETED",
        identifier=identifier,
        stream_url=stream_url,
    )
    return {
        "identifier": identifier,
        "stream_url": stream_url,
        "embed_url":  embed_url,
        "filename":   filename,
    }


@video_upload_retry
def _attempt_archive_upload(video_id: str, title: str, description: str) -> dict:
    """
    Upload attempt decorated with the tenacity retry policy.

    SlowDown (HTTP 503) → ArchiveRateLimitError → 5-minute cooldown before retry.
    All other failures  → FailedVideoError      → short exponential backoff.
    """
    try:
        return upload_to_archive_org(video_id, title, description)
    except Exception as exc:
        msg = str(exc)
        if "SlowDown" in msg or ("503" in msg and "reduce your request rate" in msg.lower()):
            raise ArchiveRateLimitError(msg) from exc
        raise FailedVideoError(msg) from exc

# ─── Per-video pipeline orchestration ─────────────────────────────────────────

def process_video(
    db: firestore.Client,
    entry: dict,
    _predictor: Any | None = None,
) -> bool:
    """
    Validate, deduplicate, download, upload, and catalog a single video entry.

    Returns True if the video was successfully uploaded, False for all other
    outcomes (skip, block, failure).
    """
    video_id    = entry.get("id") or ""
    video_url   = entry.get("url") or entry.get("webpage_url") or ""
    title       = (entry.get("title") or "").strip()
    description = (entry.get("description") or "").strip()

    if not video_id or not video_url:
        log.warning("video_skip_bad_entry", stage="scrape", reason="missing id or url")
        emit_event(db, EventType.VIDEO_SKIPPED, extra={"reason": "missing_id_or_url"})
        return False

    if _predictor is not None and _predictor.is_duplicate(entry):
        log.info(
            "video_skip_ml_duplicate",
            video_id=video_id,
            stage="scrape",
            status="SKIP",
            reason="ml_duplicate_prediction",
        )
        emit_event(db, EventType.VIDEO_SKIPPED, video_id=video_id, extra={"reason": "ml_duplicate"})
        return False

    if is_completed(db, video_id):
        log.info(
            "video_skip_duplicate",
            video_id=video_id,
            stage="scrape",
            status="SKIP",
            reason="already_completed",
        )
        emit_event(db, EventType.VIDEO_SKIPPED, video_id=video_id, extra={"reason": "already_completed"})
        return False

    # ── Enrich metadata via individual video page ─────────────────────────────
    # extract_flat=True only fetches the channel index — no title, description,
    # thumbnails, or view counts. We fetch each video's page for every video we
    # actually process (already past the dedup check, so this is a bounded set).
    log.info("video_metadata_fetch", video_id=video_id, stage="scrape")
    meta = fetch_video_metadata(video_url)

    if not title:
        title = (meta.get("title") or "Untitled").strip()
    if not description:
        description = (meta.get("description") or "").strip()

    thumbnails          = meta.get("thumbnails") or []
    thumbnail_url       = _best_thumbnail(thumbnails, preferred_height=1080)
    thumbnail_small_url = _best_thumbnail(thumbnails, preferred_height=480)
    duration_seconds    = int(meta.get("duration") or 0)
    view_count          = int(meta.get("view_count") or 0)
    tags                = [str(t) for t in (meta.get("tags") or [])][:20]
    upload_date         = str(meta.get("upload_date") or "")

    log.info(
        "video_metadata_fetched",
        video_id=video_id,
        stage="scrape",
        title=title[:80],
        duration_seconds=duration_seconds,
        thumbnail_ok=bool(thumbnail_url),
    )

    emit_event(db, EventType.VIDEO_PROCESSING, video_id=video_id)
    log.info("video_start", video_id=video_id, stage="upload", status="IN_PROGRESS")
    set_ledger_status(db, video_id, "IN_PROGRESS")

    try:
        # ── Step 1: download ─────────────────────────────────────────────────
        if not download_video(video_url):
            raise FailedVideoError("yt-dlp download failed or produced an empty file.")

        # ── Step 2: upload to Archive.org ────────────────────────────────────
        t_upload = time.perf_counter()
        archive_result = _attempt_archive_upload(video_id, title, description)
        duration = time.perf_counter() - t_upload
        upload_duration_seconds.observe(duration)

        # ── Step 3: write Firestore catalog card ─────────────────────────────
        emit_event(
            db, EventType.VIDEO_UPLOADED,
            video_id=video_id,
            extra={"identifier": archive_result["identifier"]},
        )
        write_movie_card(
            db,
            title=title,
            description=description,
            category_id="shortfilms",
            source_video_id=video_id,
            archive_identifier=archive_result["identifier"],
            stream_url=archive_result["stream_url"],
            embed_url=archive_result["embed_url"],
            thumbnail_url=thumbnail_url,
            thumbnail_small_url=thumbnail_small_url,
            duration_seconds=duration_seconds,
            view_count=view_count,
            tags=tags,
            upload_date=upload_date,
        )

        videos_uploaded.labels(strategy="archive_org").inc()
        emit(EventType.UPLOAD_VIA_ARCHIVE_ORG)
        set_ledger_status(db, video_id, "COMPLETED")
        log.info(
            "video_done",
            video_id=video_id,
            stage="catalog",
            status="COMPLETED",
            duration=round(duration, 3),
            archive_identifier=archive_result["identifier"],
            stream_url=archive_result["stream_url"],
        )
        return True

    except FailedVideoError as exc:
        err_text = traceback.format_exc()
        set_ledger_status(db, video_id, "FAILED", error=err_text)
        videos_blocked_or_failed.labels(error_type="FAILED").inc()
        send_to_dead_letter(db, video_id, entry, err_text)
        log.error(
            "video_failed_dead_lettered",
            video_id=video_id,
            stage="upload",
            status="FAILED",
            error_type="FAILED",
            stack_trace=err_text,
            remediation_hint=(
                "All retry attempts exhausted. Entry written to `failed_videos`. "
                "Check Archive.org API connectivity and source video availability."
            ),
        )
        return False

    finally:
        TMP_FILE.unlink(missing_ok=True)

# ─── Main pipeline loop ───────────────────────────────────────────────────────

def run() -> None:
    if not SOURCE_CHANNELS:
        log.warning("pipeline_no_channels", stage="scrape", reason="SOURCE_CHANNELS is empty")
        return

    if os.environ.get("SKIP_HEALTH_SERVER", "").lower() not in {"1", "true", "yes"}:
        _start_health_server()
    bind_context(operation_id=str(uuid.uuid4()))

    db = get_firestore_client()
    _configure_events(db)
    _start_alert_scheduler(db)

    log.info(
        "pipeline_starting",
        stage="catalog",
        upload_destination="archive.org",
        collection=IA_COLLECTION,
        max_uploads_this_run=MAX_DAILY_UPLOADS,
        authenticated=bool(IA_ACCESS_KEY and IA_SECRET_KEY),
    )

    emit_event(db, EventType.SCRAPE_STARTED, extra={
        "destination": "archive.org",
        "max_uploads": str(MAX_DAILY_UPLOADS),
    })

    successful_uploads = 0

    for channel_url in SOURCE_CHANNELS:
        channel = _channel_label(channel_url)
        log.info("channel_start", stage="scrape", status="IN_PROGRESS", channel_url=channel_url)
        emit_event(db, EventType.SCRAPE_STARTED, channel=channel)

        try:
            entries = list_channel_videos(channel_url)
            emit_event(db, EventType.SCRAPE_COMPLETED, channel=channel, extra={"count": str(len(entries))})
            for entry in entries:
                emit_event(db, EventType.VIDEO_DISCOVERED, video_id=entry.get("id"), channel=channel)
        except Exception as exc:
            emit_event(db, EventType.SCRAPE_FAILED, channel=channel, extra={"error": str(exc)[:100]})
            log.error(
                "channel_scrape_failed",
                stage="scrape",
                status="FAILED",
                error_type="SCRAPE_ERROR",
                stack_trace=traceback.format_exc(),
                remediation_hint="Verify channel URL and yt-dlp version.",
            )
            continue

        # ML predictor disabled: extract_flat gives duration=0/filesize=0 which
        # land inside the synthetic duplicate archetype range → 100% false positives.
        _predictor = None

        for i, entry in enumerate(entries, start=1):
            if successful_uploads >= MAX_DAILY_UPLOADS:
                log.warning(
                    "pipeline_run_cap_reached",
                    stage="upload",
                    successful_uploads=successful_uploads,
                    max_uploads=MAX_DAILY_UPLOADS,
                    remediation_hint=(
                        f"Reached per-run cap of {MAX_DAILY_UPLOADS} uploads. "
                        "Increase MAX_DAILY_UPLOADS in app-pipeline.env if needed."
                    ),
                )
                break

            log.info("video_queue", stage="scrape", index=i, total=len(entries))
            try:
                uploaded = process_video(db, entry, _predictor=_predictor)
                if uploaded:
                    successful_uploads += 1
            except Exception as exc:
                from google.api_core.exceptions import ResourceExhausted
                if isinstance(exc, ResourceExhausted):
                    log.warning(
                        "pipeline_firestore_quota_exhausted",
                        stage="upload",
                        successful_uploads=successful_uploads,
                        remediation_hint=(
                            "Firestore daily read quota exceeded. Pipeline exiting cleanly. "
                            "Quota resets at midnight Pacific. Consider upgrading to Blaze plan."
                        ),
                    )
                    break
                raise

            time.sleep(_get_current_delay(db))

    log.info(
        "pipeline_complete",
        stage="catalog",
        status="COMPLETED",
        successful_uploads=successful_uploads,
        destination="archive.org",
    )
    clear_context()


if __name__ == "__main__":
    run()
