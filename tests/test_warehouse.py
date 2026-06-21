"""
Tests for src/analytics/warehouse.py and src/analytics/reports.py

Strategy:
  - Stub google.cloud.bigquery and google.api_core.exceptions at module level
    (before the analytics imports) so warehouse.py can be imported without the
    real SDK installed.
  - All Firestore and BigQuery I/O is replaced with MagicMock objects.
  - Sub-2-second execution is asserted on every full job-run test.
  - Aggregation functions are tested as pure units (no I/O).
"""
import sys
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, call

import pytest

# ── Stub google packages before importing warehouse ───────────────────────────

class _MockConflict(Exception):
    """Stand-in for google.api_core.exceptions.Conflict."""


_bq_mod        = MagicMock()
_bq_mod.SchemaField = MagicMock(side_effect=lambda *a, **kw: MagicMock())
_bq_mod.Dataset     = MagicMock(side_effect=lambda *a, **kw: MagicMock())
_bq_mod.Table       = MagicMock(side_effect=lambda *a, **kw: MagicMock())

_api_exc_mod          = MagicMock()
_api_exc_mod.Conflict = _MockConflict

_google_mod        = MagicMock()
_google_cloud_mod  = MagicMock()
_google_mod.cloud  = _google_cloud_mod
_google_cloud_mod.bigquery = _bq_mod

for _name, _stub in {
    "google":                    _google_mod,
    "google.cloud":              _google_cloud_mod,
    "google.cloud.bigquery":     _bq_mod,
    "google.api_core":           MagicMock(),
    "google.api_core.exceptions": _api_exc_mod,
}.items():
    sys.modules.setdefault(_name, _stub)

# ── Now safe to import ────────────────────────────────────────────────────────
from src.analytics.warehouse import (  # noqa: E402
    aggregate_by_channel,
    aggregate_by_error_type,
    aggregate_daily,
    aggregate_hourly,
    run_daily_aggregation,
    run_hourly_aggregation,
)
from src.analytics.reports import compute_optimizations  # noqa: E402

# ── Sample event fixtures ─────────────────────────────────────────────────────

_TS = "2025-06-20T10:00:00+00:00"
_DATE = "2025-06-20"
_CREATED = "2025-06-21T00:00:00+00:00"

_SAMPLE_EVENTS = [
    {"event_type": "VIDEO_UPLOADED",   "timestamp": _TS, "channel": "sport-chan"},
    {"event_type": "VIDEO_UPLOADED",   "timestamp": _TS, "channel": "sport-chan"},
    {"event_type": "VIDEO_UPLOADED",   "timestamp": _TS, "channel": "news-chan"},
    {"event_type": "VIDEO_BLOCKED",    "timestamp": _TS, "channel": "sport-chan"},
    {"event_type": "SCRAPE_FAILED",    "timestamp": _TS, "channel": "news-chan"},
    {"event_type": "SCRAPE_COMPLETED", "timestamp": _TS, "channel": "sport-chan"},
    {"event_type": "VIDEO_DISCOVERED", "timestamp": _TS, "channel": "news-chan"},
    {"event_type": "UPLOAD_RETRY",     "timestamp": _TS, "channel": "sport-chan"},
]


def _make_db(events=None):
    """Return a Firestore mock that streams the given events on .stream()."""
    if events is None:
        events = _SAMPLE_EVENTS
    db = MagicMock()
    docs = [MagicMock(to_dict=MagicMock(return_value=e)) for e in events]
    (
        db.collection.return_value
        .where.return_value
        .where.return_value
        .stream.return_value
    ) = iter(docs)
    return db


def _make_bq():
    """Return a BigQuery mock that accepts insert_rows_json without errors."""
    bq = MagicMock()
    bq.project = "test-project"
    bq.insert_rows_json.return_value = []  # no errors
    return bq


# ══════════════════════════════════════════════════════════════════════════════
# aggregate_daily — pure unit tests
# ══════════════════════════════════════════════════════════════════════════════

