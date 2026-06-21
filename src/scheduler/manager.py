"""
Distributed Ingestion Scheduler — Zedmora Video Pipeline

Reads timezone-aware cron schedules from the Firestore `ingestion_schedules`
collection and registers them as APScheduler background jobs.  A Firestore
transaction-based distributed lock prevents concurrent execution for the same
channel across multiple worker processes.

Firestore schema
────────────────
ingestion_schedules/{doc_id}:
  channel_id  str   — unique channel identifier (e.g. "sport-chan")
  cron        str   — 5-field cron: "MIN HOUR DOM MON DOW" (e.g. "0 */2 * * *")
  timezone    str   — IANA timezone name (e.g. "UTC", "America/New_York")
  enabled     bool  — set False to pause without deleting
  priority    int   — informational; higher value = higher priority (default 1)

ingestion_locks/{channel_id}:
  channel_id  str   — mirrored from schedule
  locked_by   str   — worker UUID that holds the lock
  locked_at   str   — ISO-8601 acquire timestamp
  expires_at  str   — ISO-8601 expiry (now + LOCK_TTL_SECONDS)

Locking protocol
────────────────
Before ingestion starts, the scheduler calls `_try_acquire_lock()`.  Inside a
Firestore transaction the existing lock document is read and its `expires_at`
compared to UTC now.  If the lock is absent or expired the transaction writes a
new lock document and returns True.  If the lock is still valid, the transaction
aborts and returns False (the job is skipped for this cycle).

On completion (or error), `_release_lock()` deletes the document so the next
cycle can start immediately rather than waiting for TTL expiry.

Usage
─────
    scheduler = start_ingestion_scheduler(db, ingestion_fn)
    # …
    scheduler.shutdown()
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import structlog

log = structlog.get_logger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────
SCHEDULES_COLLECTION = "ingestion_schedules"
LOCKS_COLLECTION     = "ingestion_locks"
LOCK_TTL_SECONDS     = 1800   # 30 minutes; covers worst-case ingestion run

# Per-process identity string embedded in every lock document.
_DEFAULT_WORKER_ID = f"worker-{uuid.uuid4().hex[:8]}"


# ══════════════════════════════════════════════════════════════════════════════
# Distributed lock helpers
# ══════════════════════════════════════════════════════════════════════════════

def _try_acquire_lock(
    db:        Any,
    channel_id: str,
    worker_id:  str,
    ttl:        int = LOCK_TTL_SECONDS,
    _now:       datetime | None = None,
    _fs:        Any | None = None,
) -> bool:
    """
    Atomically acquire an ingestion lock for *channel_id* via a Firestore
    transaction.  Returns True if the lock was acquired, False if another
    worker currently holds it.

    Args:
        _fs:  Override for the ``firebase_admin.firestore`` module.  Pass a
              stub whose ``.transactional`` is an identity decorator to allow
              the business logic to run in unit tests without the SDK.
    """
    if _fs is None:
        from firebase_admin import firestore as _fs  # lazy — no import-time SDK init

    now      = _now or datetime.now(timezone.utc)
    expires  = now + timedelta(seconds=ttl)
    lock_ref = db.collection(LOCKS_COLLECTION).document(channel_id)
    acquired = False

    @_fs.transactional
    def _txn(transaction: Any) -> None:
        nonlocal acquired
        snapshot = lock_ref.get(transaction=transaction)
        if snapshot.exists:
            data    = snapshot.to_dict() or {}
            exp_str = data.get("expires_at", "")
            if exp_str:
                try:
                    held = datetime.fromisoformat(exp_str)
                    if held.tzinfo is None:
                        held = held.replace(tzinfo=timezone.utc)
                    if held > now:
                        log.debug(
                            "lock_held",
                            channel_id=channel_id,
                            held_by=data.get("locked_by"),
                            expires_at=exp_str,
                        )
                        return   # lock still valid — do not overwrite
                except ValueError:
                    pass         # malformed date — treat as expired

        transaction.set(lock_ref, {
            "channel_id": channel_id,
            "locked_by":  worker_id,
            "locked_at":  now.isoformat(),
            "expires_at": expires.isoformat(),
        })
        acquired = True

    _txn(db.transaction())
    return acquired


def _release_lock(db: Any, channel_id: str, worker_id: str) -> None:
    """
    Delete the ingestion lock for *channel_id* if it is still owned by
    *worker_id*.  Silently ignores missing or foreign documents.
    """
    try:
        lock_ref = db.collection(LOCKS_COLLECTION).document(channel_id)
        snap = lock_ref.get()
        if snap.exists:
            data = snap.to_dict() or {}
            if data.get("locked_by") == worker_id:
                lock_ref.delete()
                log.debug("lock_released", channel_id=channel_id, worker_id=worker_id)
    except Exception as exc:
        log.warning("lock_release_error", channel_id=channel_id, error=str(exc))


# ══════════════════════════════════════════════════════════════════════════════
# Scheduler
# ══════════════════════════════════════════════════════════════════════════════

class IngestionScheduler:
    """
    APScheduler-backed distributed ingestion scheduler.

    For every document in ``ingestion_schedules`` (where ``enabled == True``),
    a timezone-aware cron job is registered.  Before each run the scheduler
    attempts to acquire a Firestore distributed lock; if the lock is held the
    run is silently skipped so no two workers process the same channel at once.

    Args:
        db:            Firestore client.
        ingestion_fn:  Callable invoked for each scheduled run.
                       Signature: ``fn(channel_id: str) -> None``.
        lock_ttl:      Lock time-to-live in seconds (default 30 minutes).
        _scheduler:    Override the APScheduler instance (for testing).
        _worker_id:    Override the worker identity string (for testing).
        _fs:           Override ``firebase_admin.firestore`` (for testing).
    """

    def __init__(
        self,
        db:           Any,
        ingestion_fn: Callable[[str], Any],
        lock_ttl:     int      = LOCK_TTL_SECONDS,
        _scheduler:   Any      = None,
        _worker_id:   str      = _DEFAULT_WORKER_ID,
        _fs:          Any      = None,
    ) -> None:
        self.db           = db
        self.ingestion_fn = ingestion_fn
        self.lock_ttl     = lock_ttl
        self._worker_id   = _worker_id
        self._fs          = _fs
        self._loaded      = False

        if _scheduler is not None:
            self._scheduler = _scheduler
        else:
            from apscheduler.schedulers.background import BackgroundScheduler
            self._scheduler = BackgroundScheduler(timezone="UTC")

    # ── Public API ─────────────────────────────────────────────────────────────

    def load_schedules(self) -> int:
        """
        Read all enabled schedules from Firestore and register APScheduler
        cron jobs.  Existing jobs with the same channel_id are replaced.

        Returns the number of schedules registered.
        """
        try:
            docs = (
                self.db.collection(SCHEDULES_COLLECTION)
                .where("enabled", "==", True)
                .stream()
            )
        except Exception as exc:
            log.error("schedules_load_failed", error=str(exc))
            return 0

        count = 0
        for doc in docs:
            schedule = doc.to_dict() or {}
            channel_id = schedule.get("channel_id", doc.id)
            try:
                self._register_job(channel_id, schedule)
                count += 1
            except Exception as exc:
                log.warning(
                    "schedule_register_failed",
                    channel_id=channel_id,
                    error=str(exc),
                )

        self._loaded = True
        log.info("schedules_loaded", count=count)
        return count

    def _register_job(self, channel_id: str, schedule: dict) -> None:
        """Parse the cron expression and add an APScheduler job."""
        cron_expr = schedule.get("cron", "0 * * * *")
        tz_name   = schedule.get("timezone", "UTC")

        parts = cron_expr.strip().split()
        if len(parts) != 5:
            raise ValueError(
                f"Invalid cron expression {cron_expr!r} for channel {channel_id!r}: "
                "expected 5 space-separated fields (MIN HOUR DOM MON DOW)"
            )
        minute, hour, day, month, day_of_week = parts

        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tz_name)
        except Exception:
            log.warning("unknown_timezone", tz=tz_name, channel_id=channel_id)
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("UTC")

        self._scheduler.add_job(
            self._guarded_run,
            trigger="cron",
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=day_of_week,
            timezone=tz,
            args=[channel_id],
            id=f"ingest_{channel_id}",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )
        log.info(
            "schedule_registered",
            channel_id=channel_id,
            cron=cron_expr,
            timezone=tz_name,
        )

    def _guarded_run(self, channel_id: str) -> dict:
        """
        Acquire the distributed lock, run ingestion, then release the lock.

        Returns a status dict:
          ``{"channel_id": ..., "status": "ok"|"skipped"|"error",
             "error": str | None}``
        """
        if not _try_acquire_lock(
            self.db,
            channel_id,
            self._worker_id,
            ttl=self.lock_ttl,
            _fs=self._fs,
        ):
            log.warning(
                "ingestion_skipped_lock_held",
                channel_id=channel_id,
                worker_id=self._worker_id,
            )
            return {"channel_id": channel_id, "status": "skipped", "error": None}

        error_msg: str | None = None
        try:
            log.info("ingestion_started", channel_id=channel_id)
            self.ingestion_fn(channel_id)
            log.info("ingestion_completed", channel_id=channel_id)
            return {"channel_id": channel_id, "status": "ok", "error": None}
        except Exception as exc:
            error_msg = str(exc)
            log.error(
                "ingestion_failed",
                channel_id=channel_id,
                error=error_msg,
            )
            return {"channel_id": channel_id, "status": "error", "error": error_msg}
        finally:
            _release_lock(self.db, channel_id, self._worker_id)

    def start(self) -> None:
        """Load schedules (if not already done) and start the APScheduler."""
        if not self._loaded:
            self.load_schedules()
        self._scheduler.start()
        log.info(
            "ingestion_scheduler_started",
            worker_id=self._worker_id,
            jobs=len(self._scheduler.get_jobs()),
        )

    def shutdown(self, wait: bool = True) -> None:
        """Stop the APScheduler gracefully."""
        self._scheduler.shutdown(wait=wait)
        log.info("ingestion_scheduler_stopped")

    def get_job_ids(self) -> list[str]:
        """Return the IDs of all currently registered jobs."""
        return [job.id for job in self._scheduler.get_jobs()]


# ── Convenience factory ────────────────────────────────────────────────────────

def start_ingestion_scheduler(
    db:           Any,
    ingestion_fn: Callable[[str], Any],
    lock_ttl:     int = LOCK_TTL_SECONDS,
) -> IngestionScheduler:
    """
    Create, load, and start an ``IngestionScheduler`` in one call.

    Returns the running scheduler; call ``.shutdown()`` to stop it cleanly.
    """
    scheduler = IngestionScheduler(db, ingestion_fn, lock_ttl=lock_ttl)
    scheduler.start()
    return scheduler
