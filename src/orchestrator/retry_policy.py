"""
Retry policy and dead-letter routing for the Zedmora video pipeline.

Decision table:
  BLOCKED       — copyright / DMCA / content-owner block.
                  Do NOT retry. Log immediately for manual rights review.
  RATE_LIMITED  — Dailymotion upload quota exceeded.
                  Do NOT retry. Raises through the call stack to trigger the
                  circuit breaker in run(), which halts the current pass cleanly.
                  The video is marked RATE_LIMITED in the ingestion ledger; the
                  next scheduled run will retry it from scratch.
  FAILED        — transient upload or API error.
                  Retry up to MAX_ATTEMPTS=3 times with exponential backoff
                  (base intervals: 2 s, 4 s, 8 s) plus jitter bounded by
                  INTER_VIDEO_DELAY so retries respect the pipeline rate limit.
  Permanent FAILED — after all retries are exhausted, the video entry is
                  written to the Firestore `failed_videos` dead-letter collection
                  for manual intervention.
"""
from __future__ import annotations

import logging
import os
import traceback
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

# Read from env to stay in sync with orchestrator.py; default matches its value.
_INTER_VIDEO_DELAY: float = float(os.environ.get("INTER_VIDEO_DELAY", "30"))


# ── Exception hierarchy ────────────────────────────────────────────────────────

class BlockedVideoError(Exception):
    """
    Video blocked by copyright / DMCA / content-ownership policy.
    Must NOT be retried — requires manual rights-review.
    """


class FailedVideoError(Exception):
    """
    Transient upload or Dailymotion API failure.
    Eligible for automatic retry up to MAX_ATTEMPTS times.
    After exhaustion the video is written to the dead-letter collection.
    """


class RateLimitedError(Exception):
    """
    Dailymotion upload rate limit hit (access_forbidden + rate-limit message).

    NOT retried — this is the circuit-breaker signal. When raised it propagates
    through _attempt_upload → process_video → run(), where run() catches it,
    logs a structured warning, and exits the current ingestion pass cleanly with
    exit code 0. The video that triggered it is marked RATE_LIMITED in Firestore;
    remaining queued videos are left untouched for the next scheduled pass.
    """


# ── Retry decorator ────────────────────────────────────────────────────────────

def _log_before_sleep(rs: RetryCallState) -> None:
    """Structured log emitted before each retry sleep."""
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


#: Apply to any callable that performs an upload attempt.
#: Retries only FailedVideoError (transient errors); RateLimitedError and
#: BlockedVideoError propagate immediately — they are not transient.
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
    from firebase_admin import firestore as _fs  # lazy — no import-time SDK init needed

    payload: dict[str, Any] = {
        "video_id":   video_id,
        "title":      (entry.get("title") or "Unknown").strip(),
        "source_url": entry.get("url") or entry.get("webpage_url") or "",
        "retry_count": retry_count,
        "error":      error_text[:4000],
        "failed_at":  _fs.SERVER_TIMESTAMP,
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
