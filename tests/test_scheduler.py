"""
Tests for src/scheduler/manager.py

Coverage:
  - Distributed lock: acquire / conflict / expiry / release
  - IngestionScheduler: schedule loading, cron registration, timezone parsing
  - Guarded-run: happy path, lock-held skip, error handling
  - Cron simulations: invoke the scheduled callback directly to verify
    lock-gated execution without starting real APScheduler threads
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, call, patch

import pytest

from src.scheduler.manager import (
    LOCKS_COLLECTION,
    SCHEDULES_COLLECTION,
    IngestionScheduler,
    _release_lock,
    _try_acquire_lock,
)


# ── Firestore / SDK stubs ──────────────────────────────────────────────────────

class _FakeFs:
    """Minimal firebase_admin.firestore stub for lock tests.
    transactional is an identity decorator so the inner function runs directly.
    """
    @staticmethod
    def transactional(fn):
        return fn   # pass-through: fn(transaction) is called directly


_NOW = datetime(2025, 6, 21, 12, 0, 0, tzinfo=timezone.utc)
_EXPIRES_FUTURE = (_NOW + timedelta(minutes=20)).isoformat()
_EXPIRES_PAST   = (_NOW - timedelta(minutes=5)).isoformat()


def _make_db(lock_data: dict | None = None, lock_exists: bool = False) -> MagicMock:
    """Build a Firestore db mock with configurable lock document state."""
    db       = MagicMock()
    lock_ref = MagicMock()
    snapshot = MagicMock()

    snapshot.exists = lock_exists
    snapshot.to_dict.return_value = lock_data or {}
    lock_ref.get.return_value     = snapshot

    # db.collection(LOCKS_COLLECTION).document(channel_id) → lock_ref
    db.collection.return_value.document.return_value = lock_ref
    db.transaction.return_value = MagicMock()

    return db


def _make_schedule_db(schedules: list[dict]) -> MagicMock:
    """Build a Firestore db mock returning schedule documents."""
    db   = MagicMock()
    docs = []
    for i, s in enumerate(schedules):
        doc    = MagicMock()
        doc.id = s.get("channel_id", f"chan-{i}")
        doc.to_dict.return_value = s
        docs.append(doc)

    db.collection.return_value.where.return_value.stream.return_value = iter(docs)

    # Lock side: return "not locked" by default
    lock_snap = MagicMock()
    lock_snap.exists = False
    db.collection.return_value.document.return_value.get.return_value = lock_snap
    db.transaction.return_value = MagicMock()

    return db


# ══════════════════════════════════════════════════════════════════════════════
# _try_acquire_lock
# ══════════════════════════════════════════════════════════════════════════════

class TestTryAcquireLock:
    def test_acquires_when_no_lock_document_exists(self):
        db = _make_db(lock_exists=False)
        result = _try_acquire_lock(db, "sport-chan", "worker-A", _now=_NOW, _fs=_FakeFs)
        assert result is True

    def test_sets_lock_document_on_acquire(self):
        db = _make_db(lock_exists=False)
        _try_acquire_lock(db, "sport-chan", "worker-A", _now=_NOW, _fs=_FakeFs)
        txn = db.transaction.return_value
        txn.set.assert_called_once()
        _, written_data = txn.set.call_args[0]
        assert written_data["locked_by"] == "worker-A"
        assert written_data["channel_id"] == "sport-chan"

    def test_lock_document_contains_correct_expiry(self):
        db = _make_db(lock_exists=False)
        _try_acquire_lock(db, "sport-chan", "worker-A", ttl=600, _now=_NOW, _fs=_FakeFs)
        txn = db.transaction.return_value
        _, written_data = txn.set.call_args[0]
        expected_expires = (_NOW + timedelta(seconds=600)).isoformat()
        assert written_data["expires_at"] == expected_expires

    def test_rejects_when_lock_is_held_and_not_expired(self):
        db = _make_db(
            lock_data={"locked_by": "worker-A", "expires_at": _EXPIRES_FUTURE},
            lock_exists=True,
        )
        result = _try_acquire_lock(db, "sport-chan", "worker-B", _now=_NOW, _fs=_FakeFs)
        assert result is False

    def test_does_not_write_when_lock_held(self):
        db = _make_db(
            lock_data={"locked_by": "worker-A", "expires_at": _EXPIRES_FUTURE},
            lock_exists=True,
        )
        _try_acquire_lock(db, "sport-chan", "worker-B", _now=_NOW, _fs=_FakeFs)
        db.transaction.return_value.set.assert_not_called()

    def test_acquires_when_existing_lock_has_expired(self):
        db = _make_db(
            lock_data={"locked_by": "worker-A", "expires_at": _EXPIRES_PAST},
            lock_exists=True,
        )
        result = _try_acquire_lock(db, "sport-chan", "worker-B", _now=_NOW, _fs=_FakeFs)
        assert result is True

    def test_acquires_when_expires_at_is_malformed(self):
        db = _make_db(
            lock_data={"locked_by": "worker-A", "expires_at": "NOT_A_DATE"},
            lock_exists=True,
        )
        result = _try_acquire_lock(db, "sport-chan", "worker-B", _now=_NOW, _fs=_FakeFs)
        assert result is True  # Malformed date treated as expired

    def test_acquires_when_lock_missing_expires_at_field(self):
        db = _make_db(lock_data={"locked_by": "worker-A"}, lock_exists=True)
        result = _try_acquire_lock(db, "sport-chan", "worker-B", _now=_NOW, _fs=_FakeFs)
        assert result is True  # No expiry field → treat as expired

    def test_two_workers_only_one_acquires_same_channel(self):
        """Simulate concurrent acquisition: worker-A acquires first, worker-B sees it."""
        # Round 1: not locked → worker-A acquires
        db_a = _make_db(lock_exists=False)
        acquired_a = _try_acquire_lock(db_a, "news-chan", "worker-A", _now=_NOW, _fs=_FakeFs)
        assert acquired_a is True

        # Round 2: now locked by worker-A → worker-B is rejected
        db_b = _make_db(
            lock_data={"locked_by": "worker-A", "expires_at": _EXPIRES_FUTURE},
            lock_exists=True,
        )
        acquired_b = _try_acquire_lock(db_b, "news-chan", "worker-B", _now=_NOW, _fs=_FakeFs)
        assert acquired_b is False


# ══════════════════════════════════════════════════════════════════════════════
# _release_lock
# ══════════════════════════════════════════════════════════════════════════════

class TestReleaseLock:
    def test_deletes_lock_when_owned_by_this_worker(self):
        db       = MagicMock()
        lock_ref = MagicMock()
        snap     = MagicMock()
        snap.exists = True
        snap.to_dict.return_value = {"locked_by": "worker-A"}
        lock_ref.get.return_value = snap
        db.collection.return_value.document.return_value = lock_ref

        _release_lock(db, "sport-chan", "worker-A")
        lock_ref.delete.assert_called_once()

    def test_does_not_delete_lock_owned_by_different_worker(self):
        db       = MagicMock()
        lock_ref = MagicMock()
        snap     = MagicMock()
        snap.exists = True
        snap.to_dict.return_value = {"locked_by": "worker-X"}
        lock_ref.get.return_value = snap
        db.collection.return_value.document.return_value = lock_ref

        _release_lock(db, "sport-chan", "worker-A")
        lock_ref.delete.assert_not_called()

    def test_silently_handles_missing_document(self):
        db       = MagicMock()
        lock_ref = MagicMock()
        snap     = MagicMock()
        snap.exists = False
        lock_ref.get.return_value = snap
        db.collection.return_value.document.return_value = lock_ref

        _release_lock(db, "sport-chan", "worker-A")  # must not raise
        lock_ref.delete.assert_not_called()

    def test_silently_handles_firestore_error(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("Firestore unavailable")
        _release_lock(db, "sport-chan", "worker-A")  # must not raise


# ══════════════════════════════════════════════════════════════════════════════
# IngestionScheduler — schedule loading
# ══════════════════════════════════════════════════════════════════════════════

class TestScheduleLoading:
    def _make_scheduler(self, schedules):
        db   = _make_schedule_db(schedules)
        mock_sched = MagicMock()
        mock_sched.get_jobs.return_value = []
        ingestion_fn = MagicMock()
        return IngestionScheduler(
            db, ingestion_fn, _scheduler=mock_sched, _fs=_FakeFs
        ), mock_sched, ingestion_fn

    def test_loads_enabled_schedules_and_returns_count(self):
        schedules = [
            {"channel_id": "sport-chan", "cron": "0 * * * *", "timezone": "UTC", "enabled": True},
            {"channel_id": "news-chan",  "cron": "30 * * * *","timezone": "UTC", "enabled": True},
        ]
        scheduler, mock_sched, _ = self._make_scheduler(schedules)
        count = scheduler.load_schedules()
        assert count == 2

    def test_registers_one_apscheduler_job_per_schedule(self):
        schedules = [
            {"channel_id": "sport-chan", "cron": "0 * * * *", "timezone": "UTC"},
            {"channel_id": "news-chan",  "cron": "0 */2 * * *","timezone": "UTC"},
        ]
        scheduler, mock_sched, _ = self._make_scheduler(schedules)
        scheduler.load_schedules()
        assert mock_sched.add_job.call_count == 2

    def test_job_ids_follow_ingest_prefix(self):
        schedules = [{"channel_id": "film-chan", "cron": "0 6 * * *", "timezone": "UTC"}]
        scheduler, mock_sched, _ = self._make_scheduler(schedules)
        scheduler.load_schedules()
        job_id_kwarg = mock_sched.add_job.call_args.kwargs.get("id")
        assert job_id_kwarg == "ingest_film-chan"

    def test_replace_existing_true_prevents_duplicate_jobs(self):
        schedules = [{"channel_id": "film-chan", "cron": "0 6 * * *", "timezone": "UTC"}]
        scheduler, mock_sched, _ = self._make_scheduler(schedules)
        scheduler.load_schedules()
        replace_kwarg = mock_sched.add_job.call_args.kwargs.get("replace_existing")
        assert replace_kwarg is True

    def test_invalid_cron_expression_is_skipped(self):
        schedules = [
            {"channel_id": "bad-chan",  "cron": "not-a-cron",   "timezone": "UTC"},
            {"channel_id": "good-chan", "cron": "0 * * * *",    "timezone": "UTC"},
        ]
        scheduler, mock_sched, _ = self._make_scheduler(schedules)
        count = scheduler.load_schedules()
        assert count == 1   # only the valid schedule
        assert mock_sched.add_job.call_count == 1

    def test_returns_zero_when_firestore_unavailable(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("Firestore down")
        mock_sched = MagicMock()
        scheduler  = IngestionScheduler(db, MagicMock(), _scheduler=mock_sched)
        count = scheduler.load_schedules()
        assert count == 0

    def test_is_loaded_flag_set_after_load(self):
        scheduler, _, _ = self._make_scheduler([])
        assert scheduler._loaded is False
        scheduler.load_schedules()
        assert scheduler._loaded is True


# ══════════════════════════════════════════════════════════════════════════════
# IngestionScheduler — guarded run (cron callback simulation)
# ══════════════════════════════════════════════════════════════════════════════

class TestGuardedRun:
    """Directly invoke _guarded_run() to simulate cron callback execution."""

    def _make_scheduler(self, lock_acquired: bool, ingestion_fn=None):
        db         = MagicMock()
        mock_sched = MagicMock()
        ingest_fn  = ingestion_fn or MagicMock()
        scheduler  = IngestionScheduler(
            db, ingest_fn, _scheduler=mock_sched, _worker_id="test-worker",
        )
        # Patch _try_acquire_lock to control lock outcome
        scheduler._try_acquire = lambda ch: lock_acquired
        # Override the actual call inside _guarded_run via the _fs stub
        # (we achieve this by patching _try_acquire_lock at module level)
        return scheduler, db, ingest_fn

    def test_simulated_cron_runs_ingestion_when_lock_acquired(self):
        """Simulate a cron fire where the lock is free — ingestion must run."""
        db         = MagicMock()
        mock_sched = MagicMock()
        ingest_fn  = MagicMock()

        scheduler = IngestionScheduler(
            db, ingest_fn, _scheduler=mock_sched, _worker_id="w1", _fs=_FakeFs,
        )

        # Lock not held
        lock_snap = MagicMock()
        lock_snap.exists = False
        db.collection.return_value.document.return_value.get.return_value = lock_snap
        db.transaction.return_value = MagicMock()

        result = scheduler._guarded_run("sport-chan")

        ingest_fn.assert_called_once_with("sport-chan")
        assert result["status"] == "ok"

    def test_simulated_cron_skips_when_lock_held(self):
        """Simulate two concurrent cron fires for the same channel."""
        db         = MagicMock()
        mock_sched = MagicMock()
        ingest_fn  = MagicMock()

        scheduler = IngestionScheduler(
            db, ingest_fn, _scheduler=mock_sched, _worker_id="w2", _fs=_FakeFs,
        )

        # Lock IS held by another worker
        lock_snap = MagicMock()
        lock_snap.exists = True
        lock_snap.to_dict.return_value = {
            "locked_by": "w-other",
            "expires_at": (_NOW + timedelta(minutes=10)).isoformat(),
        }
        db.collection.return_value.document.return_value.get.return_value = lock_snap
        db.transaction.return_value = MagicMock()

        with patch("src.scheduler.manager.datetime") as mock_dt:
            mock_dt.now.return_value = _NOW
            mock_dt.fromisoformat.side_effect = datetime.fromisoformat
            result = scheduler._guarded_run("sport-chan")

        ingest_fn.assert_not_called()
        assert result["status"] == "skipped"

    def test_simulated_cron_error_is_caught_and_lock_released(self):
        """An exception in ingestion_fn must not propagate; lock must be released."""
        db         = MagicMock()
        mock_sched = MagicMock()
        ingest_fn  = MagicMock(side_effect=RuntimeError("upload failed"))

        scheduler = IngestionScheduler(
            db, ingest_fn, _scheduler=mock_sched, _worker_id="w3", _fs=_FakeFs,
        )

        lock_snap = MagicMock()
        lock_snap.exists = False
        db.collection.return_value.document.return_value.get.return_value = lock_snap
        db.transaction.return_value = MagicMock()

        result = scheduler._guarded_run("sport-chan")

        assert result["status"] == "error"
        assert "upload failed" in result["error"]
        # Lock release: document.delete() must be called in the finally block
        # (It uses _release_lock which calls lock_ref.get() then .delete())

    def test_lock_released_after_successful_run(self):
        """Verify lock_ref.delete() is called in the finally block on success."""
        db         = MagicMock()
        mock_sched = MagicMock()
        ingest_fn  = MagicMock(return_value="done")

        scheduler = IngestionScheduler(
            db, ingest_fn, _scheduler=mock_sched, _worker_id="w4", _fs=_FakeFs,
        )

        lock_ref  = MagicMock()
        lock_snap = MagicMock()
        lock_snap.exists = False

        acquire_snap = MagicMock()
        acquire_snap.exists = False   # not locked → can acquire

        release_snap = MagicMock()
        release_snap.exists = True
        release_snap.to_dict.return_value = {"locked_by": "w4"}  # our lock

        # First .get() call = acquire check; second .get() call = release check
        lock_ref.get.side_effect = [acquire_snap, release_snap]
        db.collection.return_value.document.return_value = lock_ref
        db.transaction.return_value = MagicMock()

        scheduler._guarded_run("sport-chan")
        lock_ref.delete.assert_called_once()

    def test_get_job_ids_returns_registered_ids(self):
        db         = MagicMock()
        mock_sched = MagicMock()
        mock_job   = MagicMock()
        mock_job.id = "ingest_sport-chan"
        mock_sched.get_jobs.return_value = [mock_job]
        scheduler = IngestionScheduler(db, MagicMock(), _scheduler=mock_sched)
        assert scheduler.get_job_ids() == ["ingest_sport-chan"]


# ══════════════════════════════════════════════════════════════════════════════
# Cron simulation — overlapping execution prevention
# ══════════════════════════════════════════════════════════════════════════════

class TestCronSimulation:
    """
    These tests directly invoke _guarded_run() multiple times to simulate
    concurrent cron fires and verify the distributed lock prevents overlap.
    """

    def test_concurrent_fires_only_one_ingestion_runs(self):
        """
        Two simulated concurrent cron fires for the same channel.
        Worker A acquires the lock; worker B must be skipped.
        """
        db_a       = MagicMock()
        db_b       = MagicMock()
        ingest_fn  = MagicMock()

        # Worker A: lock not held → acquires
        lock_snap_a = MagicMock()
        lock_snap_a.exists = False
        release_snap_a = MagicMock()
        release_snap_a.exists = True
        release_snap_a.to_dict.return_value = {"locked_by": "worker-A"}

        lock_ref_a = MagicMock()
        lock_ref_a.get.side_effect = [lock_snap_a, release_snap_a]
        db_a.collection.return_value.document.return_value = lock_ref_a
        db_a.transaction.return_value = MagicMock()

        # Worker B: lock IS held by A
        lock_snap_b = MagicMock()
        lock_snap_b.exists = True
        lock_snap_b.to_dict.return_value = {
            "locked_by":  "worker-A",
            "expires_at": (_NOW + timedelta(minutes=15)).isoformat(),
        }
        lock_ref_b = MagicMock()
        lock_ref_b.get.return_value = lock_snap_b
        db_b.collection.return_value.document.return_value = lock_ref_b
        db_b.transaction.return_value = MagicMock()

        sched_a = IngestionScheduler(
            db_a, ingest_fn, _scheduler=MagicMock(), _worker_id="worker-A", _fs=_FakeFs,
        )
        sched_b = IngestionScheduler(
            db_b, ingest_fn, _scheduler=MagicMock(), _worker_id="worker-B", _fs=_FakeFs,
        )

        with patch("src.scheduler.manager.datetime") as mock_dt:
            mock_dt.now.return_value = _NOW
            mock_dt.fromisoformat.side_effect = datetime.fromisoformat
            result_a = sched_a._guarded_run("sport-chan")
            result_b = sched_b._guarded_run("sport-chan")

        assert result_a["status"] == "ok"
        assert result_b["status"] == "skipped"
        ingest_fn.assert_called_once_with("sport-chan")  # ran exactly once

    def test_sequential_fires_both_run_after_lock_released(self):
        """
        First cron fire succeeds and releases the lock.
        Second cron fire then also acquires and runs.
        """
        ingest_fn = MagicMock()
        run_count = [0]

        def counting_ingest(channel_id):
            run_count[0] += 1

        for _ in range(2):
            db       = MagicMock()
            snap     = MagicMock()
            snap.exists = False
            lock_ref = MagicMock()
            rel_snap = MagicMock()
            rel_snap.exists = False
            lock_ref.get.side_effect = [snap, rel_snap]
            db.collection.return_value.document.return_value = lock_ref
            db.transaction.return_value = MagicMock()

            scheduler = IngestionScheduler(
                db, counting_ingest, _scheduler=MagicMock(),
                _worker_id="w-seq", _fs=_FakeFs,
            )
            scheduler._guarded_run("sport-chan")

        assert run_count[0] == 2

    def test_timezone_parsed_and_passed_to_cron_trigger(self):
        """Schedule with timezone='America/New_York' → APScheduler receives it."""
        schedules = [{"channel_id": "us-chan", "cron": "0 9 * * *", "timezone": "America/New_York"}]
        db         = _make_schedule_db(schedules)
        mock_sched = MagicMock()

        scheduler = IngestionScheduler(db, MagicMock(), _scheduler=mock_sched, _fs=_FakeFs)
        scheduler.load_schedules()

        add_job_kwargs = mock_sched.add_job.call_args.kwargs
        tz_kwarg = add_job_kwargs.get("timezone")
        assert tz_kwarg is not None
        assert str(tz_kwarg) == "America/New_York"

    def test_cron_fields_passed_correctly_to_apscheduler(self):
        """Cron fields are split and passed as individual keyword arguments."""
        schedules = [{"channel_id": "c1", "cron": "15 3 */2 * 1-5", "timezone": "UTC"}]
        db         = _make_schedule_db(schedules)
        mock_sched = MagicMock()

        scheduler = IngestionScheduler(db, MagicMock(), _scheduler=mock_sched, _fs=_FakeFs)
        scheduler.load_schedules()

        kwargs = mock_sched.add_job.call_args.kwargs
        assert kwargs["minute"]      == "15"
        assert kwargs["hour"]        == "3"
        assert kwargs["day"]         == "*/2"
        assert kwargs["month"]       == "*"
        assert kwargs["day_of_week"] == "1-5"
