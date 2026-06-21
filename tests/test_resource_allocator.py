"""
Tests for src/automation/resource_allocator.py

Organised into:
  TestLoadMetrics              — dataclass construction
  TestComputeLoadScore         — pure scoring function exhaustive coverage
  TestRecommendDelay           — pure delay-mapping function
  TestEstimateDailyCost        — cost projection
  TestApplyCostCap             — cost-safety cap logic
  TestQueryLoadMetrics         — Firestore I/O layer (mocked)
  TestWriteConfig              — Firestore write helper (mocked)
  TestGetCurrentDelay          — Firestore config read (mocked)
  TestEvaluateAndUpdate        — end-to-end cycle with mocked Firestore
  TestCostTargetEnforcement    — verification: cost decisions stay within targets
  TestStartAllocatorScheduler  — APScheduler integration
"""
from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# ── Firestore / APScheduler stubs (no Firebase SDK required) ──────────────────
for mod in [
    "firebase_admin",
    "firebase_admin.firestore",
    "apscheduler",
    "apscheduler.schedulers",
    "apscheduler.schedulers.background",
]:
    sys.modules.setdefault(mod, MagicMock())

from src.automation.resource_allocator import (  # noqa: E402
    COST_PER_VIDEO_USD,
    COST_TARGET_USD,
    DEFAULT_DELAY_S,
    DELAY_CEIL_S,
    DELAY_FLOOR_S,
    PEAK_HOUR_END,
    PEAK_HOUR_START,
    LoadMetrics,
    ScalingDecision,
    apply_cost_cap,
    compute_load_score,
    estimate_daily_cost,
    evaluate_and_update,
    get_current_delay,
    recommend_delay,
    _query_load_metrics,
    _write_config,
    RESOURCE_CONFIG_COLLECTION,
    RESOURCE_CONFIG_DOC_ID,
)


# ═════════════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════════════

def _metrics(
    queue_depth=0,
    error_rate=0.0,
    hour_of_day=12,
    uploads_per_minute=0.0,
    failed_backlog=0,
) -> LoadMetrics:
    return LoadMetrics(
        queue_depth=queue_depth,
        error_rate=error_rate,
        hour_of_day=hour_of_day,
        uploads_per_minute=uploads_per_minute,
        failed_backlog=failed_backlog,
    )


def _make_db(
    activity_events: list[dict] | None = None,
    failed_count: int = 0,
    config_doc: dict | None = None,
) -> MagicMock:
    """
    Build a Firestore mock with controllable collection responses.

    The same collection mock is returned on every call so assertions can
    hold a reference and later check .set / .get were called correctly.
    Exposes ``db._config_doc_ref`` for tests that need to inspect writes.
    """
    db = MagicMock()

    # activity_log collection
    event_docs = []
    for ev in activity_events or []:
        doc = MagicMock()
        doc.to_dict.return_value = ev
        event_docs.append(doc)
    activity_coll = MagicMock()
    activity_coll.where.return_value.stream.return_value = iter(event_docs)

    # failed_videos collection
    failed_docs = [MagicMock() for _ in range(failed_count)]
    failed_coll = MagicMock()
    failed_coll.limit.return_value.stream.return_value = iter(failed_docs)

    # resource_config collection — stable doc_ref so assertions can reference it
    config_snap = MagicMock()
    if config_doc is not None:
        config_snap.exists = True
        config_snap.to_dict.return_value = config_doc
    else:
        config_snap.exists = False
        config_snap.to_dict.return_value = {}
    config_doc_ref = MagicMock()
    config_doc_ref.get.return_value = config_snap
    config_doc_ref.set.return_value = None
    config_coll = MagicMock()
    config_coll.document.return_value = config_doc_ref

    _coll_map = {
        "activity_log":   activity_coll,
        "failed_videos":  failed_coll,
        "resource_config": config_coll,
    }
    db.collection.side_effect = lambda name: _coll_map.get(name, MagicMock())

    # Convenient reference for assertions
    db._config_doc_ref = config_doc_ref
    return db