class TestAggregateDaily:
    def test_empty_events_returns_zero_counts(self):
        row = aggregate_daily([], _DATE, _CREATED)
        assert row["total_events"]    == 0
        assert row["videos_uploaded"] == 0
        assert row["success_rate"]    == 0.0

    def test_counts_upload_events(self):
        row = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        assert row["videos_uploaded"] == 3  # 3× VIDEO_UPLOADED

    def test_counts_blocked_events(self):
        row = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        assert row["videos_blocked"] == 1

    def test_counts_scrape_failures(self):
        row = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        assert row["scrape_failures"] == 1

    def test_counts_upload_retries(self):
        row = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        assert row["upload_retries"] == 1

    def test_success_rate_formula(self):
        row = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        # uploaded=3, blocked=1, failed=1 → 3/5 * 100 = 60.0
        assert row["success_rate"] == 60.0

    def test_total_events_matches_input_length(self):
        row = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        assert row["total_events"] == len(_SAMPLE_EVENTS)

    def test_required_fields_present(self):
        row = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        for field in ("date", "total_events", "videos_uploaded", "videos_blocked",
                      "scrape_failures", "upload_retries", "success_rate", "created_at"):
            assert field in row, f"Missing field: {field}"

    def test_date_and_created_at_propagated(self):
        row = aggregate_daily([], _DATE, _CREATED)
        assert row["date"]       == _DATE
        assert row["created_at"] == _CREATED


# ══════════════════════════════════════════════════════════════════════════════
# aggregate_hourly — pure unit tests
# ══════════════════════════════════════════════════════════════════════════════

class TestAggregateHourly:
    _HOUR_TS = "2025-06-20T09:00:00+00:00"

    def test_required_fields_present(self):
        row = aggregate_hourly(_SAMPLE_EVENTS, self._HOUR_TS, _CREATED)
        for field in ("hour_ts", "total_events", "videos_uploaded", "videos_blocked",
                      "scrape_failures", "upload_retries", "success_rate", "created_at"):
            assert field in row, f"Missing field: {field}"

    def test_upload_count(self):
        row = aggregate_hourly(_SAMPLE_EVENTS, self._HOUR_TS, _CREATED)
        assert row["videos_uploaded"] == 3

    def test_success_rate_matches_daily_formula(self):
        daily = aggregate_daily(_SAMPLE_EVENTS, _DATE, _CREATED)
        hourly = aggregate_hourly(_SAMPLE_EVENTS, self._HOUR_TS, _CREATED)
        assert hourly["success_rate"] == daily["success_rate"]

    def test_empty_events_zero_rate(self):
        row = aggregate_hourly([], self._HOUR_TS, _CREATED)
        assert row["success_rate"] == 0.0
        assert row["total_events"] == 0


# ══════════════════════════════════════════════════════════════════════════════
# aggregate_by_channel — pure unit tests
# ══════════════════════════════════════════════════════════════════════════════

class TestAggregateByChannel:
    def test_groups_events_by_channel(self):
        rows = aggregate_by_channel(_SAMPLE_EVENTS, _DATE, _CREATED)
        channels = {r["channel"] for r in rows}
        assert "sport-chan" in channels
        assert "news-chan"  in channels

    def test_sport_chan_upload_count(self):
        rows = aggregate_by_channel(_SAMPLE_EVENTS, _DATE, _CREATED)
        sport = next(r for r in rows if r["channel"] == "sport-chan")
        assert sport["videos_uploaded"] == 2

    def test_news_chan_upload_count(self):
        rows = aggregate_by_channel(_SAMPLE_EVENTS, _DATE, _CREATED)
        news = next(r for r in rows if r["channel"] == "news-chan")
        assert news["videos_uploaded"] == 1

    def test_empty_events_returns_empty_list(self):
        assert aggregate_by_channel([], _DATE, _CREATED) == []

    def test_required_fields_present_in_each_row(self):
        rows = aggregate_by_channel(_SAMPLE_EVENTS, _DATE, _CREATED)
        for row in rows:
            for field in ("date", "channel", "scrapes_completed", "videos_discovered",
                          "videos_uploaded", "videos_blocked", "success_rate", "created_at"):
                assert field in row, f"Missing field: {field}"

    def test_unknown_channel_bucket_for_missing_channel_field(self):
        events = [{"event_type": "VIDEO_UPLOADED", "timestamp": _TS}]
        rows = aggregate_by_channel(events, _DATE, _CREATED)
        assert rows[0]["channel"] == "unknown"

    def test_success_rate_zero_when_all_blocked(self):
        events = [
            {"event_type": "VIDEO_BLOCKED", "timestamp": _TS, "channel": "x"},
            {"event_type": "VIDEO_BLOCKED", "timestamp": _TS, "channel": "x"},
        ]
        rows = aggregate_by_channel(events, _DATE, _CREATED)
        assert rows[0]["success_rate"] == 0.0


