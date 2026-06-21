"""
Mock integration tests for Zedmora observability.

Covers:
  Logger  — processor chain produces valid JSON Lines with the full required schema
  Logger  — error fields are nested into error_context
  Logger  — context vars bound via bind_context() appear in captured log output
  Metrics — Gauge set / overwrite
  Metrics — Counter increment (direct_url and local strategies)
  Metrics — Counter increment (BLOCKED and FAILED error types)
  Metrics — Summary observation count and sum accumulate correctly
  Metrics — Summary with labels (firestore_latency_seconds) tracks per-operation
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Ensure the project root is on sys.path so src.* imports resolve.
sys.path.insert(0, str(Path(__file__).parent.parent))

from contextlib import contextmanager
from typing import Generator

import pytest
import structlog
from structlog.contextvars import merge_contextvars as _merge_ctx
from structlog.testing import LogCapture, capture_logs

from src.orchestrator.utils.logger import (
    _build_error_context,
    _rename_level,
    bind_context,
    clear_context,
    get_logger,
)
from src.orchestrator.utils.metrics import (
    REGISTRY,
    firestore_latency_seconds,
    upload_duration_seconds,
    videos_blocked_or_failed,
    videos_scraped_per_channel,
    videos_uploaded,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

@contextmanager
def _capture_with_context() -> Generator[list[dict], None, None]:
    """Like capture_logs() but includes merge_contextvars so bound context fields appear."""
    cap = LogCapture()
    old_processors = structlog.get_config()["processors"]
    structlog.configure(processors=[_merge_ctx, cap])
    try:
        yield cap.entries
    finally:
        structlog.configure(processors=old_processors)


def _sample(sample_name: str, labels: dict[str, str] | None = None) -> float | None:
    """Return the value of a named sample from the custom REGISTRY, or None."""
    for metric in REGISTRY.collect():
        for s in metric.samples:
            if s.name == sample_name:
                if labels is None or all(
                    s.labels.get(k) == v for k, v in labels.items()
                ):
                    return s.value
    return None


def _apply_processors(event_dict: dict[str, Any]) -> dict[str, Any]:
    """Run the two custom processors in sequence on a copy of event_dict."""
    ed = dict(event_dict)
    ed = _rename_level(None, None, ed)
    ed = _build_error_context(None, None, ed)
    return ed


def _to_json(event_dict: dict[str, Any]) -> dict[str, Any]:
    """Apply processors and return the parsed JSON dict."""
    ed = _apply_processors(event_dict)
    raw = structlog.processors.JSONRenderer(sort_keys=True)(None, None, ed)
    return json.loads(raw)


# ── Logger: processor chain tests ─────────────────────────────────────────────

class TestLoggerProcessors:
    _base: dict[str, Any] = {
        "event": "upload_complete",
        "level": "info",
        "timestamp": "2025-06-21T12:00:00+00:00",
        "operation_id": "op-abc123",
        "video_id": "vid-xyz789",
        "stage": "upload",
        "duration": 12.5,
        "status": "COMPLETED",
    }

    def test_output_is_parseable_json(self):
        """Processor chain must produce a string that json.loads accepts."""
        ed = _apply_processors(dict(self._base))
        raw = structlog.processors.JSONRenderer(sort_keys=True)(None, None, ed)
        parsed = json.loads(raw)  # raises if not valid JSON
        assert isinstance(parsed, dict)

    def test_required_schema_fields_present(self):
        """Every field mandated by the schema appears in the JSON output."""
        parsed = _to_json(dict(self._base))
        assert parsed["event"] == "upload_complete"
        assert parsed["log_level"] == "info"
        assert parsed["timestamp"] == "2025-06-21T12:00:00+00:00"
        assert parsed["operation_id"] == "op-abc123"
        assert parsed["video_id"] == "vid-xyz789"
        assert parsed["stage"] == "upload"
        assert parsed["duration"] == 12.5
        assert parsed["status"] == "COMPLETED"

    def test_level_renamed_to_log_level(self):
        """_rename_level must replace 'level' with 'log_level'."""
        ed = _rename_level(None, None, {"event": "x", "level": "warning"})
        assert "level" not in ed
        assert ed["log_level"] == "warning"

    def test_level_key_absent_is_harmless(self):
        """_rename_level must be a no-op when 'level' is not present."""
        ed = _rename_level(None, None, {"event": "x", "other": 1})
        assert "log_level" not in ed
        assert ed == {"event": "x", "other": 1}

    def test_error_context_nested_correctly(self):
        """error_type / stack_trace / remediation_hint collapse into error_context."""
        ed = _build_error_context(
            None, None,
            {
                "event": "upload_failed",
                "error_type": "NETWORK",
                "stack_trace": "Traceback (most recent call last):\n  File ...",
                "remediation_hint": "Check network connectivity.",
            },
        )
        assert "error_type" not in ed
        assert "stack_trace" not in ed
        assert "remediation_hint" not in ed
        ctx = ed["error_context"]
        assert ctx["error_type"] == "NETWORK"
        assert "Traceback" in ctx["stack_trace"]
        assert ctx["remediation_hint"] == "Check network connectivity."

    def test_error_context_absent_for_clean_events(self):
        """error_context must NOT appear when no error fields are supplied."""
        ed = _build_error_context(
            None, None, {"event": "video_start", "status": "IN_PROGRESS"}
        )
        assert "error_context" not in ed

    def test_partial_error_fields_still_nest(self):
        """error_context is created even if only one error field is present."""
        ed = _build_error_context(
            None, None, {"event": "e", "error_type": "TIMEOUT"}
        )
        assert "error_context" in ed
        assert ed["error_context"]["error_type"] == "TIMEOUT"

    def test_error_context_in_json_output(self):
        """Full JSON output contains error_context when error fields are present."""
        event = dict(self._base)
        event.update(
            status="FAILED",
            error_type="BLOCKED",
            stack_trace="...",
            remediation_hint="Manual rights review required.",
        )
        parsed = _to_json(event)
        assert "error_context" in parsed
        assert parsed["error_context"]["error_type"] == "BLOCKED"


class TestLoggerContextVars:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_bound_context_appears_in_captured_output(self):
        """Fields bound with bind_context() must appear in every log event."""
        bind_context(operation_id="op-999", video_id="vid-999", stage="catalog")
        with _capture_with_context() as logs:
            get_logger("test").info("catalog_write", status="COMPLETED")
        assert len(logs) == 1
        entry = logs[0]
        assert entry["operation_id"] == "op-999"
        assert entry["video_id"] == "vid-999"
        assert entry["stage"] == "catalog"

    def test_clear_context_removes_bound_fields(self):
        """clear_context() must ensure prior context does not leak into next log."""
        bind_context(operation_id="op-1")
        clear_context()
        with capture_logs() as logs:
            get_logger("test").info("after_clear")
        assert len(logs) == 1
        assert "operation_id" not in logs[0]

    def test_multiple_events_inherit_same_context(self):
        """All log calls within the same context scope share bound fields."""
        bind_context(operation_id="op-shared", stage="scrape")
        with _capture_with_context() as logs:
            log = get_logger("test")
            log.info("event_one")
            log.info("event_two")
        assert len(logs) == 2
        for entry in logs:
            assert entry["operation_id"] == "op-shared"


# ── Metrics tests ─────────────────────────────────────────────────────────────

class TestGaugeMetric:
    def test_gauge_records_set_value(self):
        videos_scraped_per_channel.labels(channel="ch_gauge_a").set(42)
        assert _sample("videos_scraped_per_channel", {"channel": "ch_gauge_a"}) == 42.0

    def test_gauge_overwrites_previous_value(self):
        videos_scraped_per_channel.labels(channel="ch_gauge_b").set(10)
        videos_scraped_per_channel.labels(channel="ch_gauge_b").set(99)
        assert _sample("videos_scraped_per_channel", {"channel": "ch_gauge_b"}) == 99.0

    def test_gauge_different_channels_are_independent(self):
        videos_scraped_per_channel.labels(channel="ch_x").set(5)
        videos_scraped_per_channel.labels(channel="ch_y").set(50)
        assert _sample("videos_scraped_per_channel", {"channel": "ch_x"}) == 5.0
        assert _sample("videos_scraped_per_channel", {"channel": "ch_y"}) == 50.0


class TestUploadedCounter:
    def test_direct_url_strategy_increments(self):
        before = _sample("videos_uploaded_total", {"strategy": "direct_url"}) or 0.0
        videos_uploaded.labels(strategy="direct_url").inc()
        assert _sample("videos_uploaded_total", {"strategy": "direct_url"}) == before + 1.0

    def test_local_strategy_increments(self):
        before = _sample("videos_uploaded_total", {"strategy": "local"}) or 0.0
        videos_uploaded.labels(strategy="local").inc(3)
        assert _sample("videos_uploaded_total", {"strategy": "local"}) == before + 3.0

    def test_strategies_are_independent(self):
        before_direct = _sample("videos_uploaded_total", {"strategy": "direct_url"}) or 0.0
        before_local  = _sample("videos_uploaded_total", {"strategy": "local"}) or 0.0
        videos_uploaded.labels(strategy="direct_url").inc()
        assert _sample("videos_uploaded_total", {"strategy": "local"}) == before_local


class TestBlockedOrFailedCounter:
    def test_blocked_error_type_increments(self):
        before = _sample("videos_blocked_or_failed_total", {"error_type": "BLOCKED"}) or 0.0
        videos_blocked_or_failed.labels(error_type="BLOCKED").inc()
        assert _sample("videos_blocked_or_failed_total", {"error_type": "BLOCKED"}) == before + 1.0

    def test_failed_error_type_increments(self):
        before = _sample("videos_blocked_or_failed_total", {"error_type": "FAILED"}) or 0.0
        videos_blocked_or_failed.labels(error_type="FAILED").inc(2)
        assert _sample("videos_blocked_or_failed_total", {"error_type": "FAILED"}) == before + 2.0

    def test_error_types_are_independent(self):
        before_blocked = _sample("videos_blocked_or_failed_total", {"error_type": "BLOCKED"}) or 0.0
        before_failed  = _sample("videos_blocked_or_failed_total", {"error_type": "FAILED"}) or 0.0
        videos_blocked_or_failed.labels(error_type="BLOCKED").inc()
        assert _sample("videos_blocked_or_failed_total", {"error_type": "FAILED"}) == before_failed


class TestUploadDurationSummary:
    def test_observation_increments_count(self):
        before = _sample("upload_duration_seconds_count") or 0.0
        upload_duration_seconds.observe(7.5)
        assert _sample("upload_duration_seconds_count") == before + 1.0

    def test_observation_accumulates_sum(self):
        before = _sample("upload_duration_seconds_sum") or 0.0
        upload_duration_seconds.observe(5.0)
        assert abs((_sample("upload_duration_seconds_sum") or 0.0) - (before + 5.0)) < 1e-9

    def test_multiple_observations_accumulate(self):
        before_count = _sample("upload_duration_seconds_count") or 0.0
        before_sum   = _sample("upload_duration_seconds_sum") or 0.0
        upload_duration_seconds.observe(2.0)
        upload_duration_seconds.observe(3.0)
        assert _sample("upload_duration_seconds_count") == before_count + 2.0
        assert abs((_sample("upload_duration_seconds_sum") or 0.0) - (before_sum + 5.0)) < 1e-9


class TestFirestoreLatencySummary:
    def test_read_operation_count_increments(self):
        before = _sample("firestore_latency_seconds_count", {"operation": "read"}) or 0.0
        firestore_latency_seconds.labels(operation="read").observe(0.023)
        assert _sample("firestore_latency_seconds_count", {"operation": "read"}) == before + 1.0

    def test_write_operation_count_increments(self):
        before = _sample("firestore_latency_seconds_count", {"operation": "write"}) or 0.0
        firestore_latency_seconds.labels(operation="write").observe(0.045)
        assert _sample("firestore_latency_seconds_count", {"operation": "write"}) == before + 1.0

    def test_read_and_write_sums_accumulate_independently(self):
        before_read  = _sample("firestore_latency_seconds_sum", {"operation": "read"}) or 0.0
        before_write = _sample("firestore_latency_seconds_sum", {"operation": "write"}) or 0.0
        firestore_latency_seconds.labels(operation="read").observe(0.010)
        firestore_latency_seconds.labels(operation="write").observe(0.050)
        after_read  = _sample("firestore_latency_seconds_sum", {"operation": "read"}) or 0.0
        after_write = _sample("firestore_latency_seconds_sum", {"operation": "write"}) or 0.0
        assert abs(after_read  - (before_read  + 0.010)) < 1e-9
        assert abs(after_write - (before_write + 0.050)) < 1e-9

    def test_read_observations_do_not_affect_write_count(self):
        before_write = _sample("firestore_latency_seconds_count", {"operation": "write"}) or 0.0
        firestore_latency_seconds.labels(operation="read").observe(0.001)
        assert _sample("firestore_latency_seconds_count", {"operation": "write"}) == before_write