# ═════════════════════════════════════════════════════════════════════════════
# TestLoadMetrics
# ═════════════════════════════════════════════════════════════════════════════

class TestLoadMetrics:
    def test_fields_accessible(self):
        m = _metrics(queue_depth=5, error_rate=0.1, hour_of_day=9)
        assert m.queue_depth == 5
        assert m.error_rate == 0.1
        assert m.hour_of_day == 9

    def test_frozen_dataclass(self):
        m = _metrics()
        with pytest.raises((AttributeError, TypeError)):
            m.queue_depth = 99  # type: ignore[misc]


# ═════════════════════════════════════════════════════════════════════════════
# TestComputeLoadScore
# ═════════════════════════════════════════════════════════════════════════════

class TestComputeLoadScore:
    def test_returns_float_in_unit_interval(self):
        for h in range(24):
            score = compute_load_score(_metrics(hour_of_day=h))
            assert 0.0 <= score <= 1.0, f"score={score} at hour={h}"

    def test_zero_queue_zero_errors_off_peak_gives_low_score(self):
        score = compute_load_score(_metrics(hour_of_day=2, queue_depth=0, error_rate=0.0))
        assert score < 0.30

    def test_large_queue_raises_score(self):
        low  = compute_load_score(_metrics(queue_depth=0,  hour_of_day=12))
        high = compute_load_score(_metrics(queue_depth=100, hour_of_day=12))
        assert high > low

    def test_high_error_rate_raises_score(self):
        low  = compute_load_score(_metrics(error_rate=0.00))
        high = compute_load_score(_metrics(error_rate=1.00))
        assert high > low
        assert high - low == pytest.approx(0.40, abs=0.01)

    def test_peak_hour_raises_score_vs_off_peak(self):
        off_peak = compute_load_score(_metrics(hour_of_day=3,  queue_depth=10))
        peak     = compute_load_score(_metrics(hour_of_day=14, queue_depth=10))
        assert peak > off_peak

    def test_peak_hour_boundary_inclusive_at_start(self):
        score_before = compute_load_score(_metrics(hour_of_day=PEAK_HOUR_START - 1))
        score_at     = compute_load_score(_metrics(hour_of_day=PEAK_HOUR_START))
        assert score_at > score_before

    def test_peak_hour_boundary_exclusive_at_end(self):
        score_at  = compute_load_score(_metrics(hour_of_day=PEAK_HOUR_END - 1))
        score_out = compute_load_score(_metrics(hour_of_day=PEAK_HOUR_END))
        assert score_at > score_out

    def test_high_throughput_adds_load(self):
        low  = compute_load_score(_metrics(uploads_per_minute=0.0))
        high = compute_load_score(_metrics(uploads_per_minute=10.0))
        assert high > low

    def test_throughput_caps_at_0_25(self):
        moderate = compute_load_score(_metrics(uploads_per_minute=10.0))
        extreme  = compute_load_score(_metrics(uploads_per_minute=1000.0))
        assert extreme == pytest.approx(moderate, abs=0.01)

    def test_combined_overload_capped_at_1(self):
        score = compute_load_score(
            _metrics(queue_depth=200, error_rate=1.0, hour_of_day=14, uploads_per_minute=100.0)
        )
        assert score == 1.0

    def test_sigmoid_centred_near_20_jobs(self):
        score_20 = compute_load_score(_metrics(queue_depth=20, hour_of_day=2))
        # Queue sigmoid at 20 ≈ 0.5; off-peak time_factor = -0.1 → raw ≈ 0.4
        assert 0.30 <= score_20 <= 0.55


# ═════════════════════════════════════════════════════════════════════════════
# TestRecommendDelay
# ═════════════════════════════════════════════════════════════════════════════