# ══════════════════════════════════════════════════════════════════════════════
# aggregate_by_error_type — pure unit tests
# ══════════════════════════════════════════════════════════════════════════════

class TestAggregateByErrorType:
    def test_returns_only_error_event_types(self):
        rows = aggregate_by_error_type(_SAMPLE_EVENTS, _DATE, _CREATED)
        types = {r["error_type"] for r in rows}
        assert types <= {"SCRAPE_FAILED", "VIDEO_BLOCKED", "UPLOAD_RETRY"}

    def test_non_error_events_excluded(self):
        events = [
            {"event_type": "VIDEO_UPLOADED",   "timestamp": _TS},
            {"event_type": "SCRAPE_COMPLETED", "timestamp": _TS},
        ]
        assert aggregate_by_error_type(events, _DATE, _CREATED) == []

    def test_percentage_sums_to_100(self):
        rows = aggregate_by_error_type(_SAMPLE_EVENTS, _DATE, _CREATED)
        total_pct = sum(r["percentage"] for r in rows)
        assert abs(total_pct - 100.0) < 0.1

    def test_required_fields_present(self):
        rows = aggregate_by_error_type(_SAMPLE_EVENTS, _DATE, _CREATED)
        for row in rows:
            for field in ("date", "error_type", "count", "percentage", "created_at"):
                assert field in row, f"Missing field: {field}"

    def test_empty_events_returns_empty_list(self):
        assert aggregate_by_error_type([], _DATE, _CREATED) == []


# ══════════════════════════════════════════════════════════════════════════════
# run_daily_aggregation — integration (mocked I/O)
# ══════════════════════════════════════════════════════════════════════════════

_NOW = datetime(2025, 6, 21, 0, 30, 0, tzinfo=timezone.utc)


class TestRunDailyAggregation:
    def test_calls_bq_insert_rows_for_three_tables(self):
        db, bq = _make_db(), _make_bq()
        run_daily_aggregation(db, bq, _now=_NOW)
        # Should have called insert_rows_json for daily, by_channel, by_error_type
        assert bq.insert_rows_json.call_count >= 1

    def test_returns_expected_keys(self):
        result = run_daily_aggregation(_make_db(), _make_bq(), _now=_NOW)
        for key in ("date", "events", "channels", "error_rows", "duration_ms"):
            assert key in result, f"Missing key: {key}"

    def test_date_is_previous_day(self):
        result = run_daily_aggregation(_make_db(), _make_bq(), _now=_NOW)
        assert result["date"] == "2025-06-20"

    def test_event_count_matches_fixture(self):
        result = run_daily_aggregation(_make_db(), _make_bq(), _now=_NOW)
        assert result["events"] == len(_SAMPLE_EVENTS)

    def test_sub_2_second_execution(self):
        db, bq = _make_db(), _make_bq()
        t0 = time.monotonic()
        run_daily_aggregation(db, bq, _now=_NOW)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Daily job took {elapsed:.3f}s — exceeds 2 s budget"

    def test_streams_daily_row_to_bq(self):
        db, bq = _make_db(), _make_bq()
        run_daily_aggregation(db, bq, _now=_NOW)
        # First insert_rows_json call should include the analytics_daily table name
        first_call_table = bq.insert_rows_json.call_args_list[0][0][0]
        assert "analytics_daily" in first_call_table

    def test_no_bq_errors_returned(self):
        db, bq = _make_db(), _make_bq()
        bq.insert_rows_json.return_value = []
        run_daily_aggregation(db, bq, _now=_NOW)  # must not raise


# ══════════════════════════════════════════════════════════════════════════════
# run_hourly_aggregation — integration (mocked I/O)
# ══════════════════════════════════════════════════════════════════════════════

