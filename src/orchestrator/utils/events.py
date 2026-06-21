"""
Append-only activity event stream for the Zedmora pipeline.

Writes structured events to the Firestore `activity_log` collection.
Each document is guaranteed to be < 1 KB. The collection is capped at
50,000 documents; once every PRUNE_SAMPLE_RATE writes a lightweight probe
is run and the oldest PRUNE_BATCH documents are deleted if the cap is met.

Supported event types (exactly 12):
  SCRAPE_STARTED, SCRAPE_COMPLETED, SCRAPE_FAILED
  VIDEO_DISCOVERED, VIDEO_SKIPPED, VIDEO_PROCESSING,
  VIDEO_UPLOADED, VIDEO_BLOCKED,
  UPLOAD_VIA_DIRECT_URL, UPLOAD_VIA_LOCAL, UPLOAD_RETRY,
  CATALOG_CARD_WRITTEN

Two call styles are provided:
  emit_event(db, event_type, **fields)  — explicit db, preferred inside modules
                                          that already hold a Firestore client
  emit(event_type, **fields)            — uses the module-level db set by
                                          configure(db); safe no-op if not set
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from .logger import get_logger

log = get_logger(__name__)

# ── Event catalogue ────────────────────────────────────────────────────────────

class EventType(str, Enum):
    SCRAPE_STARTED        = "SCRAPE_STARTED"
    SCRAPE_COMPLETED      = "SCRAPE_COMPLETED"
    SCRAPE_FAILED         = "SCRAPE_FAILED"
    VIDEO_DISCOVERED      = "VIDEO_DISCOVERED"
    VIDEO_SKIPPED         = "VIDEO_SKIPPED"
    VIDEO_PROCESSING      = "VIDEO_PROCESSING"
    VIDEO_UPLOADED        = "VIDEO_UPLOADED"
    VIDEO_BLOCKED         = "VIDEO_BLOCKED"
    UPLOAD_VIA_DIRECT_URL = "UPLOAD_VIA_DIRECT_URL"
    UPLOAD_VIA_LOCAL      = "UPLOAD_VIA_LOCAL"
    UPLOAD_RETRY          = "UPLOAD_RETRY"
    CATALOG_CARD_WRITTEN  = "CATALOG_CARD_WRITTEN"


# ── Collection & cap settings ─────────────────────────────────────────────────

COLLECTION        = "activity_log"
CAP               = 50_000   # maximum live documents in the collection
PRUNE_BATCH       = 500      # documents to delete per pruning pass
PRUNE_SAMPLE_RATE = 100      # check cap every N writes to amortise cost

_write_counter: int = 0      # module-level counter (single-process; not atomic)


# ── Core write function ────────────────────────────────────────────────────────

def emit_event(
    db: Any,
    event_type: EventType | str,
    *,
    video_id: str | None = None,
    channel: str | None = None,
    operation_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """
    Write one activity event to Firestore `activity_log`.

    Field limits enforce the <1 KB payload guarantee:
      video_id     → 128 chars
      channel      → 64 chars
      operation_id → 64 chars
      extra        → ≤5 keys, each value truncated to 100 chars
    """
    global _write_counter

    from firebase_admin import firestore as _fs  # lazy to avoid import-time SDK init

    ts_now = datetime.now(timezone.utc).isoformat()
    et_str = event_type.value if hasattr(event_type, "value") else str(event_type)
    payload: dict[str, Any] = {
        "event_type": et_str[:32],
        "timestamp":  ts_now,
        "server_ts":  _fs.SERVER_TIMESTAMP,
    }
    if video_id:
        payload["video_id"] = video_id[:128]
    if channel:
        payload["channel"] = channel[:64]
    if operation_id:
        payload["operation_id"] = operation_id[:64]
    if extra:
        payload["extra"] = {k[:32]: str(v)[:100] for k, v in list(extra.items())[:5]}

    db.collection(COLLECTION).add(payload)
    _write_counter += 1

    if _write_counter % PRUNE_SAMPLE_RATE == 0:
        _prune_if_needed(db)


def _prune_if_needed(db: Any) -> None:
    """
    Delete the oldest PRUNE_BATCH documents if the collection is at capacity.
    Uses a limit-probe to avoid a full collection scan: if CAP + PRUNE_BATCH
    documents can be retrieved, the cap has been reached.
    Best-effort — exceptions are swallowed so the pipeline is never impacted.
    """
    try:
        probe = list(db.collection(COLLECTION).limit(CAP + PRUNE_BATCH).stream())
        if len(probe) < CAP:
            return
        # Sort in Python to avoid needing a composite Firestore index in tests.
        oldest = sorted(probe, key=lambda d: d.to_dict().get("timestamp", ""))[:PRUNE_BATCH]
        batch = db.batch()
        for doc in oldest:
            batch.delete(doc.reference)
        batch.commit()
        log.info(
            "activity_log_pruned",
            stage="catalog",
            deleted=len(oldest),
            cap=CAP,
        )
    except Exception:
        pass  # pruning is best-effort


def prune_activity_log(db: Any) -> int:
    """
    Public entry point for on-demand pruning (e.g., called by the alert scheduler).
    Returns the number of documents deleted.
    """
    try:
        probe = list(db.collection(COLLECTION).limit(CAP + PRUNE_BATCH).stream())
        if len(probe) < CAP:
            return 0
        oldest = sorted(probe, key=lambda d: d.to_dict().get("timestamp", ""))[:PRUNE_BATCH]
        batch = db.batch()
        for doc in oldest:
            batch.delete(doc.reference)
        batch.commit()
        return len(oldest)
    except Exception:
        return 0


# ── Module-level (deferred) emit ───────────────────────────────────────────────

_active_db: Any | None = None


def configure(db: Any) -> None:
    """
    Register the Firestore client for deferred emission.
    Call once after get_firestore_client() in the orchestrator's run().
    """
    global _active_db
    _active_db = db


def emit(
    event_type: EventType | str,
    **kwargs: Any,
) -> None:
    """
    Emit an event using the module-level configured db.
    Silent no-op when configure() has not been called (e.g., during tests
    that don't set up a db for the upload-tier helper functions).
    """
    if _active_db is not None:
        emit_event(_active_db, event_type, **kwargs)
