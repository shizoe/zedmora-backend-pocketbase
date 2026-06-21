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
import time
import traceback
import uuid
from pathlib import Path
from typing import Any

import requests
import yt_dlp
import firebase_admin
from firebase_admin import credentials, firestore
import dailymotion as dm_sdk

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
    # "https://www.dailymotion.com/user/CHANNEL_HANDLE_1/videos",
    # "https://www.dailymotion.com/user/CHANNEL_HANDLE_2/videos",
]

# Where the video is staged locally when the direct-URL path fails.
TMP_FILE = Path("/tmp/current_download.mp4")

# Seconds to sleep between successive video operations (rate-limit courtesy).
INTER_VIDEO_DELAY = 3

# ─── Firebase ─────────────────────────────────────────────────────────────────

_firebase_app = None


def get_firestore_client() -> firestore.Client:
    global _firebase_app
    if _firebase_app is None:
        cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
        _firebase_app = firebase_admin.initialize_app(cred)
    return firestore.client()


def is_completed(db: firestore.Client, video_id: str) -> bool:
    t0 = time.perf_counter()
    doc = db.collection("ingestion_ledger").document(video_id).get()
    firestore_latency_seconds.labels(operation="read").observe(time.perf_counter() - t0)
    return doc.exists and doc.to_dict().get("status") == "COMPLETED"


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

# ─── Download tier ────────────────────────────────────────────────────────────

def download_video(video_url: str) -> bool:
    """Downloads the video stream at max 1080p into TMP_FILE."""
    TMP_FILE.unlink(missing_ok=True)

    ydl_opts = {
        "format": (
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]"
            "/bestvideo[height<=1080]+bestaudio"
            "/best[height<=1080]"
        ),
        "merge_output_format": "mp4",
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
    """
    try:
        resp = _commit_video(client, source_url, title)
        if isinstance(resp, dict) and resp.get("id"):
            videos_uploaded.labels(strategy="direct_url").inc()
            emit(EventType.UPLOAD_VIA_DIRECT_URL)
            log.info("upload_direct_url_ok", stage="upload", status="COMPLETED")
            return resp
    except Exception as exc:
        log.debug("upload_direct_url_rejected", stage="upload", reason=str(exc))
    return None


def upload_via_local_file(client: dm_sdk.Dailymotion, title: str) -> dict:
    """
    Local-file upload:
      1. Obtain a single-use upload URL from /file/upload.
      2. POST the mp4 payload as multipart to that URL.
      3. Pass the returned file URL to /me/videos to commit the asset.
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
            timeout=600,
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
    """Tries zero-bandwidth direct-URL ingestion; falls back to local download."""
    result = upload_via_direct_url(client, source_url, title)
    if result:
        return result

    log.info("upload_fallback_to_local", stage="upload", reason="direct_url_unavailable")
    if not download_video(source_url):
        raise RuntimeError("yt-dlp download failed or produced an empty file.")

    return upload_via_local_file(client, title)

# ─── Per-video pipeline orchestration ────────────────────────────────────────

_COPYRIGHT_KEYWORDS = frozenset({"copyright", "content_owner", "blocked", "dmca", "takedown"})


def _is_blocked(exc: BaseException) -> bool:
    return any(kw in str(exc).lower() for kw in _COPYRIGHT_KEYWORDS)


@video_upload_retry
def _attempt_upload(
    client: dm_sdk.Dailymotion,
    source_url: str,
    title: str,
) -> dict:
    """
    Single upload attempt decorated with the tenacity retry policy.
    Raises BlockedVideoError (no retry) or FailedVideoError (up to 3 retries).
    """
    try:
        return upload_video(client, source_url, title)
    except Exception as exc:
        if _is_blocked(exc):
            raise BlockedVideoError(str(exc)) from exc
        raise FailedVideoError(str(exc)) from exc


def process_video(
    db: firestore.Client,
    client: dm_sdk.Dailymotion,
    entry: dict,
    _predictor: Any | None = None,
) -> None:
    video_id    = entry.get("id") or ""
    video_url   = entry.get("url") or entry.get("webpage_url") or ""
    title       = (entry.get("title") or "Untitled").strip()
    description = (entry.get("description") or "").strip()

    if not video_id or not video_url:
        log.warning("video_skip_bad_entry", stage="scrape", reason="missing id or url")
        emit_event(db, EventType.VIDEO_SKIPPED, extra={"reason": "missing_id_or_url"})
        return

    if _predictor is not None and _predictor.is_duplicate(entry):
        log.info(
            "video_skip_ml_duplicate",
            video_id=video_id,
            stage="scrape",
            status="SKIP",
            reason="ml_duplicate_prediction",
        )
        emit_event(db, EventType.VIDEO_SKIPPED, video_id=video_id, extra={"reason": "ml_duplicate"})
        return

    if is_completed(db, video_id):
        log.info(
            "video_skip_duplicate",
            video_id=video_id,
            stage="scrape",
            status="SKIP",
            reason="already_completed",
        )
        emit_event(db, EventType.VIDEO_SKIPPED, video_id=video_id, extra={"reason": "already_completed"})
        return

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

    except BlockedVideoError as exc:
        # Copyright / DMCA block — no retry, no dead-letter, log for manual review.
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

    except FailedVideoError as exc:
        # All retry attempts exhausted — route to dead-letter collection.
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
    _configure_events(db)  # enable module-level emit() for upload-tier functions
    _start_alert_scheduler(db)  # 5-minute alert evaluation loop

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

        _predictor = _get_dedup_predictor()
        for i, entry in enumerate(entries, start=1):
            log.info("video_queue", stage="scrape", index=i, total=len(entries))
            process_video(db, client, entry, _predictor=_predictor)
            time.sleep(_get_current_delay(db))

    log.info("pipeline_complete", stage="catalog", status="COMPLETED")
    clear_context()


if __name__ == "__main__":
    run()
