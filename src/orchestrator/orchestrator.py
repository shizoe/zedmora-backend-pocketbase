#!/usr/bin/env python3
"""
Video Orchestration Pipeline
--------------------------------------------------------------
Scrapes Dailymotion source channels via yt-dlp, deduplicates
against a Firestore ledger, re-hosts each asset to a target
Dailymotion channel (private), and writes a production catalog
card to Firestore.

Strategy: attempts server-side direct-URL ingestion first
(zero local I/O); falls back to yt-dlp download + multipart
upload when the direct path fails.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
import yt_dlp
import firebase_admin
from firebase_admin import credentials, firestore
import dailymotion as dm_sdk
from requests_toolbelt import MultipartEncoder

from .utils.logger import bind_context, clear_context, get_logger
from .utils.metrics import (
    firestore_latency_seconds,
    upload_duration_seconds,
    videos_blocked_or_failed,
    videos_scraped_per_channel,
    videos_uploaded,
)
from .retry_policy import (
    BlockedVideoError,
    FailedVideoError,
    RateLimitedError,
    send_to_dead_letter,
    video_upload_retry,
)
from .api.health import record_scrape, start_server as _start_health_server
from .utils.events import EventType, configure as _configure_events, emit, emit_event
from .services.alerts import start_scheduler as _start_alert_scheduler
from ..automation.dedup_predictor import get_predictor as _get_dedup_predictor
from ..automation.resource_allocator import get_current_delay as _get_current_delay

log = get_logger(__name__)

# ─── Config (all values sourced from environment variables) ───────────────────

def _require(key: str) -> str:
    value = os.environ.get(key)
    if not value:
        raise EnvironmentError(f"Required environment variable '{key}' is not set.")
    return value


FIREBASE_CREDENTIALS_PATH = _require("FIREBASE_CREDENTIALS_PATH")
DM_API_KEY                = _require("DM_API_KEY")
DM_API_SECRET             = _require("DM_API_SECRET")
DM_USERNAME               = _require("DM_USERNAME")
DM_PASSWORD               = _require("DM_PASSWORD")

# Populate this list with the source Dailymotion channel URLs to scrape.
SOURCE_CHANNELS: list[str] = [
    "https://www.dailymotion.com/user/TheMorningShoot/videos",
    "https://www.dailymotion.com/user/Glacier.Motion/videos",
    "https://www.dailymotion.com/user/Voltage.Cinema/videos",
    "https://www.dailymotion.com/user/Velvet.Memories/videos",
]

# Where the video is staged locally when the direct-URL path fails.
TMP_FILE = Path("/tmp/current_download.mp4")

# Seconds to sleep between successive video operations (rate-limit courtesy).
INTER_VIDEO_DELAY = 30

# Proactive upload cap: stop before hitting the Dailymotion API ceiling.
# Default 96 suits partner-tier accounts (~4 runs/day × 24 uploads/run).
# Set to 15 for standard accounts. Override via env var.
MAX_DAILY_UPLOADS: int = int(os.environ.get("MAX_DAILY_UPLOADS", "96"))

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
        raise  # let run() catch and exit cleanly rather than silently skipping dedup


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


def write_movie_card(
    db: firestore.Client,
    *,
    title: str,
    description: str,
    category_id: str,
    native_dailymotion_id: str,
    private_id: str,
) -> None:
    t0 = time.perf_counter()
    db.collection("movies").add({
        "title": title,
        "description": description,
        "category_id": category_id,
        "native_dailymotion_id": native_dailymotion_id,
        "private_id": private_id,
        "created_at": firestore.SERVER_TIMESTAMP,
    })
    firestore_latency_seconds.labels(operation="write").observe(time.perf_counter() - t0)
    emit_event(db, EventType.CATALOG_CARD_WRITTEN, extra={"dm_id": native_dailymotion_id})
    log.info(
        "catalog_card_written",
        stage="catalog",
        status="COMPLETED",
        dm_id=native_dailymotion_id,
    )

# ─── Dailymotion client ───────────────────────────────────────────────────────

def build_dm_client() -> dm_sdk.Dailymotion:
    client = dm_sdk.Dailymotion()
    client.set_grant_type(
        "password",
        api_key=DM_API_KEY,
        api_secret=DM_API_SECRET,
        scope=["manage_videos"],
        info={"username": DM_USERNAME, "password": DM_PASSWORD},
    )
    log.info("dm_client_ready", stage="scrape", status="IN_PROGRESS")
    return client

# ─── Scraping tier ────────────────────────────────────────────────────────────

def _channel_label(channel_url: str) -> str:
    """Extract the channel handle from a Dailymotion URL for use as a metric label."""
    parts = channel_url.rstrip("/").split("/")
    try:
        idx = parts.index("user")
        return parts[idx + 1] if idx + 1 < len(parts) else "unknown"
    except ValueError:
        return "unknown"


def list_channel_videos(channel_url: str) -> list[dict]:
    """
    Extracts video metadata from a Dailymotion channel URL without loading
    video payloads. Returns entry dicts with at minimum: id, url, title, description.
    """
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

# ─── Download / streaming helpers ─────────────────────────────────────────────

def _yt_dlp_bin() -> str:
    return str(Path(sys.executable).parent / "yt-dlp")


def download_video(video_url: str) -> bool:
    """
    Disk-based fallback: downloads to TMP_FILE when streaming is unavailable.
    Uses 'best' to select the highest-quality pre-muxed stream (no FFmpeg merge).
    """
    TMP_FILE.unlink(missing_ok=True)

    ydl_opts = {
        "format": "best",   # pre-muxed; avoids FFmpeg merge for HLS sources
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


def _stream_to_upload_url(video_url: str, upload_url: str) -> str:
    """
    Zero-disk streaming pipeline:
      yt-dlp (HLS → MPEG-TS via stdout)
        | FFmpeg (remux to fragmented MP4 via stdout)
          | requests-toolbelt MultipartEncoder (streaming multipart POST)

    Fragmented MP4 (-movflags frag_keyframe+empty_moov) allows sequential
    writing without seeking, so it can be streamed through a pipe.
    MultipartEncoder streams the multipart body chunk-by-chunk without
    buffering the entire video in memory.

    Returns the Dailymotion file URL on success.
    Raises RuntimeError if either subprocess exits non-zero.
    """
    yt_dlp_proc = subprocess.Popen(
        [
            _yt_dlp_bin(),
            "--quiet", "--no-warnings",
            "--format", "best",
            "--hls-use-mpegts",   # emit HLS segments sequentially as MPEG-TS
            "--output", "-",       # write to stdout
            video_url,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )

    ffmpeg_proc = subprocess.Popen(
        [
            "ffmpeg",
            "-loglevel", "error",
            "-i", "pipe:0",                        # read MPEG-TS from yt-dlp
            "-c", "copy",                          # no re-encode
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov",  # streamable fragmented MP4
            "pipe:1",                              # write to stdout
        ],
        stdin=yt_dlp_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    # Let yt_dlp receive SIGPIPE if FFmpeg exits early
    yt_dlp_proc.stdout.close()  # type: ignore[union-attr]

    try:
        encoder = MultipartEncoder(
            fields={"file": ("video.mp4", ffmpeg_proc.stdout, "video/mp4")}
        )
        resp = requests.post(
            upload_url,
            data=encoder,
            headers={"Content-Type": encoder.content_type},
            timeout=3600,
        )
    finally:
        # Always drain and wait — avoids zombie processes
        try:
            ffmpeg_proc.stdout.close()  # type: ignore[union-attr]
        except Exception:
            pass
        ffmpeg_rc  = ffmpeg_proc.wait()
        yt_dlp_rc  = yt_dlp_proc.wait()

    if yt_dlp_rc != 0:
        raise RuntimeError(f"yt-dlp stream process exited {yt_dlp_rc}")
    if ffmpeg_rc != 0:
        raise RuntimeError(f"FFmpeg remux process exited {ffmpeg_rc}")

    resp.raise_for_status()
    file_url = resp.json().get("url")
    if not file_url:
        raise RuntimeError(f"Upload endpoint returned no file URL: {resp.text[:300]}")
    return file_url


# ─── Upload tier ──────────────────────────────────────────────────────────────

_VIDEO_FIELDS = "id,private_id,title,status,channel"

_BASE_VIDEO_PARAMS = {
    "channel": "shortfilms",
    "published": "1",
    "private": "1",
    "fields": _VIDEO_FIELDS,
}


def _commit_video(client: dm_sdk.Dailymotion, url: str, title: str) -> dict:
    return client.post("/me/videos", {**_BASE_VIDEO_PARAMS, "url": url, "title": title})


def upload_via_direct_url(
    client: dm_sdk.Dailymotion,
    source_url: str,
    title: str,
) -> dict | None:
    """
    Server-side ingestion: passes the source URL to Dailymotion so their
    infrastructure pulls the file — no local bandwidth or disk consumed.
    Requires partner-tier API access on the destination account.

    Re-raises RateLimitedError immediately so the circuit breaker can fire
    without wasting time on a stream that will also be rejected.
    """
    try:
        resp = _commit_video(client, source_url, title)
        if isinstance(resp, dict) and resp.get("id"):
            videos_uploaded.labels(strategy="direct_url").inc()
            emit(EventType.UPLOAD_VIA_DIRECT_URL)
            log.info("upload_direct_url_ok", stage="upload", status="COMPLETED")
            return resp
    except Exception as exc:
        if _is_rate_limited(exc):
            raise RateLimitedError(str(exc)) from exc
        log.debug("upload_direct_url_rejected", stage="upload", reason=str(exc))
    return None


def upload_via_stream(client: dm_sdk.Dailymotion, source_url: str, title: str) -> dict:
    """
    Zero-disk streaming upload: yt-dlp | FFmpeg | multipart POST, all via pipes.
    Falls through to upload_via_local_file if the stream pipeline fails.
    """
    slot = client.get("/file/upload")
    upload_url = (slot or {}).get("upload_url")
    if not upload_url:
        raise RuntimeError(f"Dailymotion /file/upload returned no upload_url: {slot}")

    log.info("upload_stream_starting", stage="upload", source_url=source_url)
    file_url = _stream_to_upload_url(source_url, upload_url)

    result = _commit_video(client, file_url, title)
    if not isinstance(result, dict) or not result.get("id"):
        raise RuntimeError(f"Video commit returned unexpected response: {result}")

    videos_uploaded.labels(strategy="stream").inc()
    emit(EventType.UPLOAD_VIA_LOCAL)   # reuse LOCAL event — same commit path
    log.info("upload_stream_ok", stage="upload", status="COMPLETED")
    return result


def upload_via_local_file(client: dm_sdk.Dailymotion, title: str) -> dict:
    """
    Disk-based fallback upload used when the streaming pipeline fails.
    Reads TMP_FILE (written by download_video) and posts as multipart.
    """
    slot = client.get("/file/upload")
    upload_url = (slot or {}).get("upload_url")
    if not upload_url:
        raise RuntimeError(f"Dailymotion /file/upload returned no upload_url: {slot}")

    log.info("upload_local_posting", stage="upload", file=TMP_FILE.name)
    with TMP_FILE.open("rb") as fh:
        resp = requests.post(
            upload_url,
            files={"file": (TMP_FILE.name, fh, "video/mp4")},
            timeout=3600,
        )
    resp.raise_for_status()
    file_url = resp.json().get("url")
    if not file_url:
        raise RuntimeError(f"Upload endpoint returned no file URL: {resp.text[:300]}")

    result = _commit_video(client, file_url, title)
    if not isinstance(result, dict) or not result.get("id"):
        raise RuntimeError(f"Video commit returned unexpected response: {result}")

    videos_uploaded.labels(strategy="local").inc()
    emit(EventType.UPLOAD_VIA_LOCAL)
    log.info("upload_local_ok", stage="upload", status="COMPLETED")
    return result


def upload_video(
    client: dm_sdk.Dailymotion,
    source_url: str,
    title: str,
) -> dict:
    """
    Upload strategy (in priority order):
      1. Direct-URL ingestion — Dailymotion pulls from source (zero local I/O).
      2. Streaming pipeline  — yt-dlp | FFmpeg | multipart POST (no temp file).
      3. Disk fallback       — download to TMP_FILE then POST (most compatible).
    """
    result = upload_via_direct_url(client, source_url, title)
    if result:
        return result

    log.info("upload_fallback_to_stream", stage="upload", reason="direct_url_unavailable")
    try:
        return upload_via_stream(client, source_url, title)
    except Exception as exc:
        if _is_rate_limited(exc):
            raise RateLimitedError(str(exc)) from exc
        log.warning(
            "upload_stream_failed_falling_back_to_disk",
            stage="upload",
            reason=str(exc)[:200],
        )

    log.info("upload_fallback_to_disk", stage="upload", reason="stream_pipeline_failed")
    if not download_video(source_url):
        raise RuntimeError("yt-dlp download failed or produced an empty file.")
    return upload_via_local_file(client, title)

# ─── Dynamic upload budget ────────────────────────────────────────────────────

def fetch_dm_account_constraints(client: dm_sdk.Dailymotion) -> dict:
    """
    Query GET /me?fields=limits,partner for the authenticated account.

    The Dailymotion API exposes only per-video media constraints — NOT a daily
    upload count limit.  The `limits` object currently contains:
        video_duration  (int, seconds)  — maximum length per upload
        video_size      (int, bytes)    — maximum file size per upload

    A separate `partner` boolean indicates account tier.

    Daily upload count limits are enforced server-side but are not surfaced
    via this endpoint; MAX_DAILY_UPLOADS (env var) is the authoritative cap.

    Returns a dict with keys: video_duration_secs, video_size_bytes, is_partner.
    """
    defaults = {"video_duration_secs": 7200, "video_size_bytes": 4_294_967_296, "is_partner": False}
    try:
        resp = client.get("/me", {"fields": "limits,partner"})
        limits = (resp or {}).get("limits") or {}
        defaults["video_duration_secs"] = int(limits.get("video_duration", defaults["video_duration_secs"]))
        defaults["video_size_bytes"]    = int(limits.get("video_size",     defaults["video_size_bytes"]))
        defaults["is_partner"]          = bool((resp or {}).get("partner", False))
        log.info(
            "dm_account_constraints_fetched",
            stage="catalog",
            video_duration_limit_secs=defaults["video_duration_secs"],
            video_size_limit_bytes=defaults["video_size_bytes"],
            is_partner=defaults["is_partner"],
            note="Daily upload count limit is NOT exposed by the Dailymotion API; MAX_DAILY_UPLOADS env var is authoritative.",
        )
    except Exception as exc:
        log.warning(
            "dm_account_constraints_fetch_failed",
            stage="catalog",
            reason=str(exc)[:200],
            fallback=defaults,
        )
    return defaults


def count_uploads_last_24h(db: firestore.Client) -> int:
    """
    Count VIDEO_UPLOADED events in activity_log within the past 24 hours.

    Uses server_ts (Firestore native timestamp) for accurate time comparison.
    Falls back to 0 on query failure — the circuit breaker still applies in that case.

    NOTE: Requires a composite Firestore index on activity_log:
      event_type ASC, server_ts ASC
    Firestore will surface a URL to create the index in the error message if absent.
    """
    from google.cloud.firestore_v1.base_query import FieldFilter
    cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=24)
    try:
        docs = (
            db.collection("activity_log")
            .where(filter=FieldFilter("event_type", "==", "VIDEO_UPLOADED"))
            .where(filter=FieldFilter("server_ts", ">=", cutoff))
            .stream()
        )
        count = sum(1 for _ in docs)
        log.info(
            "uploads_last_24h_counted",
            stage="catalog",
            uploads_last_24h=count,
            since=cutoff.isoformat(),
        )
        return count
    except Exception as exc:
        log.warning(
            "uploads_last_24h_count_failed",
            stage="catalog",
            reason=str(exc)[:300],
            fallback=0,
        )
        return 0


def calculate_upload_budget(
    client: dm_sdk.Dailymotion,
    db: firestore.Client,
) -> tuple[int, int, int]:
    """
    Compute safe upload capacity for this run.

    The Dailymotion API does not expose a daily upload count limit, so
    MAX_DAILY_UPLOADS (env var, default 15) is the authoritative ceiling.
    The 24-hour Firestore lookback provides consumption across all prior runs
    in the same rolling window, so each of the four daily timer ticks receives
    only its fair share of the budget.

    Returns (budget, effective_limit, uploads_done):
      budget         = max(0, effective_limit - uploads_done)
      effective_limit = MAX_DAILY_UPLOADS (the daily cap set in app-pipeline.env)
      uploads_done   = VIDEO_UPLOADED events in activity_log over the last 24 hours
    """
    fetch_dm_account_constraints(client)   # log per-video limits and partner tier
    effective_limit = MAX_DAILY_UPLOADS
    uploads_done    = count_uploads_last_24h(db)
    budget          = max(0, effective_limit - uploads_done)

    log.info(
        "upload_budget_calculated",
        stage="catalog",
        effective_limit=effective_limit,
        uploads_last_24h=uploads_done,
        remaining_budget=budget,
    )
    return budget, effective_limit, uploads_done


# ─── Per-video pipeline orchestration ────────────────────────────────────────

_COPYRIGHT_KEYWORDS  = frozenset({"copyright", "content_owner", "blocked", "dmca", "takedown"})
_RATE_LIMIT_KEYWORDS = frozenset({"rate limit", "rate_limit", "slow down", "upload rate"})


def _is_blocked(exc: BaseException) -> bool:
    return any(kw in str(exc).lower() for kw in _COPYRIGHT_KEYWORDS)


def _is_rate_limited(exc: BaseException) -> bool:
    return any(kw in str(exc).lower() for kw in _RATE_LIMIT_KEYWORDS)


@video_upload_retry
def _attempt_upload(
    client: dm_sdk.Dailymotion,
    source_url: str,
    title: str,
) -> dict:
    """
    Single upload attempt decorated with the tenacity retry policy.

    Exception routing:
      BlockedVideoError  — permanent rights block; no retry, no dead-letter.
      RateLimitedError   — API quota exceeded; propagates immediately to trigger
                           the circuit breaker in process_video / run().
      FailedVideoError   — transient error; retried up to MAX_ATTEMPTS times.
    """
    try:
        return upload_video(client, source_url, title)
    except RateLimitedError:
        raise  # pass through; not subject to retry
    except Exception as exc:
        if _is_blocked(exc):
            raise BlockedVideoError(str(exc)) from exc
        if _is_rate_limited(exc):
            raise RateLimitedError(str(exc)) from exc
        raise FailedVideoError(str(exc)) from exc


def process_video(
    db: firestore.Client,
    client: dm_sdk.Dailymotion,
    entry: dict,
    _predictor: Any | None = None,
) -> bool:
    """
    Validate, deduplicate, upload, and catalog a single video entry.

    Returns True if the video was successfully uploaded, False for all other
    outcomes (skip, block, failure). Raises RateLimitedError to the caller
    when the Dailymotion upload quota is exceeded — the caller is responsible
    for breaking the processing loop and exiting cleanly.
    """
    video_id    = entry.get("id") or ""
    video_url   = entry.get("url") or entry.get("webpage_url") or ""
    title       = (entry.get("title") or "Untitled").strip()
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

    emit_event(db, EventType.VIDEO_PROCESSING, video_id=video_id)
    log.info("video_start", video_id=video_id, stage="upload", status="IN_PROGRESS")
    set_ledger_status(db, video_id, "IN_PROGRESS")

    try:
        t_upload = time.perf_counter()
        resp = _attempt_upload(client, video_url, title)
        duration = time.perf_counter() - t_upload
        upload_duration_seconds.observe(duration)

        dm_id      = resp["id"]
        private_id = resp.get("private_id") or ""

        emit_event(db, EventType.VIDEO_UPLOADED, video_id=video_id, extra={"dm_id": dm_id})
        write_movie_card(
            db,
            title=title,
            description=description,
            category_id="shortfilms",
            native_dailymotion_id=dm_id,
            private_id=private_id,
        )

        set_ledger_status(db, video_id, "COMPLETED")
        log.info(
            "video_done",
            video_id=video_id,
            stage="catalog",
            status="COMPLETED",
            duration=round(duration, 3),
            dm_id=dm_id,
        )
        return True

    except RateLimitedError as exc:
        # ── Circuit breaker ───────────────────────────────────────────────────
        # Mark this video as RATE_LIMITED (not FAILED — it was not a code error).
        # Do NOT dead-letter it; the next scheduled run will retry it normally.
        # Re-raise so run() can break the loop and exit with code 0.
        set_ledger_status(db, video_id, "RATE_LIMITED", error=str(exc))
        emit_event(db, EventType.VIDEO_SKIPPED, video_id=video_id, extra={"reason": "rate_limited"})
        log.warning(
            "video_rate_limited_circuit_open",
            video_id=video_id,
            stage="upload",
            status="RATE_LIMITED",
            error=str(exc),
            remediation_hint=(
                "Dailymotion upload quota reached. Pipeline halting cleanly. "
                "Remaining videos will be processed in the next scheduled run. "
                "Check MAX_DAILY_UPLOADS env var or contact Dailymotion support "
                "to raise account limits."
            ),
        )
        raise  # propagate to run() — do NOT dead-letter

    except BlockedVideoError as exc:
        err_text = str(exc)
        set_ledger_status(db, video_id, "BLOCKED", error=err_text)
        videos_blocked_or_failed.labels(error_type="BLOCKED").inc()
        emit_event(db, EventType.VIDEO_BLOCKED, video_id=video_id)
        log.error(
            "video_blocked_no_retry",
            video_id=video_id,
            stage="upload",
            status="BLOCKED",
            error_type="BLOCKED",
            stack_trace=traceback.format_exc(),
            remediation_hint="Manual rights review required before this video can be uploaded.",
        )
        return False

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
                "Check Dailymotion API connectivity and source video availability."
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
        _start_health_server()  # non-blocking daemon thread on port 8888
    bind_context(operation_id=str(uuid.uuid4()))

    db     = get_firestore_client()
    client = build_dm_client()
    _configure_events(db)
    _start_alert_scheduler(db)

    # ── Dynamic upload budget (queried once before any scraping begins) ───────
    upload_budget, account_limit, uploads_done = calculate_upload_budget(client, db)
    emit_event(db, EventType.SCRAPE_STARTED, extra={
        "phase": "quota_check",
        "calculated_safe_slots": str(upload_budget),
        "account_limit": str(account_limit),
        "uploads_last_24h": str(uploads_done),
    })
    if upload_budget <= 0:
        log.warning(
            "pipeline_quota_exhausted",
            stage="catalog",
            status="QUOTA_EXHAUSTED",
            account_limit=account_limit,
            uploads_last_24h=uploads_done,
            remaining_budget=0,
            remediation_hint=(
                "Daily upload quota already consumed in the last 24 hours. "
                "Pipeline exiting cleanly — systemd will not report a crash. "
                "Processing will resume automatically in the next scheduled run."
            ),
        )
        TMP_FILE.unlink(missing_ok=True)
        clear_context()
        return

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

        # ML predictor disabled: extract_flat yt-dlp entries have duration=0 and
        # filesize=0, which land inside the synthetic duplicate archetype range and
        # produce 100% false-positives. Firestore ingestion_ledger is authoritative.
        _predictor = None
        rate_limited = False

        for i, entry in enumerate(entries, start=1):
            # ── Proactive upload cap (uses dynamic budget, not static constant) ─
            if successful_uploads >= upload_budget:
                log.warning(
                    "pipeline_upload_cap_reached",
                    stage="upload",
                    successful_uploads=successful_uploads,
                    upload_budget=upload_budget,
                    account_limit=account_limit,
                    uploads_last_24h=uploads_done,
                    remediation_hint=(
                        f"Reached dynamic upload budget ({upload_budget} slots). "
                        "Stopping proactively to stay within Dailymotion quota. "
                        "Adjust MAX_DAILY_UPLOADS in app-pipeline.env if needed."
                    ),
                )
                rate_limited = True
                break

            log.info("video_queue", stage="scrape", index=i, total=len(entries))
            try:
                uploaded = process_video(db, client, entry, _predictor=_predictor)
                if uploaded:
                    successful_uploads += 1
            except RateLimitedError:
                # ── Circuit breaker triggered ─────────────────────────────────
                # process_video already updated the ledger and emitted an event.
                # Break both loops and exit cleanly — systemd must not see a crash.
                log.warning(
                    "pipeline_rate_limit_circuit_open",
                    stage="upload",
                    successful_uploads=successful_uploads,
                    remediation_hint=(
                        "Dailymotion upload rate limit hit. Pipeline halting after "
                        f"{successful_uploads} upload(s) this pass. "
                        "Remaining videos will be retried in the next scheduled run."
                    ),
                )
                rate_limited = True
                break
            except Exception as exc:
                from google.api_core.exceptions import ResourceExhausted
                if isinstance(exc, ResourceExhausted):
                    # Firestore daily read quota exhausted — exit cleanly so
                    # systemd does not record a crash. Quota resets at midnight
                    # Pacific; the next scheduled run will proceed normally.
                    log.warning(
                        "pipeline_firestore_quota_exhausted",
                        stage="upload",
                        successful_uploads=successful_uploads,
                        remediation_hint=(
                            "Firestore daily read quota exceeded. Pipeline exiting cleanly. "
                            "Quota resets at midnight Pacific time. Consider upgrading to "
                            "the Blaze plan to remove the 50K reads/day limit."
                        ),
                    )
                    rate_limited = True
                    break
                raise  # any other unexpected exception still surfaces

            time.sleep(_get_current_delay(db))

        if rate_limited:
            break  # exit channel loop; no point scraping further channels

    log.info(
        "pipeline_complete",
        stage="catalog",
        status="COMPLETED",
        successful_uploads=successful_uploads,
    )
    clear_context()


if __name__ == "__main__":
    run()