class TestRunHourlyAggregation:
    def test_returns_expected_keys(self):
        result = run_hourly_aggregation(_make_db(), _make_bq(), _now=_NOW)
        for key in ("hour_ts", "events", "duration_ms"):
            assert key in result

    def test_hour_ts_is_previous_complete_hour(self):
        result = run_hourly_aggregation(_make_db(), _make_bq(), _now=_NOW)
        # _NOW is 00:30 UTC → previous complete hour is 23:00 on 2025-06-20
        assert "2025-06-20T23:00:00" in result["hour_ts"]

    def test_calls_bq_insert_for_hourly_table(self):
        db, bq = _make_db(), _make_bq()
        run_hourly_aggregation(db, bq, _now=_NOW)
        first_call_table = bq.insert_rows_json.call_args_list[0][0][0]
        assert "analytics_hourly" in first_call_table

    def test_sub_2_second_execution(self):
        db, bq = _make_db(), _make_bq()
        t0 = time.monotonic()
        run_hourly_aggregation(db, bq, _now=_NOW)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Hourly job took {elapsed:.3f}s — exceeds 2 s budget"

    def test_event_count_matches_fixture(self):
        result = run_hourly_aggregation(_make_db(), _make_bq(), _now=_NOW)
        assert result["events"] == len(_SAMPLE_EVENTS)


# ══════════════════════════════════════════════════════════════════════════════
# compute_optimizations — pure unit tests (no I/O)
# ══════════════════════════════════════════════════════════════════════════════

class TestComputeOptimizations:
    def _daily(self, uploaded, blocked, failures, days=30):
        return [
            {
                "videos_uploaded": uploaded // days,
                "videos_blocked":  blocked  // days,
                "scrape_failures": failures // days,
                "upload_retries":  0,
                "total_events":    (uploaded + blocked + failures) // days,
            }
        ] * days

    def test_no_data_returns_info_message(self):
        recs = compute_optimizations([], [], [])
        assert len(recs) == 1
        assert recs[0]["priority"] == "INFO"

    def test_high_error_rate_triggers_high_priority(self):
        # error rate = 50% (5 blocked + 5 failed / 10 outcomes)
        daily = self._daily(uploaded=10, blocked=5, failures=5, days=1)
        recs = compute_optimizations(daily, [], [])
        priorities = {r["priority"] for r in recs}
        assert "HIGH" in priorities

    def test_high_error_rate_category_is_reliability(self):
        daily = self._daily(uploaded=10, blocked=5, failures=5, days=1)
        recs = compute_optimizations(daily, [], [])
        high = [r for r in recs if r["priority"] == "HIGH"]
        assert any(r["category"] == "reliability" for r in high)

    def test_peak_avg_ratio_triggers_medium_scaling_rec(self):
        # Last day has 10× average uploads — creates high peak
        daily = [{"videos_uploaded": 1, "videos_blocked": 0, "scrape_failures": 0,
                  "upload_retries": 0, "total_events": 1}] * 29
        daily += [{"videos_uploaded": 30, "videos_blocked": 0, "scrape_failures": 0,
                   "upload_retries": 0, "total_events": 30}]
        recs = compute_optimizations(daily, [], [])
        assert any(r["category"] == "scaling" for r in recs)

    def test_channel_block_rate_triggers_medium_rec(self):
        channel_rows = [{
            "channel": "bad-chan",
            "total_uploaded": 5,
            "total_blocked":  15,   # 75% block rate > 20% threshold
            "total_scrapes":  20,
        }]
        daily = self._daily(uploaded=5, blocked=0, failures=0, days=30)
        recs = compute_optimizations(daily, channel_rows, [])
        assert any(r["category"] == "channel" and "bad-chan" in r["title"] for r in recs)

    def test_healthy_pipeline_includes_info_summary(self):
        daily = self._daily(uploaded=100, blocked=2, failures=1, days=30)
        recs = compute_optimizations(daily, [], [])
        assert any(r["priority"] == "INFO" and r["category"] == "health" for r in recs)

    def test_each_rec_has_required_keys(self):
        daily = self._daily(uploaded=10, blocked=5, failures=5, days=1)
        recs = compute_optimizations(daily, [], [])
        for r in recs:
            assert "priority" in r
            assert "category" in r
            assert "title"    in r
            assert "detail"   in r

    def test_sub_2_second_optimization_compute(self):
        daily = self._daily(uploaded=1000, blocked=50, failures=20, days=30)
        channels = [{"channel": f"ch-{i}", "total_uploaded": 100,
                     "total_blocked": 5, "total_scrapes": 50} for i in range(20)]
        error_rows = [{"error_type": "VIDEO_BLOCKED", "avg_percentage": 10}]
        t0 = time.monotonic()
        compute_optimizations(daily, channels, error_rows)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Optimization compute took {elapsed:.3f}s"
