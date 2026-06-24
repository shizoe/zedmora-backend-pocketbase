"""
Retry policy and dead-letter routing for the Zedmora video pipeline.

Decision table:
  FAILED    — transient upload or API error (network timeout, Archive.org 5xx, etc.).
              Retry up to MAX_ATTEMPTS=3 times with exponential backoff
              (base intervals: 2 s, 4 s, 8 s) plus jitter bounded by
              INTER_VIDEO_DELAY so retries respect the pipeline rate limit.
  Permanent FAILED — after all retries are exhausted, the video entry is
              written to the Firestore `failed_videos` dead-letter collection
              for manual intervention.

Note: RateLimitedError has been removed. Archive.org imposes no per-account
upload rate limits. The per-run cap (MAX_DAILY_UPLOADS) is enforced in run()
as a courtesy, not as a circuit breaker triggered by an API error.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)

from .utils.logger import get_logger

log = get_logger(__name__)
_stdlib_log = logging.getLogger(__name__)

# ── Tuning constants ───────────────────────────────────────────────────────────

MAX_ATTEMPTS: int = 3
_INTER_VIDEO_DELAY: float = float(os.environ.get("INTER_VIDEO_DELAY", "10"))


# ── Exception hierarchy ────────────────────────────────────────────────────────

class FailedVideoError(Exception):
    """
    Transient upload or API failure (download error, Archive.org 5xx, timeout).
    Eligible for automatic retry up to MAX_ATTEMPTS times.
    After exhaustion the video is written to the dead-letter collection.
    """


# ── Retry decorator ────────────────────────────────────────────────────────────

def _log_before_sleep(rs: RetryCallState) -> None:
    exc = rs.outcome.exception() if rs.outcome else None
    wait_secs = rs.next_action.sleep if rs.next_action else None
    log.warning(
        "upload_retry_scheduled",
        stage="upload",
        attempt=rs.attempt_number,
        max_attempts=MAX_ATTEMPTS,
        retry_in_seconds=round(wait_secs, 2) if wait_secs is not None else None,
        error=str(exc) if exc else None,
    )
    from .utils.events import EventType, emit
    emit(EventType.UPLOAD_RETRY, extra={"attempt": str(rs.attempt_number)})


video_upload_retry = retry(
    retry=retry_if_exception_type(FailedVideoError),
    stop=stop_after_attempt(MAX_ATTEMPTS),
    wait=(
        wait_exponential(multiplier=2, min=2, max=8)
        + wait_random(min=0, max=_INTER_VIDEO_DELAY)
    ),
    before_sleep=_log_before_sleep,
    reraise=True,
)


# ── Dead-letter routing ────────────────────────────────────────────────────────

def send_to_dead_letter(
    db: Any,
    video_id: str,
    entry: dict[str, Any],
    error_text: str,
    retry_count: int = MAX_ATTEMPTS,
) -> None:
    """
    Persist a permanently-failed video record to the Firestore `failed_videos`
    collection. Operators should inspect this collection and retry manually
    after diagnosing the root cause.
    """
    from firebase_admin import firestore as _fs

    payload: dict[str, Any] = {
        "video_id":    video_id,
        "title":       (entry.get("title") or "Unknown").strip(),
        "source_url":  entry.get("url") or entry.get("webpage_url") or "",
        "retry_count": retry_count,
        "error":       error_text[:4000],
        "failed_at":   _fs.SERVER_TIMESTAMP,
    }
    db.collection("failed_videos").document(video_id).set(payload)
    log.warning(
        "dead_letter_written",
        video_id=video_id,
        stage="upload",
        status="DEAD_LETTER",
        retry_count=retry_count,
        remediation_hint=(
            "Inspect the `failed_videos` Firestore collection. "
            "Fix the root cause and re-queue the video manually."
        ),
    )
