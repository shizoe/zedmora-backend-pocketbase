"""
Integration tests for retry_policy and health API.

Covers:
  RetryPolicy  — BlockedVideoError is NOT retried
  RetryPolicy  — FailedVideoError retries up to MAX_ATTEMPTS with backoff
  RetryPolicy  — stop_after_delay terminates early within 30 s budget
  RetryPolicy  — send_to_dead_letter writes correct payload to Firestore mock
  HealthAPI    — _derive_status aggregation logic
  HealthAPI    — record_scrape stores ISO-8601 timestamp per channel
  HealthAPI    — GET /health returns correct schema (mocked connectivity)
  HealthAPI    — response is formed within the 500 ms budget (unit-level)
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from fastapi.testclient import TestClient

from src.orchestrator.retry_policy import (
    MAX_ATTEMPTS,
    MAX_TOTAL_SECONDS,
    BlockedVideoError,
    FailedVideoError,
    send_to_dead_letter,
    video_upload_retry,
)
from src.orchestrator.api.health import (
    _CHECK_TIMEOUT_SECONDS,
    _derive_status,
    _scrape_timestamps,
    _state_lock,
    app,
    record_scrape,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _clear_scrape_state() -> None:
    with _state_lock:
        _scrape_timestamps.clear()


# ═══════════════════════════════════════════════════════════════════════════════
# RetryPolicy tests
# ═══════════════════════════════════════════════════════════════════════════════

class TestBlockedVideoError:
    def test_blocked_error_is_not_retried(self):
        """BlockedVideoError must propagate immediately without any retry."""
        call_count = 0

        @video_upload_retry
        def _blocked_fn():
            nonlocal call_count
            call_count += 1
            raise BlockedVideoError("copyright block")

        with pytest.raises(BlockedVideoError, match="copyright block"):
            _blocked_fn()

        assert call_count == 1, "BlockedVideoError must not trigger retries"

    def test_blocked_error_message_preserved(self):
        """The original error message must not be swallowed by the decorator."""
        @video_upload_retry
        def _fn():
            raise BlockedVideoError("dmca takedown notice")

        with pytest.raises(BlockedVideoError) as exc_info:
            _fn()
        assert "dmca takedown notice" in str(exc_info.value)


class TestFailedVideoError:
    def test_failed_error_retries_up_to_max_attempts(self):
        """FailedVideoError must be retried exactly MAX_ATTEMPTS times total."""
        call_count = 0

        @video_upload_retry
        def _always_fails():
            nonlocal call_count
            call_count += 1
            raise FailedVideoError("transient network error")

        with pytest.raises(FailedVideoError):
            _always_fails()

        assert call_count == MAX_ATTEMPTS, (
            f"Expected {MAX_ATTEMPTS} total attempts; got {call_count}"
        )

    def test_succeeds_on_second_attempt(self):
        """Function succeeds on the second attempt after one FailedVideoError."""
        call_count = 0

        @video_upload_retry
        def _fails_once():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise FailedVideoError("first attempt fails")
            return {"id": "dm_abc", "private_id": "p_xyz"}

        result = _fails_once()
        assert result["id"] == "dm_abc"
        assert call_count == 2

    def test_reraises_failed_video_error_after_exhaustion(self):
        """After all retries, FailedVideoError is re-raised (not wrapped)."""
        @video_upload_retry
        def _fn():
            raise FailedVideoError("persistent failure")

        with pytest.raises(FailedVideoError):
            _fn()

    def test_succeeds_on_third_attempt(self):
        """Function is retried until the third attempt succeeds."""
        call_count = 0

        @video_upload_retry
        def _fails_twice():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise FailedVideoError(f"attempt {call_count} failed")
            return "ok"

        assert _fails_twice() == "ok"
        assert call_count == 3


class TestRetryConstants:
    def test_max_attempts_is_three(self):
        assert MAX_ATTEMPTS == 3

    def test_max_total_seconds_is_thirty(self):
        assert MAX_TOTAL_SECONDS == 30


def _mock_firebase_modules() -> dict:
    """Return a sys.modules patch dict that stubs firebase_admin.firestore."""
    mock_fs = MagicMock()
    mock_fs.SERVER_TIMESTAMP = "<<SERVER_TIMESTAMP>>"
    mock_fb = MagicMock()
    return {
        "firebase_admin": mock_fb,
        "firebase_admin.firestore": mock_fs,
    }


class TestDeadLetter:
    def test_send_to_dead_letter_writes_correct_fields(self):
        """send_to_dead_letter must write all required fields to Firestore mock."""
        mock_db = MagicMock()
        mock_collection = MagicMock()
        mock_doc = MagicMock()
        mock_db.collection.return_value = mock_collection
        mock_collection.document.return_value = mock_doc

        entry = {
            "id": "vid-999",
            "title": "Test Video",
            "url": "https://www.dailymotion.com/video/vid-999",
        }

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(mock_db, "vid-999", entry, "error text", retry_count=3)

        mock_db.collection.assert_called_once_with("failed_videos")
        mock_collection.document.assert_called_once_with("vid-999")
        payload = mock_doc.set.call_args[0][0]
        assert payload["video_id"] == "vid-999"
        assert payload["title"] == "Test Video"
        assert payload["source_url"] == "https://www.dailymotion.com/video/vid-999"
        assert payload["retry_count"] == 3
        assert "error" in payload

    def test_dead_letter_error_truncated_to_4000_chars(self):
        """Errors longer than 4000 chars must be truncated to avoid Firestore limits."""
        mock_db = MagicMock()
        mock_collection = MagicMock()
        mock_doc = MagicMock()
        mock_db.collection.return_value = mock_collection
        mock_collection.document.return_value = mock_doc

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(mock_db, "vid-trunc", {}, "x" * 8000, retry_count=3)

        payload = mock_doc.set.call_args[0][0]
        assert len(payload["error"]) <= 4000

    def test_dead_letter_uses_failed_videos_collection(self):
        """The dead-letter collection name must be `failed_videos`."""
        mock_db = MagicMock()
        mock_db.collection.return_value.document.return_value = MagicMock()

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(mock_db, "vid-col", {}, "err", retry_count=1)

        mock_db.collection.assert_called_once_with("failed_videos")

    def test_dead_letter_uses_video_id_as_document_key(self):
        """Document key in `failed_videos` must be the video_id for easy lookup."""
        mock_db = MagicMock()
        mock_col = MagicMock()
        mock_doc = MagicMock()
        mock_db.collection.return_value = mock_col
        mock_col.document.return_value = mock_doc

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(mock_db, "vid-key-test", {}, "err")

        mock_col.document.assert_called_once_with("vid-key-test")


# ═══════════════════════════════════════════════════════════════════════════════
# Health API tests
# ═══════════════════════════════════════════════════════════════════════════════

class TestDeriveStatus:
    def test_both_ok_is_healthy(self):
        assert _derive_status("OK", "OK") == "healthy"

    def test_one_fail_is_degraded(self):
        assert _derive_status("FAIL", "OK") == "degraded"
        assert _derive_status("OK", "FAIL") == "degraded"

    def test_both_fail_is_unhealthy(self):
        assert _derive_status("FAIL", "FAIL") == "unhealthy"


class TestRecordScrape:
    def setup_method(self):
        _clear_scrape_state()

    def teardown_method(self):
        _clear_scrape_state()

    def test_record_scrape_stores_iso_timestamp(self):
        record_scrape("channel_a")
        with _state_lock:
            ts = _scrape_timestamps.get("channel_a")
        assert ts is not None
        # Validate ISO-8601 format
        from datetime import datetime
        parsed = datetime.fromisoformat(ts)
        assert parsed.tzinfo is not None, "Timestamp must be timezone-aware"

    def test_record_scrape_updates_existing_channel(self):
        record_scrape("channel_b")
        with _state_lock:
            first = _scrape_timestamps["channel_b"]
        time.sleep(0.01)
        record_scrape("channel_b")
        with _state_lock:
            second = _scrape_timestamps["channel_b"]
        assert second >= first

    def test_record_scrape_tracks_multiple_channels_independently(self):
        record_scrape("ch_x")
        record_scrape("ch_y")
        with _state_lock:
            assert "ch_x" in _scrape_timestamps
            assert "ch_y" in _scrape_timestamps
            assert _scrape_timestamps["ch_x"] != "" and _scrape_timestamps["ch_y"] != ""


class TestHealthEndpoint:
    """Use FastAPI TestClient (ASGI) — no real network I/O."""

    def setup_method(self):
        _clear_scrape_state()

    def teardown_method(self):
        _clear_scrape_state()

    def _make_client(self):
        return TestClient(app, raise_server_exceptions=True)

    def test_health_endpoint_returns_200(self):
        with (
            patch(
                "src.orchestrator.api.health._firestore_ping",
                return_value=None,
            ),
            patch(
                "src.orchestrator.api.health._dailymotion_ping",
                return_value=None,
            ),
        ):
            client = self._make_client()
            resp = client.get("/health")
        assert resp.status_code == 200

    def test_health_response_schema(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = self._make_client()
            body = client.get("/health").json()

        assert "status" in body
        assert "last_successful_scrape_per_channel" in body
        assert "connectivity" in body
        assert "firestore" in body["connectivity"]
        assert "dailymotion_api" in body["connectivity"]

    def test_both_ok_yields_healthy(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = self._make_client()
            body = client.get("/health").json()

        assert body["status"] == "healthy"
        assert body["connectivity"]["firestore"] == "OK"
        assert body["connectivity"]["dailymotion_api"] == "OK"

    def test_firestore_fail_yields_degraded(self):
        with (
            patch(
                "src.orchestrator.api.health._firestore_ping",
                side_effect=RuntimeError("connection refused"),
            ),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = self._make_client()
            body = client.get("/health").json()

        assert body["status"] == "degraded"
        assert body["connectivity"]["firestore"] == "FAIL"
        assert body["connectivity"]["dailymotion_api"] == "OK"

    def test_dailymotion_fail_yields_degraded(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch(
                "src.orchestrator.api.health._dailymotion_ping",
                side_effect=ConnectionError("timeout"),
            ),
        ):
            client = self._make_client()
            body = client.get("/health").json()

        assert body["status"] == "degraded"
        assert body["connectivity"]["dailymotion_api"] == "FAIL"

    def test_both_fail_yields_unhealthy(self):
        with (
            patch(
                "src.orchestrator.api.health._firestore_ping",
                side_effect=RuntimeError("db down"),
            ),
            patch(
                "src.orchestrator.api.health._dailymotion_ping",
                side_effect=ConnectionError("api down"),
            ),
        ):
            client = self._make_client()
            body = client.get("/health").json()

        assert body["status"] == "unhealthy"
        assert body["connectivity"]["firestore"] == "FAIL"
        assert body["connectivity"]["dailymotion_api"] == "FAIL"

    def test_scrape_timestamps_appear_in_response(self):
        record_scrape("ch_test")
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = self._make_client()
            body = client.get("/health").json()

        scrapes = body["last_successful_scrape_per_channel"]
        assert "ch_test" in scrapes
        # Must be a valid ISO-8601 string
        from datetime import datetime
        datetime.fromisoformat(scrapes["ch_test"])

    def test_empty_scrape_map_when_no_scrapes_recorded(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = self._make_client()
            body = client.get("/health").json()

        assert body["last_successful_scrape_per_channel"] == {}

    def test_response_time_within_budget(self):
        """Health response must complete well under 500 ms when checks are instant."""
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = self._make_client()
            t0 = time.perf_counter()
            client.get("/health")
            elapsed = time.perf_counter() - t0

        assert elapsed < 0.500, f"Health response took {elapsed:.3f}s, must be <0.500s"
