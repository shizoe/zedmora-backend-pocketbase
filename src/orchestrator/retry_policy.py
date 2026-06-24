"""
Retry policy and dead-letter routing for the Zedmora video pipeline.

Decision table:
  FailedVideoError      — transient upload or API error (network timeout, 5xx, etc.).
                          Retry up to MAX_ATTEMPTS=3 times with exponential backoff
                          (base intervals: 2 s, 4 s, 8 s) plus jitter.
  ArchiveRateLimitError — Archive.org HTTP 503 SlowDown (rate-limit / spam-guard hit).
                          Retry up to MAX_ATTEMPTS=3 times but waits 5 minutes between
                          attempts to satisfy Archive.org's cooldown window.
  Permanent FAILED — after all retries are exhausted the video is written to the
                     Firestore `failed_videos` dead-letter collection.
"""
from __future__ import annotations

import logging
import os
import random
from typing import Any

from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
)

from .utils.logger import get_logger

log = get_logger(__name__)
_stdlib_log = logging.getLogger(__name__)

# ── Tuning constants ───────────────────────────────────────────────────────────

MAX_ATTEMPTS: int = 3
_INTER_VIDEO_DELAY: float = float(os.environ.get("INTER_VIDEO_DELAY", "90"))

# How long to pause after a SlowDown 503 before retrying (seconds).
# Archive.org's spam-guard typically clears within a few minutes.
_SLOWDOWN_BACKOFF: float = float(os.environ.get("IA_SLOWDOWN_BACKOFF", "300"))


# ── Exception hierarchy ────────────────────────────────────────────────────────

class FailedVideoError(Exception):
    """
    Transient upload or API failure (download error, Archive.org 5xx, timeout).
    Eligible for automatic retry up to MAX_ATTEMPTS times with short backoff.
    After exhaustion the video is written to the dead-letter collection.
    """


class ArchiveRateLimitError(FailedVideoError):
    """
    Archive.org returned HTTP 503 SlowDown — the account's upload rate was
    flagged. Inherits FailedVideoError so it is caught by the same retry
    decorator, but the wait strategy gives it a 5-minute cooldown instead
    of the short exponential backoff used for ordinary failures.
    """


# ── Wait strategy ──────────────────────────────────────────────────────────────

def _smart_wait(retry_state: RetryCallState) -> float:
    """
    Per-exception-type wait:
      ArchiveRateLimitError → _SLOWDOWN_BACKOFF seconds + jitter (default 5 min)
      FailedVideoError      → exponential 2 s → 4 s → 8 s + jitter
    """
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    if isinstance(exc, ArchiveRateLimitError):
        return _SLOWDOWN_BACKOFF + random.uniform(0, 30)
    attempt = retry_state.attempt_number
    exp_base = min(2.0 ** attempt * 2, 8.0)
    return exp_base + random.uniform(0, min(_INTER_VIDEO_DELAY, 30))


# ── Retry decorator ────────────────────────────────────────────────────────────

def _log_before_sleep(rs: RetryCallState) -> None:
    exc = rs.outcome.exception() if rs.outcome else None
    wait_secs = rs.next_action.sleep if rs.next_action else None
    log.warning(
        "upload_retry_scheduled",
        stage="upload",
        attempt=rs.attempt_number,
        max_attempts=MAX_ATTEMPTS,
        retry_in_seconds=round(wait_secs, 1) if wait_secs is not None else None,
        error_type=type(exc).__name__ if exc else None,
        error=str(exc)[:200] if exc else None,
    )
    from .utils.events import EventType, emit
    emit(EventType.UPLOAD_RETRY, extra={"attempt": str(rs.attempt_number)})


video_upload_retry = retry(
    retry=retry_if_exception_type(FailedVideoError),
    stop=stop_after_attempt(MAX_ATTEMPTS),
    wait=_smart_wait,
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
