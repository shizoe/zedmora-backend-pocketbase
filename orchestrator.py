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

import os
import time
import logging
import traceback
from pathlib import Path

import requests
import yt_dlp
import firebase_admin
from firebase_admin import credentials, firestore
import dailymotion as dm_sdk

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("orchestrator")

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
    doc = db.collection("ingestion_ledger").document(video_id).get()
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
        payload["error"] = error[:2000]  # Firestore field cap guard
    db.collection("ingestion_ledger").document(video_id).set(payload, merge=True)


def write_movie_card(
    db: firestore.Client,
    *,
    title: str,
    description: str,
    category_id: str,
    native_dailymotion_id: str,
    private_id: str,
) -> None:
    db.collection("movies").add({
        "title": title,
        "description": description,
        "category_id": category_id,
        "native_dailymotion_id": native_dailymotion_id,
        "private_id": private_id,
        "created_at": firestore.SERVER_TIMESTAMP,
    })
    log.info("Firestore movie card written: %s", native_dailymotion_id)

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
    log.info("Dailymotion OAuth2 client initialised.")
    return client

# ─── Scraping tier (flat-playlist, no stream download) ───────────────────────

def list_channel_videos(channel_url: str) -> list[dict]:
    """
    Extracts video metadata from a Dailymotion channel URL without
    loading video payloads. Returns a list of entry dicts containing
    at minimum: id, url, title, description.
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
    log.info("Channel %s — %d videos discovered.", channel_url, len(entries))
    return entries

# ─── Download tier ────────────────────────────────────────────────────────────

def download_video(video_url: str) -> bool:
    """
    Downloads the video stream at max 1080p into TMP_FILE.
    Returns True on success, False otherwise.
    """
    TMP_FILE.unlink(missing_ok=True)

    ydl_opts = {
        # Prefer 1080p mp4 with m4a audio; merge into mp4 container.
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
        log.info("Download complete: %s (%.1f MB)", TMP_FILE, TMP_FILE.stat().st_size / 1e6)
    else:
        log.error("yt-dlp exited with code %s or produced an empty file.", exit_code)
    return success

# ─── Upload tier ──────────────────────────────────────────────────────────────

_VIDEO_FIELDS = "id,private_id,title,status,channel"

_BASE_VIDEO_PARAMS = {
    "channel": "shortfilms",
    "published": "1",
    "private": "1",        # Hidden from public Dailymotion catalogue.
    "fields": _VIDEO_FIELDS,
}


def _commit_video(client: dm_sdk.Dailymotion, url: str, title: str) -> dict:
    """Commits a video (by its Dailymotion file URL) to the destination channel."""
    return client.post("/me/videos", {**_BASE_VIDEO_PARAMS, "url": url, "title": title})


def upload_via_direct_url(
    client: dm_sdk.Dailymotion,
    source_url: str,
    title: str,
) -> dict | None:
    """
    Server-side ingestion: passes the source URL directly to Dailymotion so
    their infrastructure pulls the file — no local bandwidth or disk consumed.

    Note: this path requires partner-tier API access on the destination account.
    If it is unavailable, the pipeline automatically falls back to local download.
    """
    try:
        resp = _commit_video(client, source_url, title)
        if isinstance(resp, dict) and resp.get("id"):
            log.info("Direct-URL ingestion succeeded.")
            return resp
    except Exception as exc:
        log.debug("Direct-URL path rejected: %s", exc)
    return None


def upload_via_local_file(client: dm_sdk.Dailymotion, title: str) -> dict:
    """
    Local-file upload path:
      1. Obtain a single-use upload URL from /file/upload.
      2. POST the mp4 payload as multipart to that URL.
      3. Pass the returned file URL to /me/videos to commit the asset.
    """
    # Step 1 — obtain upload slot
    slot = client.get("/file/upload")
    upload_url = (slot or {}).get("upload_url")
    if not upload_url:
        raise RuntimeError(f"Dailymotion /file/upload returned no upload_url: {slot}")

    # Step 2 — stream the file to the upload endpoint
    log.info("Uploading %s to %s …", TMP_FILE.name, upload_url)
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

    # Step 3 — commit the asset
    result = _commit_video(client, file_url, title)
    if not isinstance(result, dict) or not result.get("id"):
        raise RuntimeError(f"Video commit call returned unexpected response: {result}")
    return result


def upload_video(
    client: dm_sdk.Dailymotion,
    source_url: str,
    title: str,
) -> dict:
    """
    Orchestrates the upload strategy:
      1. Try zero-bandwidth direct-URL ingestion.
      2. Fall back to local yt-dlp download → multipart upload.
    """
    result = upload_via_direct_url(client, source_url, title)
    if result:
        return result

    log.info("Falling back to local download for: %s", title)
    if not download_video(source_url):
        raise RuntimeError("yt-dlp download failed or produced an empty file.")

    return upload_via_local_file(client, title)

# ─── Per-video pipeline orchestration ────────────────────────────────────────

_COPYRIGHT_KEYWORDS = frozenset({"copyright", "content_owner", "blocked", "dmca", "takedown"})


def _classify_error(exc: BaseException) -> str:
    msg = str(exc).lower()
    return "BLOCKED" if any(kw in msg for kw in _COPYRIGHT_KEYWORDS) else "FAILED"


def process_video(
    db: firestore.Client,
    client: dm_sdk.Dailymotion,
    entry: dict,
) -> None:
    # Normalise entry fields across yt-dlp flat-playlist output variants.
    video_id    = entry.get("id") or ""
    video_url   = entry.get("url") or entry.get("webpage_url") or ""
    title       = (entry.get("title") or "Untitled").strip()
    description = (entry.get("description") or "").strip()

    if not video_id or not video_url:
        log.warning("Skipping entry with missing id/url: %s", entry)
        return

    # ── Deduplication check ───────────────────────────────────────────────────
    if is_completed(db, video_id):
        log.info("SKIP  [%s] already COMPLETED in ledger.", video_id)
        return

    log.info("START [%s] %s", video_id, title)
    set_ledger_status(db, video_id, "IN_PROGRESS")

    try:
        resp = upload_video(client, video_url, title)

        dm_id      = resp["id"]
        private_id = resp.get("private_id") or ""

        # ── Write production catalog card ─────────────────────────────────────
        write_movie_card(
            db,
            title=title,
            description=description,
            category_id="shortfilms",
            native_dailymotion_id=dm_id,
            private_id=private_id,
        )

        # ── Mark ledger complete ──────────────────────────────────────────────
        set_ledger_status(db, video_id, "COMPLETED")
        log.info("DONE  [%s] → DM id=%s  private_id=%s", video_id, dm_id, private_id)

    except Exception as exc:
        status   = _classify_error(exc)
        err_text = traceback.format_exc()
        set_ledger_status(db, video_id, status, error=err_text)
        log.error("%s [%s] — %s", status, video_id, exc)

    finally:
        # Always remove the local temp file, even on success.
        TMP_FILE.unlink(missing_ok=True)

# ─── Main pipeline loop ───────────────────────────────────────────────────────

def run() -> None:
    if not SOURCE_CHANNELS:
        log.warning("SOURCE_CHANNELS list is empty. Add at least one channel URL.")
        return

    db     = get_firestore_client()
    client = build_dm_client()

    for channel_url in SOURCE_CHANNELS:
        log.info("═══ Scraping channel: %s ═══", channel_url)
        try:
            entries = list_channel_videos(channel_url)
        except Exception as exc:
            log.error("Failed to list channel %s: %s", channel_url, exc)
            continue

        for i, entry in enumerate(entries, start=1):
            log.info("── Video %d / %d", i, len(entries))
            process_video(db, client, entry)
            time.sleep(INTER_VIDEO_DELAY)

    log.info("Pipeline run complete.")


if __name__ == "__main__":
    run()