class TestRecommendDelay:
    def test_zero_load_returns_floor(self):
        assert recommend_delay(0.0) == pytest.approx(DELAY_FLOOR_S)

    def test_full_load_returns_ceil(self):
        assert recommend_delay(1.0) == pytest.approx(DELAY_CEIL_S)

    def test_midpoint_load_returns_midpoint_delay(self):
        mid_delay = DELAY_FLOOR_S + 0.5 * (DELAY_CEIL_S - DELAY_FLOOR_S)
        assert recommend_delay(0.5) == pytest.approx(mid_delay, abs=0.01)

    def test_delay_increases_monotonically(self):
        delays = [recommend_delay(s / 10.0) for s in range(11)]
        for a, b in zip(delays, delays[1:]):
            assert b >= a

    def test_custom_floor_and_ceil(self):
        d = recommend_delay(0.5, floor=2.0, ceil=10.0)
        assert d == pytest.approx(6.0, abs=0.01)

    def test_clamps_below_floor(self):
        assert recommend_delay(-1.0) == pytest.approx(DELAY_FLOOR_S)

    def test_clamps_above_ceil(self):
        assert recommend_delay(2.0) == pytest.approx(DELAY_CEIL_S)


# ═════════════════════════════════════════════════════════════════════════════
# TestEstimateDailyCost
# ═════════════════════════════════════════════════════════════════════════════

class TestEstimateDailyCost:
    def test_known_value_at_3s_delay(self):
        # 3600/3 * 24 * 0.002 = 57.6
        cost = estimate_daily_cost(3.0)
        assert cost == pytest.approx(57.6, abs=0.01)

    def test_longer_delay_gives_lower_cost(self):
        assert estimate_daily_cost(10.0) < estimate_daily_cost(1.0)

    def test_zero_delay_returns_inf(self):
        assert math.isinf(estimate_daily_cost(0.0))

    def test_negative_delay_returns_inf(self):
        assert math.isinf(estimate_daily_cost(-5.0))


# ═════════════════════════════════════════════════════════════════════════════
# TestApplyCostCap
# ═════════════════════════════════════════════════════════════════════════════

class TestApplyCostCap:
    def test_no_cap_when_cost_within_target(self):
        # delay_s where cost < COST_TARGET_USD:
        # need 3600/d*24*0.002 <= 50 → d >= 3600*24*0.002/50 = 3.456
        delay_ok = 4.0
        adjusted, constrained = apply_cost_cap(delay_ok)
        assert not constrained
        assert adjusted == delay_ok

    def test_cap_applied_when_cost_exceeds_target(self):
        # 3600/1*24*0.002 = 172.8 >> 50
        adjusted, constrained = apply_cost_cap(1.0)
        assert constrained
        assert adjusted > 1.0
        assert estimate_daily_cost(adjusted) <= COST_TARGET_USD + 0.10

    def test_cap_does_not_lower_delay(self):
        # Apply cap to a delay that is already high (e.g., 10s) — should not lower it
        adjusted, _ = apply_cost_cap(10.0)
        assert adjusted >= 10.0

    def test_adjusted_delay_respects_budget(self):
        for d in [0.5, 1.0, 2.0, 3.0]:
            adjusted, _ = apply_cost_cap(d)
            assert estimate_daily_cost(adjusted) <= COST_TARGET_USD + 0.10


# ═════════════════════════════════════════════════════════════════════════════
# TestQueryLoadMetrics
# ═════════════════════════════════════════════════════════════════════════════

