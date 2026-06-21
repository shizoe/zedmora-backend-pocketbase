"""
Integration tests for the retry / dead-letter pipeline and the FastAPI health API.

Verification matrix:
  [HealthAPI]   FastAPI /health endpoint boots and returns HTTP 200
  [HealthAPI]   Response is formed in < 500 ms when connectivity checks are instant
  [HealthAPI]   Response body contains all required schema keys
  [HealthAPI]   Connectivity failures propagate correctly to the response status
  [DeadLetter]  A video that exhausts all retry attempts is written to `failed_videos`
  [DeadLetter]  Dead-letter document key equals the video_id
  [DeadLetter]  Dead-letter payload contains required fields
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

# ── Stub packages absent from the test environment ────────────────────────────
# `dailymotion` is not on PyPI; `firebase_admin` may not be installed locally.
# Both are top-level imports in orchestrator.py so they must be stubbed BEFORE
# any import that triggers orchestrator module execution.
_fb_mock = MagicMock()
_fb_mock.credentials.Certificate = MagicMock(return_value=MagicMock())
_fb_mock.firestore.SERVER_TIMESTAMP = "<<SERVER_TIMESTAMP>>"
_fb_mock.firestore.client = MagicMock(return_value=MagicMock())
for _mod, _stub in {
    "dailymotion": MagicMock(),
    "firebase_admin": _fb_mock,
    "firebase_admin.credentials": _fb_mock.credentials,
    "firebase_admin.firestore": _fb_mock.firestore,
}.items():
    sys.modules.setdefault(_mod, _stub)

# ── Ensure env vars are present before any module-level _require() calls ──────
for _k in (
    "FIREBASE_CREDENTIALS_PATH",
    "DM_API_KEY",
    "DM_API_SECRET",
    "DM_USERNAME",
    "DM_PASSWORD",
):
    os.environ.setdefault(_k, "test_placeholder")

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from fastapi.testclient import TestClient

from src.orchestrator.api.health import (
    _derive_status,
    _scrape_timestamps,
    _state_lock,
    app,
    record_scrape,
)
from src.orchestrator.retry_policy import (
    FailedVideoError,
    BlockedVideoError,
    send_to_dead_letter,
)


# ── Shared helpers ─────────────────────────────────────────────────────────────

def _clear_scrape_state() -> None:
    with _state_lock:
        _scrape_timestamps.clear()


def _mock_firebase_modules() -> dict:
    mock_fs = MagicMock()
    mock_fs.SERVER_TIMESTAMP = "<<SERVER_TIMESTAMP>>"
    return {
        "firebase_admin": MagicMock(),
        "firebase_admin.firestore": mock_fs,
    }


def _make_health_client() -> TestClient:
    return TestClient(app, raise_server_exceptions=True)


# ═══════════════════════════════════════════════════════════════════════════════
# FastAPI Health Endpoint
# ═══════════════════════════════════════════════════════════════════════════════

class TestHealthBoot:
    """FastAPI application boots and responds to /health."""

    def setup_method(self):
        _clear_scrape_state()

    def teardown_method(self):
        _clear_scrape_state()

    def test_health_returns_200(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            resp = _make_health_client().get("/health")
        assert resp.status_code == 200

    def test_health_response_has_required_keys(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            body = _make_health_client().get("/health").json()

        assert "status" in body
        assert "last_successful_scrape_per_channel" in body
        assert "connectivity" in body
        assert "firestore" in body["connectivity"]
        assert "dailymotion_api" in body["connectivity"]

    def test_health_content_type_is_json(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            resp = _make_health_client().get("/health")
        assert "application/json" in resp.headers["content-type"]

    def test_both_checks_ok_yields_healthy(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            body = _make_health_client().get("/health").json()

        assert body["status"] == "healthy"
        assert body["connectivity"]["firestore"] == "OK"
        assert body["connectivity"]["dailymotion_api"] == "OK"

    def test_firestore_fail_yields_degraded(self):
        with (
            patch(
                "src.orchestrator.api.health._firestore_ping",
                side_effect=RuntimeError("db unreachable"),
            ),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            body = _make_health_client().get("/health").json()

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
            body = _make_health_client().get("/health").json()

        assert body["status"] == "degraded"
        assert body["connectivity"]["dailymotion_api"] == "FAIL"

    def test_both_fail_yields_unhealthy(self):
        with (
            patch(
                "src.orchestrator.api.health._firestore_ping",
                side_effect=RuntimeError("down"),
            ),
            patch(
                "src.orchestrator.api.health._dailymotion_ping",
                side_effect=ConnectionError("down"),
            ),
        ):
            body = _make_health_client().get("/health").json()

        assert body["status"] == "unhealthy"


class TestHealthResponseTime:
    """Health endpoint must respond within 500 ms when checks are instant."""

    def setup_method(self):
        _clear_scrape_state()

    def teardown_method(self):
        _clear_scrape_state()

    def test_response_within_500ms(self):
        with (
            patch("src.orchestrator.api.health._firestore_ping", return_value=None),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = _make_health_client()
            t0 = time.perf_counter()
            resp = client.get("/health")
            elapsed = time.perf_counter() - t0

        assert resp.status_code == 200
        assert elapsed < 0.500, (
            f"Health response took {elapsed:.3f} s — must be < 0.500 s"
        )

    def test_response_within_500ms_on_degraded(self):
        with (
            patch(
                "src.orchestrator.api.health._firestore_ping",
                side_effect=RuntimeError("down"),
            ),
            patch("src.orchestrator.api.health._dailymotion_ping", return_value=None),
        ):
            client = _make_health_client()
            t0 = time.perf_counter()
            resp = client.get("/health")
            elapsed = time.perf_counter() - t0

        assert elapsed < 0.500, (
            f"Degraded health response took {elapsed:.3f} s — must be < 0.500 s"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# Dead-letter routing
# ═══════════════════════════════════════════════════════════════════════════════

class TestDeadLetterRouting:
    """
    Failed videos (all retries exhausted) must be routed to the `failed_videos`
    Firestore collection.
    """

    def _make_db_mock(self):
        mock_db = MagicMock()
        mock_col = MagicMock()
        mock_doc = MagicMock()
        mock_db.collection.return_value = mock_col
        mock_col.document.return_value = mock_doc
        return mock_db, mock_col, mock_doc

    def test_send_to_dead_letter_targets_failed_videos_collection(self):
        db, col, doc = self._make_db_mock()
        entry = {"id": "vid-1", "title": "Test", "url": "https://example.com/vid"}

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(db, "vid-1", entry, "network timeout")

        db.collection.assert_called_once_with("failed_videos")

    def test_send_to_dead_letter_uses_video_id_as_document_key(self):
        db, col, doc = self._make_db_mock()

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(db, "vid-abc", {}, "error")

        col.document.assert_called_once_with("vid-abc")

    def test_send_to_dead_letter_payload_contains_required_fields(self):
        db, col, doc = self._make_db_mock()
        entry = {
            "id": "vid-2",
            "title": "  Trimmed Title  ",
            "url": "https://www.dailymotion.com/video/vid-2",
        }

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(db, "vid-2", entry, "upload failed", retry_count=3)

        payload = doc.set.call_args[0][0]
        assert payload["video_id"] == "vid-2"
        assert payload["title"] == "Trimmed Title"
        assert payload["source_url"] == "https://www.dailymotion.com/video/vid-2"
        assert payload["retry_count"] == 3
        assert "error" in payload
        assert "failed_at" in payload

    def test_send_to_dead_letter_error_truncated_to_4000_chars(self):
        db, col, doc = self._make_db_mock()

        with patch.dict("sys.modules", _mock_firebase_modules()):
            send_to_dead_letter(db, "vid-trunc", {}, "x" * 9000)

        payload = doc.set.call_args[0][0]
        assert len(payload["error"]) <= 4000

    def test_process_video_routes_failed_upload_to_dead_letter(self):
        """
        When _attempt_upload raises FailedVideoError after all retries,
        process_video must call send_to_dead_letter with the correct arguments.
        """
        from src.orchestrator.orchestrator import process_video

        mock_db = MagicMock()
        mock_client = MagicMock()
        entry = {
            "id": "vid-fail",
            "url": "https://www.dailymotion.com/video/vid-fail",
            "title": "Failing Video",
            "description": "",
        }

        with (
            patch("src.orchestrator.orchestrator.is_completed", return_value=False),
            patch("src.orchestrator.orchestrator.set_ledger_status"),
            patch(
                "src.orchestrator.orchestrator._attempt_upload",
                side_effect=FailedVideoError("network error"),
            ),
            patch("src.orchestrator.orchestrator.send_to_dead_letter") as mock_dead_letter,
            patch("src.orchestrator.orchestrator.emit_event"),
        ):
            process_video(mock_db, mock_client, entry)

        mock_dead_letter.assert_called_once()
        args, kwargs = mock_dead_letter.call_args
        assert args[0] is mock_db          # db
        assert args[1] == "vid-fail"       # video_id
        assert args[2] is entry            # entry dict

    def test_process_video_does_not_dead_letter_blocked_videos(self):
        """
        BlockedVideoError (copyright block) must NOT write to dead-letter;
        only the ledger status is updated to BLOCKED.
        """
        from src.orchestrator.orchestrator import process_video

        mock_db = MagicMock()
        mock_client = MagicMock()
        entry = {
            "id": "vid-blocked",
            "url": "https://www.dailymotion.com/video/vid-blocked",
            "title": "Blocked Video",
            "description": "",
        }

        with (
            patch("src.orchestrator.orchestrator.is_completed", return_value=False),
            patch("src.orchestrator.orchestrator.set_ledger_status") as mock_set,
            patch(
                "src.orchestrator.orchestrator._attempt_upload",
                side_effect=BlockedVideoError("dmca"),
            ),
            patch("src.orchestrator.orchestrator.send_to_dead_letter") as mock_dead_letter,
            patch("src.orchestrator.orchestrator.emit_event"),
        ):
            process_video(mock_db, mock_client, entry)

        mock_dead_letter.assert_not_called()
        # BLOCKED status must be written to the ledger
        status_calls = [c.args[2] for c in mock_set.call_args_list]
        assert "BLOCKED" in status_calls
