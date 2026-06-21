"""
Isolated tests for the activity-event stream and the alert evaluation engine.

Scope:
  [Events]  emit_event writes the correct fields to the Firestore mock
  [Events]  Payload is < 1 KB (field truncation rules are enforced)
  [Events]  All 12 EventType members exist in the enum
  [Events]  prune_activity_log deletes the oldest batch when the cap is met
  [Events]  module-level emit() is a no-op when configure() has not been called

  [Alerts]  ERROR_RATE condition triggers when failure rate > 10 %
  [Alerts]  ERROR_RATE condition does NOT trigger when failure rate ≤ 10 %
  [Alerts]  ERROR_RATE condition is silent when activity_log is empty
  [Alerts]  PIPELINE_STALLED triggers when zero uploads in 2-hour window
  [Alerts]  PIPELINE_STALLED does NOT trigger when uploads exist
  [Alerts]  FIRESTORE_QUOTA triggers when estimated ops/min > threshold
  [Alerts]  DM_RATE_LIMIT triggers when daily upload count ≥ 90 % of limit
  [Alerts]  DEAD_LETTER_OVERFLOW triggers when failed_videos count > 50
  [Alerts]  DEAD_LETTER_OVERFLOW does NOT trigger when count ≤ 50
  [Alerts]  Slack webhook receives {"text": message}
  [Alerts]  Discord webhook receives {"content": message}
  [Alerts]  Webhook delivery failure does NOT raise (scheduler keeps running)
  [Alerts]  Disabled rules are skipped
  [Alerts]  Unknown condition name is skipped without raising
  [Alerts]  evaluate_all_alerts survives Firestore load failure gracefully

Time-freezing is implemented by injecting an explicit `_now` parameter into
all alert check functions rather than patching datetime globally.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from src.orchestrator.utils.events import (
    CAP,
    COLLECTION,
    PRUNE_BATCH,
    EventType,
    emit,
    emit_event,
    prune_activity_log,
)
from src.orchestrator.services.alerts import (
    AlertCondition,
    _check_dead_letter_overflow,
    _check_dm_rate_limit,
    _check_error_rate,
    _check_firestore_quota,
    _check_pipeline_stalled,
    _dispatch_webhook,
    _fire_alert,
    evaluate_all_alerts,
)

# ── Fixed "now" used across all time-window tests ─────────────────────────────
_NOW = datetime(2025, 6, 21, 12, 0, 0, tzinfo=timezone.utc)


# ── Firestore mock helpers ─────────────────────────────────────────────────────

def _make_firebase_modules() -> dict:
    mock_fs = MagicMock()
    mock_fs.SERVER_TIMESTAMP = "<<SERVER_TIMESTAMP>>"
    mock_fb = MagicMock()
    mock_fb.firestore = mock_fs  # so `from firebase_admin import firestore` returns mock_fs
    return {
        "firebase_admin": mock_fb,
        "firebase_admin.firestore": mock_fs,
    }


def _event_doc(event_type: str, minutes_ago: int = 30) -> MagicMock:
    """Return a Firestore document mock for an activity_log event."""
    doc = MagicMock()
    ts = (_NOW - timedelta(minutes=minutes_ago)).isoformat()
    doc.to_dict.return_value = {"event_type": event_type, "timestamp": ts}
    return doc


def _stream_returning(docs: list) -> MagicMock:
    """
    Returns a fresh callable that yields a new iterator over `docs` each call.
    Assign to `.stream` attribute to allow multiple .stream() calls in a test.
    """
    m = MagicMock(side_effect=lambda: iter(docs))
    return m


def _make_query_db(events: list) -> MagicMock:
    """Build a db mock whose activity_log query chain returns `events`."""
    db = MagicMock()
    db.collection.return_value.where.return_value.stream = _stream_returning(events)
    return db


# ═══════════════════════════════════════════════════════════════════════════════
# EventType catalogue
# ═══════════════════════════════════════════════════════════════════════════════

class TestEventTypeCatalogue:
    REQUIRED_EVENTS = {
        "SCRAPE_STARTED", "SCRAPE_COMPLETED", "SCRAPE_FAILED",
        "VIDEO_DISCOVERED", "VIDEO_SKIPPED", "VIDEO_PROCESSING",
        "VIDEO_UPLOADED", "VIDEO_BLOCKED",
        "UPLOAD_VIA_DIRECT_URL", "UPLOAD_VIA_LOCAL", "UPLOAD_RETRY",
        "CATALOG_CARD_WRITTEN",
    }

    def test_all_12_event_types_exist(self):
        actual = {e.value for e in EventType}
        missing = self.REQUIRED_EVENTS - actual
        assert not missing, f"Missing EventType members: {missing}"

    def test_event_type_count_is_12(self):
        assert len(EventType) == 12

    def test_event_type_values_are_uppercase_strings(self):
        for e in EventType:
            assert e.value == e.value.upper()
            assert isinstance(e.value, str)


# ═══════════════════════════════════════════════════════════════════════════════
# emit_event
# ═══════════════════════════════════════════════════════════════════════════════

class TestEmitEvent:
    def test_emit_event_writes_to_activity_log_collection(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.VIDEO_UPLOADED, video_id="vid-1")
        db.collection.assert_called_with(COLLECTION)

    def test_emit_event_payload_contains_event_type(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.SCRAPE_STARTED, channel="ch1")
        payload = db.collection.return_value.add.call_args[0][0]
        assert payload["event_type"] == "SCRAPE_STARTED"

    def test_emit_event_payload_contains_timestamp(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.VIDEO_PROCESSING, video_id="v")
        payload = db.collection.return_value.add.call_args[0][0]
        assert "timestamp" in payload
        # Verify ISO-8601 parseable
        datetime.fromisoformat(payload["timestamp"])

    def test_emit_event_payload_contains_server_ts(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.CATALOG_CARD_WRITTEN)
        payload = db.collection.return_value.add.call_args[0][0]
        assert "server_ts" in payload

    def test_emit_event_video_id_included_when_provided(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.VIDEO_UPLOADED, video_id="vid-99")
        payload = db.collection.return_value.add.call_args[0][0]
        assert payload["video_id"] == "vid-99"

    def test_emit_event_video_id_truncated_to_128_chars(self):
        db = MagicMock()
        long_id = "x" * 300
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.VIDEO_UPLOADED, video_id=long_id)
        payload = db.collection.return_value.add.call_args[0][0]
        assert len(payload["video_id"]) == 128

    def test_emit_event_channel_truncated_to_64_chars(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.SCRAPE_STARTED, channel="c" * 200)
        payload = db.collection.return_value.add.call_args[0][0]
        assert len(payload["channel"]) == 64

    def test_emit_event_extra_values_truncated_to_100_chars(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(db, EventType.SCRAPE_FAILED, extra={"error": "e" * 500})
        payload = db.collection.return_value.add.call_args[0][0]
        assert len(payload["extra"]["error"]) == 100

    def test_emit_event_extra_capped_at_5_keys(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(
                db,
                EventType.VIDEO_DISCOVERED,
                extra={str(i): "v" for i in range(10)},
            )
        payload = db.collection.return_value.add.call_args[0][0]
        assert len(payload["extra"]) <= 5

    def test_emit_event_payload_under_1kb(self):
        db = MagicMock()
        with patch.dict("sys.modules", _make_firebase_modules()):
            emit_event(
                db,
                EventType.VIDEO_UPLOADED,
                video_id="a" * 128,
                channel="b" * 64,
                operation_id="c" * 64,
                extra={str(i): "v" * 100 for i in range(5)},
            )
        payload = db.collection.return_value.add.call_args[0][0]
        size = len(json.dumps(payload).encode("utf-8"))
        assert size < 1024, f"Payload is {size} bytes — must be < 1 KB"

    def test_deferred_emit_is_noop_before_configure(self):
        """emit() without configure() must not raise and must not write to Firestore."""
        import src.orchestrator.utils.events as events_mod
        original = events_mod._active_db
        events_mod._active_db = None
        try:
            emit(EventType.VIDEO_UPLOADED)  # should be silent no-op
        finally:
            events_mod._active_db = original


# ═══════════════════════════════════════════════════════════════════════════════
# prune_activity_log
# ═══════════════════════════════════════════════════════════════════════════════

class TestPruneActivityLog:
    def _make_fake_doc(self, ts: str) -> MagicMock:
        doc = MagicMock()
        doc.to_dict.return_value = {"timestamp": ts}
        return doc

    def test_prune_deletes_oldest_batch_when_cap_exceeded(self):
        db = MagicMock()
        # Return CAP + PRUNE_BATCH docs (simulates full collection)
        fake_docs = [self._make_fake_doc(f"2025-01-{i:02d}T00:00:00") for i in range(1, 31)]
        total_docs = [self._make_fake_doc(f"2025-01-{i:02d}T00:00:00") for i in range(1, CAP + PRUNE_BATCH + 1)]

        # .limit(CAP + PRUNE_BATCH).stream() returns > CAP docs → pruning triggered
        db.collection.return_value.limit.return_value.stream.return_value = iter(
            [self._make_fake_doc(f"ts{i}") for i in range(CAP + PRUNE_BATCH)]
        )
        mock_batch = MagicMock()
        db.batch.return_value = mock_batch

        result = prune_activity_log(db)

        assert result == PRUNE_BATCH
        assert mock_batch.commit.called

    def test_prune_skips_deletion_when_under_cap(self):
        db = MagicMock()
        db.collection.return_value.limit.return_value.stream.return_value = iter(
            [self._make_fake_doc(f"ts{i}") for i in range(CAP - 1)]
        )
        mock_batch = MagicMock()
        db.batch.return_value = mock_batch

        result = prune_activity_log(db)

        assert result == 0
        mock_batch.commit.assert_not_called()

    def test_prune_returns_zero_on_firestore_error(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("connection error")
        result = prune_activity_log(db)
        assert result == 0


# ═══════════════════════════════════════════════════════════════════════════════
# Alert: ERROR_RATE
# ═══════════════════════════════════════════════════════════════════════════════

class TestErrorRateAlert:
    def _rule(self, threshold=0.10):
        return {"id": "r1", "threshold": threshold}

    def test_triggers_when_failure_rate_exceeds_threshold(self):
        # 1 uploaded, 9 blocked/failed → 90 % failure rate
        events = (
            [_event_doc("VIDEO_UPLOADED")] * 1 +
            [_event_doc("VIDEO_BLOCKED")] * 5 +
            [_event_doc("SCRAPE_FAILED")] * 4
        )
        db = _make_query_db(events)

        triggered, msg = _check_error_rate(db, self._rule(0.10), _NOW)

        assert triggered
        assert "90.0%" in msg or "threshold" in msg.lower()

    def test_does_not_trigger_when_failure_rate_at_threshold(self):
        # Exactly 10 % failure (1 of 10) — boundary: not strictly greater than
        events = (
            [_event_doc("VIDEO_UPLOADED")] * 9 +
            [_event_doc("VIDEO_BLOCKED")] * 1
        )
        db = _make_query_db(events)

        triggered, _ = _check_error_rate(db, self._rule(0.10), _NOW)

        assert not triggered

    def test_does_not_trigger_when_failure_rate_below_threshold(self):
        events = (
            [_event_doc("VIDEO_UPLOADED")] * 95 +
            [_event_doc("VIDEO_BLOCKED")] * 5
        )
        db = _make_query_db(events)

        triggered, _ = _check_error_rate(db, self._rule(0.10), _NOW)

        assert not triggered

    def test_silent_when_no_events_in_window(self):
        db = _make_query_db([])

        triggered, msg = _check_error_rate(db, self._rule(), _NOW)

        assert not triggered
        assert msg == ""

    def test_message_contains_error_and_success_counts(self):
        events = (
            [_event_doc("VIDEO_UPLOADED")] * 3 +
            [_event_doc("VIDEO_BLOCKED")] * 7
        )
        db = _make_query_db(events)

        _, msg = _check_error_rate(db, self._rule(0.10), _NOW)

        assert "7" in msg   # failure count
        assert "3" in msg   # success count


# ═══════════════════════════════════════════════════════════════════════════════
# Alert: PIPELINE_STALLED
# ═══════════════════════════════════════════════════════════════════════════════

class TestPipelineStalledAlert:
    def _rule(self, stall_hours=2):
        return {"id": "r2", "stall_hours": stall_hours}

    def test_triggers_when_no_uploads_in_window(self):
        # Only non-upload events in the window
        events = [_event_doc("SCRAPE_STARTED"), _event_doc("VIDEO_PROCESSING")]
        db = _make_query_db(events)

        triggered, msg = _check_pipeline_stalled(db, self._rule(), _NOW)

        assert triggered
        assert "stalled" in msg.lower() or "zero" in msg.lower()

    def test_triggers_when_activity_log_empty(self):
        db = _make_query_db([])

        triggered, _ = _check_pipeline_stalled(db, self._rule(), _NOW)

        assert triggered

    def test_does_not_trigger_when_uploads_exist(self):
        events = [_event_doc("VIDEO_UPLOADED"), _event_doc("VIDEO_UPLOADED")]
        db = _make_query_db(events)

        triggered, _ = _check_pipeline_stalled(db, self._rule(), _NOW)

        assert not triggered

    def test_message_contains_stall_hours(self):
        db = _make_query_db([])

        _, msg = _check_pipeline_stalled(db, self._rule(stall_hours=4), _NOW)

        assert "4" in msg


# ═══════════════════════════════════════════════════════════════════════════════
# Alert: FIRESTORE_QUOTA
# ═══════════════════════════════════════════════════════════════════════════════

class TestFirestoreQuotaAlert:
    def _rule(self, threshold=1000):
        return {"id": "r3", "threshold": threshold}

    def test_triggers_when_estimated_ops_exceed_threshold(self):
        # 300 events × 4 ops/event = 1200 ops > 1000 threshold
        events = [_event_doc("VIDEO_PROCESSING", minutes_ago=0)] * 300
        db = _make_query_db(events)

        triggered, msg = _check_firestore_quota(db, self._rule(1000), _NOW)

        assert triggered
        assert "1200" in msg

    def test_does_not_trigger_when_ops_below_threshold(self):
        # 50 events × 4 = 200 ops < 1000
        events = [_event_doc("VIDEO_PROCESSING", minutes_ago=0)] * 50
        db = _make_query_db(events)

        triggered, _ = _check_firestore_quota(db, self._rule(1000), _NOW)

        assert not triggered


# ═══════════════════════════════════════════════════════════════════════════════
# Alert: DM_RATE_LIMIT
# ═══════════════════════════════════════════════════════════════════════════════

class TestDMRateLimitAlert:
    def _rule(self, daily_limit=1000, threshold_pct=0.90):
        return {"id": "r4", "dm_daily_limit": daily_limit, "threshold": threshold_pct}

    def test_triggers_when_usage_at_threshold(self):
        # 900 uploads out of 1000 daily limit = 90 % ≥ 90 % threshold
        events = (
            [_event_doc("UPLOAD_VIA_DIRECT_URL", minutes_ago=60)] * 700 +
            [_event_doc("UPLOAD_VIA_LOCAL", minutes_ago=60)] * 200
        )
        db = _make_query_db(events)

        triggered, msg = _check_dm_rate_limit(db, self._rule(), _NOW)

        assert triggered
        assert "900/1000" in msg or "90.0%" in msg

    def test_triggers_when_usage_above_threshold(self):
        events = [_event_doc("UPLOAD_VIA_DIRECT_URL", minutes_ago=60)] * 950
        db = _make_query_db(events)

        triggered, _ = _check_dm_rate_limit(db, self._rule(), _NOW)

        assert triggered

    def test_does_not_trigger_when_usage_below_threshold(self):
        events = [_event_doc("UPLOAD_VIA_DIRECT_URL", minutes_ago=60)] * 500
        db = _make_query_db(events)

        triggered, _ = _check_dm_rate_limit(db, self._rule(), _NOW)

        assert not triggered


# ═══════════════════════════════════════════════════════════════════════════════
# Alert: DEAD_LETTER_OVERFLOW
# ═══════════════════════════════════════════════════════════════════════════════

class TestDeadLetterOverflowAlert:
    def _rule(self, threshold=50):
        return {"id": "r5", "threshold": threshold}

    def _make_failed_docs_db(self, count: int) -> MagicMock:
        db = MagicMock()
        docs = [MagicMock() for _ in range(count)]
        db.collection.return_value.limit.return_value.stream.return_value = iter(docs)
        return db

    def test_triggers_when_count_exceeds_threshold(self):
        db = self._make_failed_docs_db(count=51)

        triggered, msg = _check_dead_letter_overflow(db, self._rule(50), _NOW)

        assert triggered
        assert "51" in msg

    def test_does_not_trigger_when_count_equals_threshold(self):
        db = self._make_failed_docs_db(count=50)

        triggered, _ = _check_dead_letter_overflow(db, self._rule(50), _NOW)

        assert not triggered

    def test_does_not_trigger_when_count_below_threshold(self):
        db = self._make_failed_docs_db(count=10)

        triggered, _ = _check_dead_letter_overflow(db, self._rule(50), _NOW)

        assert not triggered

    def test_message_contains_threshold(self):
        db = self._make_failed_docs_db(count=75)

        _, msg = _check_dead_letter_overflow(db, self._rule(50), _NOW)

        assert "50" in msg


# ═══════════════════════════════════════════════════════════════════════════════
# Webhook dispatch
# ═══════════════════════════════════════════════════════════════════════════════

class TestWebhookDispatch:
    def test_slack_webhook_sends_text_payload(self):
        with patch("src.orchestrator.services.alerts.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            _dispatch_webhook("https://hooks.slack.com/test", "slack", "Alert!")

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        assert kwargs["json"] == {"text": "Alert!"}

    def test_discord_webhook_sends_content_payload(self):
        with patch("src.orchestrator.services.alerts.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            _dispatch_webhook("https://discord.com/api/webhooks/test", "discord", "Alert!")

        _, kwargs = mock_post.call_args
        assert kwargs["json"] == {"content": "Alert!"}

    def test_webhook_delivery_failure_does_not_raise(self):
        with patch(
            "src.orchestrator.services.alerts.requests.post",
            side_effect=ConnectionError("network unreachable"),
        ):
            _dispatch_webhook("https://hooks.example.com/bad", "slack", "Alert!")
        # Should complete without raising

    def test_fire_alert_calls_webhook_and_updates_firestore(self):
        db = MagicMock()
        rule = {
            "id": "r-fire",
            "webhook_url": "https://hooks.slack.com/fire",
            "webhook_type": "slack",
        }
        with patch("src.orchestrator.services.alerts.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            _fire_alert(db, rule, "Test alert", _NOW)

        mock_post.assert_called_once()
        db.collection.return_value.document.return_value.update.assert_called_once()
        update_payload = db.collection.return_value.document.return_value.update.call_args[0][0]
        assert "last_triggered" in update_payload
        assert "last_message" in update_payload

    def test_fire_alert_without_webhook_url_does_not_post(self):
        db = MagicMock()
        rule = {"id": "r-no-hook", "webhook_url": "", "webhook_type": "slack"}
        with patch("src.orchestrator.services.alerts.requests.post") as mock_post:
            _fire_alert(db, rule, "No webhook", _NOW)
        mock_post.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# evaluate_all_alerts orchestration
# ═══════════════════════════════════════════════════════════════════════════════

class TestEvaluateAllAlerts:
    def _make_rule_doc(self, rule_id: str, condition: str, **extra) -> MagicMock:
        doc = MagicMock()
        doc.id = rule_id
        doc.to_dict.return_value = {
            "condition": condition,
            "enabled": True,
            "webhook_url": "https://hooks.slack.com/test",
            "webhook_type": "slack",
            **extra,
        }
        return doc

    def test_disabled_rules_are_skipped(self):
        db = MagicMock()
        rule_doc = self._make_rule_doc("r1", "ERROR_RATE")
        rule_doc.to_dict.return_value["enabled"] = False
        db.collection.return_value.stream.return_value = iter([rule_doc])

        with patch("src.orchestrator.services.alerts._evaluate_rule") as mock_eval:
            evaluate_all_alerts(db, _now=_NOW)

        mock_eval.assert_not_called()

    def test_unknown_condition_is_skipped_without_raising(self):
        db = MagicMock()
        rule_doc = self._make_rule_doc("r2", "UNKNOWN_CONDITION")
        # activity_log and alert_rules collections must be distinguishable
        def _col_side(name):
            m = MagicMock()
            if name == "alert_rules":
                m.stream.return_value = iter([rule_doc])
            else:
                m.where.return_value.stream = _stream_returning([])
                m.limit.return_value.stream.return_value = iter([])
            return m
        db.collection.side_effect = _col_side

        evaluate_all_alerts(db, _now=_NOW)  # must not raise

    def test_firestore_load_failure_is_handled_gracefully(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("Firestore unavailable")

        evaluate_all_alerts(db, _now=_NOW)  # must not raise

    def test_dead_letter_overflow_fires_webhook_when_triggered(self):
        """Full integration: evaluate_all_alerts fires a webhook for DEAD_LETTER_OVERFLOW."""
        db = MagicMock()
        rule_doc = self._make_rule_doc("r3", "DEAD_LETTER_OVERFLOW", threshold=50)

        def _col_side(name):
            m = MagicMock()
            if name == "alert_rules":
                m.stream.return_value = iter([rule_doc])
            elif name == "failed_videos":
                docs = [MagicMock() for _ in range(51)]
                m.limit.return_value.stream.return_value = iter(docs)
            else:
                m.where.return_value.stream = _stream_returning([])
            return m

        db.collection.side_effect = _col_side

        with patch("src.orchestrator.services.alerts.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            evaluate_all_alerts(db, _now=_NOW)

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        assert "dead-letter" in kwargs["json"]["text"].lower() or "failed" in kwargs["json"]["text"].lower()

    def test_error_rate_fires_webhook_when_triggered(self):
        db = MagicMock()
        rule_doc = self._make_rule_doc("r4", "ERROR_RATE", threshold=0.10)

        # 9 blocked, 1 uploaded = 90% failure
        activity_events = (
            [_event_doc("VIDEO_BLOCKED")] * 9 +
            [_event_doc("VIDEO_UPLOADED")] * 1
        )

        def _col_side(name):
            m = MagicMock()
            if name == "alert_rules":
                m.stream.return_value = iter([rule_doc])
            elif name == "activity_log":
                m.where.return_value.stream = _stream_returning(activity_events)
            else:
                m.limit.return_value.stream.return_value = iter([])
            return m

        db.collection.side_effect = _col_side

        with patch("src.orchestrator.services.alerts.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            evaluate_all_alerts(db, _now=_NOW)

        mock_post.assert_called_once()

    def test_no_webhook_when_no_conditions_triggered(self):
        db = MagicMock()
        rule_doc = self._make_rule_doc("r5", "PIPELINE_STALLED", stall_hours=2)

        # Recent upload exists → condition not triggered
        activity_events = [_event_doc("VIDEO_UPLOADED", minutes_ago=30)]

        def _col_side(name):
            m = MagicMock()
            if name == "alert_rules":
                m.stream.return_value = iter([rule_doc])
            elif name == "activity_log":
                m.where.return_value.stream = _stream_returning(activity_events)
            else:
                m.limit.return_value.stream.return_value = iter([])
            return m

        db.collection.side_effect = _col_side

        with patch("src.orchestrator.services.alerts.requests.post") as mock_post:
            evaluate_all_alerts(db, _now=_NOW)

        mock_post.assert_not_called()