class TestQueryLoadMetrics:
    def test_returns_zero_load_on_empty_collections(self):
        db = _make_db(activity_events=[], failed_count=0)
        m = _query_load_metrics(db)
        assert m.queue_depth == 0
        assert m.error_rate == 0.0
        assert m.uploads_per_minute == 0.0
        assert m.failed_backlog == 0

    def test_computes_error_rate_correctly(self):
        events = [
            {"event_type": "VIDEO_UPLOADED"},
            {"event_type": "VIDEO_BLOCKED"},
            {"event_type": "VIDEO_UPLOADED"},
            {"event_type": "SCRAPE_FAILED"},
        ]
        db = _make_db(activity_events=events)
        m  = _query_load_metrics(db)
        assert m.queue_depth == 4
        assert m.error_rate == pytest.approx(2 / 4)

    def test_counts_failed_backlog(self):
        db = _make_db(activity_events=[], failed_count=7)
        m  = _query_load_metrics(db)
        assert m.failed_backlog == 7

    def test_hour_of_day_matches_now(self):
        fixed_now = datetime(2024, 6, 15, 14, 0, 0, tzinfo=timezone.utc)
        db = _make_db()
        m  = _query_load_metrics(db, _now=fixed_now)
        assert m.hour_of_day == 14

    def test_gracefully_handles_firestore_error(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("Firestore unavailable")
        m = _query_load_metrics(db)
        assert m.queue_depth == 0
        assert m.error_rate == 0.0


# ═════════════════════════════════════════════════════════════════════════════
# TestWriteConfig
# ═════════════════════════════════════════════════════════════════════════════

class TestWriteConfig:
    def test_calls_set_on_correct_document(self):
        db  = _make_db()
        dec = ScalingDecision(0.5, 10.0, 28.8, False, "nominal")
        _write_config(db, 10.0, dec)
        db._config_doc_ref.set.assert_called_once()
        payload = db._config_doc_ref.set.call_args[0][0]
        assert payload["delay_seconds"] == 10.0
        assert payload["cost_constrained"] is False

    def test_handles_write_error_silently(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("write failed")
        dec = ScalingDecision(0.3, 5.0, 14.4, False, "ok")
        _write_config(db, 5.0, dec)  # must not raise


# ═════════════════════════════════════════════════════════════════════════════
# TestGetCurrentDelay
# ═════════════════════════════════════════════════════════════════════════════

class TestGetCurrentDelay:
    def test_returns_stored_delay_when_valid(self):
        db = _make_db(config_doc={"delay_seconds": 8.5})
        assert get_current_delay(db) == pytest.approx(8.5)

    def test_returns_default_when_doc_missing(self):
        db = _make_db(config_doc=None)
        assert get_current_delay(db) == pytest.approx(DEFAULT_DELAY_S)

    def test_returns_default_when_value_out_of_range(self):
        db = _make_db(config_doc={"delay_seconds": 999.0})
        assert get_current_delay(db) == pytest.approx(DEFAULT_DELAY_S)

    def test_returns_default_on_firestore_error(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("read failed")
        assert get_current_delay(db) == pytest.approx(DEFAULT_DELAY_S)


# ═════════════════════════════════════════════════════════════════════════════
# TestEvaluateAndUpdate
# ═════════════════════════════════════════════════════════════════════════════

class TestEvaluateAndUpdate:
    def test_returns_scaling_decision(self):
        db  = _make_db(activity_events=[], failed_count=0)
        dec = evaluate_and_update(db)
        assert isinstance(dec, ScalingDecision)
        assert DELAY_FLOOR_S <= dec.recommended_delay_s <= DELAY_CEIL_S

    def test_high_load_increases_delay(self):
        low_load_events  = []
        high_load_events = [
            {"event_type": "VIDEO_BLOCKED"} for _ in range(50)
        ]
        db_low  = _make_db(activity_events=low_load_events)
        db_high = _make_db(activity_events=high_load_events)

        dec_low  = evaluate_and_update(db_low)
        dec_high = evaluate_and_update(db_high)
        assert dec_high.recommended_delay_s >= dec_low.recommended_delay_s

    def test_off_peak_gives_lower_delay_than_peak(self):
        off_peak_now = datetime(2024, 6, 15,  3, 0, tzinfo=timezone.utc)
        peak_now     = datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc)
        db = _make_db(activity_events=[])

        dec_off  = evaluate_and_update(db, _now=off_peak_now)
        dec_peak = evaluate_and_update(db, _now=peak_now)
        assert dec_peak.recommended_delay_s >= dec_off.recommended_delay_s

    def test_cost_constrained_flag_when_apply_cost_cap_raises_floor(self):
        # apply_cost_cap must raise any delay that would cost > COST_TARGET_USD
        # Minimum cost-constrained delay: 3600*24*0.002/50 ≈ 3.456s
        low_delay = 2.0  # cost = 3600/2*24*0.002 = 86.4 > 50 → constrained
        adjusted, constrained = apply_cost_cap(low_delay)
        assert constrained is True
        assert estimate_daily_cost(adjusted) <= COST_TARGET_USD + 0.20

    def test_write_config_called_with_decision(self):
        db  = _make_db(activity_events=[])
        evaluate_and_update(db)
        db._config_doc_ref.set.assert_called_once()


# ═════════════════════════════════════════════════════════════════════════════
# TestCostTargetEnforcement  (Verification criterion: cost within targets)
# ═════════════════════════════════════════════════════════════════════════════

class TestCostTargetEnforcement:
    def test_recommended_delay_never_exceeds_daily_cost_target(self):
        """End-to-end: every returned ScalingDecision keeps cost ≤ COST_TARGET_USD."""
        scenarios = [
            {"activity_events": [],                                      "failed_count": 0},
            {"activity_events": [{"event_type": "VIDEO_UPLOADED"}] * 20, "failed_count": 0},
            {"activity_events": [{"event_type": "VIDEO_BLOCKED"}]  * 50, "failed_count": 10},
            {"activity_events": [{"event_type": "UPLOAD_RETRY"}]   * 30, "failed_count": 5},
        ]
        for kwargs in scenarios:
            db  = _make_db(**kwargs)
            dec = evaluate_and_update(db)
            cost = estimate_daily_cost(dec.recommended_delay_s)
            assert cost <= COST_TARGET_USD + 0.20, (
                f"Daily cost ${cost:.2f} exceeds target ${COST_TARGET_USD} "
                f"(delay={dec.recommended_delay_s}s, load={dec.load_score:.2f})"
            )

    def test_cost_estimate_at_floor_exceeds_target(self):
        """Sanity: DELAY_FLOOR_S is too aggressive — cost cap must always engage."""
        assert estimate_daily_cost(DELAY_FLOOR_S) > COST_TARGET_USD

    def test_cost_estimate_at_ceil_within_target(self):
        """DELAY_CEIL_S is conservative enough that cost stays within budget."""
        assert estimate_daily_cost(DELAY_CEIL_S) <= COST_TARGET_USD

    def test_daily_cost_inversely_proportional_to_delay(self):
        d1, d2 = 2.0, 8.0
        assert estimate_daily_cost(d1) > estimate_daily_cost(d2)


# ═════════════════════════════════════════════════════════════════════════════
# TestStartAllocatorScheduler
# ═════════════════════════════════════════════════════════════════════════════

class TestStartAllocatorScheduler:
    def test_start_allocator_scheduler_calls_add_job_and_start(self):
        """
        ``start_allocator_scheduler`` lazily imports BackgroundScheduler from
        the APScheduler module (which is a MagicMock in this test environment).
        Pre-configure its return value so we can spy on add_job / start calls.
        """
        fake_scheduler = MagicMock()
        db = _make_db()

        # sys.modules["apscheduler.schedulers.background"] is already a MagicMock;
        # set its BackgroundScheduler attribute to return our fake_scheduler.
        bgs_mod = sys.modules["apscheduler.schedulers.background"]
        bgs_mod.BackgroundScheduler.return_value = fake_scheduler

        from src.automation.resource_allocator import start_allocator_scheduler
        start_allocator_scheduler(db)

        fake_scheduler.add_job.assert_called_once()
        fake_scheduler.start.assert_called_once()
