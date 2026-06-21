"""
Tests for src/orchestrator/auto_remediation.py

Verification strategy
─────────────────────
1. Unit tests for each exception class and RemediationContext default values.
2. Isolated handler tests (429, timeout, OAuth) verifying ctx mutation and
   audit logging in a single intercepted cycle.
3. Simulated error loops — the critical verification criterion:
   fn raises a recoverable error N times then returns a result.  The pipeline
   must recover without human interaction:
     - 429 loop  : sleep called N times, backoff doubles each cycle
     - Timeout loop : timeout scaled ×1.5 and chunk_size halved each cycle
     - OAuth loop   : token_refresher called, ctx.token updated, fn succeeds
     - Mixed cascade: 429 → Timeout → OAuth → success
4. Escalation tests: unknown errors and max-retry exhaustion both write to
   operator_reviews and never lose the original exception.
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, call, patch

import pytest

from src.orchestrator.auto_remediation import (
    AUDIT_COLLECTION,
    CHUNK_REDUCE_FACTOR,
    INITIAL_CHUNK_SIZE,
    INITIAL_TIMEOUT,
    MAX_BACKOFF_SECONDS,
    MAX_RETRIES,
    REVIEW_COLLECTION,
    TIMEOUT_SCALE_FACTOR,
    AutoRemediator,
    MaxRetriesExceeded,
    OAuthExpiredError,
    OperationTimeout,
    RateLimitError,
    RemediationContext,
    with_remediation,
)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_db():
    """Return a Firestore db mock with an add() sink on every collection."""
    db = MagicMock()
    db.collection.return_value.add = MagicMock()
    return db


def _remediator(db=None, channel_id="sport-chan", token_refresher=None, sleep_log=None):
    """Build an AutoRemediator with an injectable sleep recorder."""
    sleep_log = sleep_log if sleep_log is not None else []
    return AutoRemediator(
        db or _make_db(),
        channel_id,
        token_refresher=token_refresher,
        _sleep=lambda s: sleep_log.append(s),
        max_retries=MAX_RETRIES,
    ), sleep_log


# ══════════════════════════════════════════════════════════════════════════════
# Exception hierarchy
# ══════════════════════════════════════════════════════════════════════════════

class TestExceptions:
    def test_rate_limit_error_stores_retry_after(self):
        exc = RateLimitError(retry_after=2.5)
        assert exc.retry_after == 2.5

    def test_rate_limit_error_retry_after_none_by_default(self):
        exc = RateLimitError()
        assert exc.retry_after is None

    def test_operation_timeout_is_remediation_error(self):
        from src.orchestrator.auto_remediation import RemediationError
        assert issubclass(OperationTimeout, RemediationError)

    def test_oauth_expired_error_is_remediation_error(self):
        from src.orchestrator.auto_remediation import RemediationError
        assert issubclass(OAuthExpiredError, RemediationError)

    def test_max_retries_exceeded_carries_cause(self):
        exc = MaxRetriesExceeded("gave up")
        assert "gave up" in str(exc)


# ══════════════════════════════════════════════════════════════════════════════
# RemediationContext defaults
# ══════════════════════════════════════════════════════════════════════════════

class TestRemediationContext:
    def test_default_timeout(self):
        assert RemediationContext().timeout == INITIAL_TIMEOUT

    def test_default_chunk_size(self):
        assert RemediationContext().chunk_size == INITIAL_CHUNK_SIZE

    def test_default_rate_limit_backoff(self):
        assert RemediationContext().rate_limit_backoff == 1.0

    def test_default_token_is_none(self):
        assert RemediationContext().token is None

    def test_headers_default_is_empty_dict(self):
        ctx = RemediationContext()
        assert ctx.headers == {}

    def test_two_contexts_do_not_share_headers(self):
        ctx_a = RemediationContext()
        ctx_b = RemediationContext()
        ctx_a.headers["X-Test"] = "yes"
        assert "X-Test" not in ctx_b.headers


# ══════════════════════════════════════════════════════════════════════════════
# 429 Rate Limit handler
# ══════════════════════════════════════════════════════════════════════════════

class TestRateLimitHandler:
    def test_sleep_uses_retry_after_header_when_present(self):
        rem, sleep_log = _remediator()
        ctx = RemediationContext()
        rem._handle_rate_limit(ctx, RateLimitError(retry_after=7.0), attempt=1)
        assert sleep_log == [7.0]

    def test_sleep_uses_backoff_when_no_retry_after_header(self):
        rem, sleep_log = _remediator()
        ctx = RemediationContext(rate_limit_backoff=4.0)
        rem._handle_rate_limit(ctx, RateLimitError(retry_after=None), attempt=1)
        assert sleep_log == [4.0]

    def test_backoff_doubles_after_each_429(self):
        rem, sleep_log = _remediator()
        ctx = RemediationContext(rate_limit_backoff=1.0)
        rem._handle_rate_limit(ctx, RateLimitError(), attempt=1)
        assert ctx.rate_limit_backoff == 2.0
        rem._handle_rate_limit(ctx, RateLimitError(), attempt=2)
        assert ctx.rate_limit_backoff == 4.0

    def test_backoff_capped_at_max_backoff_seconds(self):
        rem, _ = _remediator()
        ctx = RemediationContext(rate_limit_backoff=MAX_BACKOFF_SECONDS)
        rem._handle_rate_limit(ctx, RateLimitError(), attempt=1)
        assert ctx.rate_limit_backoff == MAX_BACKOFF_SECONDS

    def test_audit_record_written_on_429(self):
        db  = _make_db()
        rem, _ = _remediator(db=db)
        ctx = RemediationContext()
        rem._handle_rate_limit(ctx, RateLimitError(retry_after=0.0), attempt=1)
        db.collection.assert_any_call(AUDIT_COLLECTION)
        db.collection.return_value.add.assert_called()


# ══════════════════════════════════════════════════════════════════════════════
# Timeout handler
# ══════════════════════════════════════════════════════════════════════════════

class TestTimeoutHandler:
    def test_timeout_scaled_by_50_percent(self):
        rem, _ = _remediator()
        ctx = RemediationContext(timeout=30.0)
        rem._handle_timeout(ctx, OperationTimeout("timed out"), attempt=1)
        assert abs(ctx.timeout - 45.0) < 0.01

    def test_chunk_size_halved(self):
        rem, _ = _remediator()
        ctx = RemediationContext(chunk_size=1024 * 1024)
        rem._handle_timeout(ctx, OperationTimeout("timed out"), attempt=1)
        assert ctx.chunk_size == 512 * 1024

    def test_cumulative_scaling_across_two_timeouts(self):
        rem, _ = _remediator()
        ctx = RemediationContext(timeout=30.0, chunk_size=1024 * 1024)
        rem._handle_timeout(ctx, OperationTimeout(), attempt=1)
        rem._handle_timeout(ctx, OperationTimeout(), attempt=2)
        # timeout: 30 * 1.5 * 1.5 = 67.5
        assert abs(ctx.timeout - 67.5) < 0.01
        # chunk:   1M / 2 / 2 = 256 K
        assert ctx.chunk_size == 256 * 1024

    def test_chunk_size_never_below_one_byte(self):
        rem, _ = _remediator()
        ctx = RemediationContext(chunk_size=1)
        rem._handle_timeout(ctx, OperationTimeout(), attempt=1)
        assert ctx.chunk_size >= 1

    def test_audit_record_written_on_timeout(self):
        db  = _make_db()
        rem, _ = _remediator(db=db)
        rem._handle_timeout(RemediationContext(), OperationTimeout(), attempt=1)
        db.collection.assert_any_call(AUDIT_COLLECTION)
        db.collection.return_value.add.assert_called()


# ══════════════════════════════════════════════════════════════════════════════
# OAuth handler
# ══════════════════════════════════════════════════════════════════════════════

class TestOAuthHandler:
    def test_token_refresher_called_on_oauth_error(self):
        refresher = MagicMock(return_value="new-token-xyz")
        rem, _ = _remediator(token_refresher=refresher)
        ctx = RemediationContext()
        rem._handle_oauth_expired(ctx, OAuthExpiredError("401"), attempt=1)
        refresher.assert_called_once()

    def test_ctx_token_updated_with_new_value(self):
        refresher = MagicMock(return_value="fresh-token-abc")
        rem, _ = _remediator(token_refresher=refresher)
        ctx = RemediationContext(token="old-token")
        rem._handle_oauth_expired(ctx, OAuthExpiredError(), attempt=1)
        assert ctx.token == "fresh-token-abc"

    def test_raises_immediately_when_no_refresher_configured(self):
        rem, _ = _remediator(token_refresher=None)
        with pytest.raises(RuntimeError, match="no.*token_refresher"):
            rem._handle_oauth_expired(RemediationContext(), OAuthExpiredError(), attempt=1)

    def test_audit_record_written_on_oauth_refresh(self):
        db  = _make_db()
        refresher = MagicMock(return_value="tok")
        rem, _ = _remediator(db=db, token_refresher=refresher)
        rem._handle_oauth_expired(RemediationContext(), OAuthExpiredError(), attempt=1)
        db.collection.assert_any_call(AUDIT_COLLECTION)
        db.collection.return_value.add.assert_called()

    def test_operator_review_written_when_no_refresher(self):
        db  = _make_db()
        rem, _ = _remediator(db=db, token_refresher=None)
        with pytest.raises(RuntimeError):
            rem._handle_oauth_expired(RemediationContext(), OAuthExpiredError(), attempt=2)
        db.collection.assert_any_call(REVIEW_COLLECTION)


# ══════════════════════════════════════════════════════════════════════════════
# Audit and operator-review persistence
# ══════════════════════════════════════════════════════════════════════════════

class TestAuditAndReview:
    def test_log_audit_writes_required_fields(self):
        db  = _make_db()
        rem, _ = _remediator(db=db)
        rem._log_audit("RATE_LIMIT_429", "sleep_2s", attempt=1, resolved=False)
        written = db.collection.return_value.add.call_args[0][0]
        for field in ("channel_id", "error_type", "action", "attempt",
                      "resolved", "timestamp"):
            assert field in written, f"audit record missing {field}"

    def test_log_audit_truncates_detail_to_2000_chars(self):
        db  = _make_db()
        rem, _ = _remediator(db=db)
        rem._log_audit("X", "y", attempt=1, resolved=False, detail="z" * 9999)
        written = db.collection.return_value.add.call_args[0][0]
        assert len(written["detail"]) <= 2000

    def test_log_audit_swallows_firestore_error(self):
        db  = MagicMock()
        db.collection.side_effect = RuntimeError("Firestore down")
        rem, _ = _remediator(db=db)
        rem._log_audit("X", "y", attempt=1, resolved=False)  # must not raise

    def test_drop_to_operator_review_writes_pending_status(self):
        db  = _make_db()
        rem, _ = _remediator(db=db)
        rem._drop_to_operator_review(ValueError("boom"), attempt=3)
        written = db.collection.return_value.add.call_args[0][0]
        assert written["status"] == "pending"
        assert written["attempt"] == 3

    def test_drop_to_operator_review_swallows_write_failure(self):
        db  = MagicMock()
        db.collection.side_effect = RuntimeError("Firestore unavailable")
        rem, _ = _remediator(db=db)
        rem._drop_to_operator_review(ValueError("x"), attempt=1)  # must not raise


# ══════════════════════════════════════════════════════════════════════════════
# ★★★ Simulated error loops — core verification criterion ★★★
# ══════════════════════════════════════════════════════════════════════════════

class TestSimulatedErrorLoops:
    """
    End-to-end simulations verifying the pipeline intercepts, updates
    execution parameters, and completes without human interaction.

    Each test drives fn to raise errors N times then return a result.  The
    assertions confirm:
      - Final result is returned (pipeline completed without human input)
      - Expected side-effects (sleep calls, ctx mutations, audit writes)
      - No operator_reviews entry (resolved automatically)
    """

    # ── 429 loop ──────────────────────────────────────────────────────────────

    def test_simulated_429_loop_resolves_without_human_interaction(self):
        """
        fn raises RateLimitError(retry_after=0) three times then returns "done".
        Pipeline must recover: result="done", 3 sleeps, 3 audit entries logged.
        """
        db  = _make_db()
        calls = []

        def fn(ctx):
            calls.append(len(calls) + 1)
            if len(calls) <= 3:
                raise RateLimitError(retry_after=0.0)
            return "done"

        sleep_log = []
        rem = AutoRemediator(db, "sport-chan", _sleep=lambda s: sleep_log.append(s))
        result = rem.run(fn)

        assert result == "done", "Pipeline must return the fn result without human input"
        assert len(sleep_log) == 3, f"Expected 3 sleep calls, got {len(sleep_log)}"
        assert db.collection.return_value.add.call_count >= 3, "3+ audit records expected"
        # No escalation to operator review
        review_calls = [
            c for c in db.collection.call_args_list
            if c[0][0] == REVIEW_COLLECTION
        ]
        assert len(review_calls) == 0, "No operator review on successful remediation"

    def test_simulated_429_exponential_backoff_grows_each_cycle(self):
        """Backoff should double: 1s → sleep(1), then 2s → sleep(2), then 4s → sleep(4)."""
        db  = _make_db()
        calls = []

        def fn(ctx):
            calls.append(True)
            if len(calls) <= 3:
                raise RateLimitError(retry_after=None)  # no Retry-After header
            return "ok"

        sleep_log = []
        rem = AutoRemediator(db, "ch", _sleep=lambda s: sleep_log.append(s))
        rem.run(fn)

        assert sleep_log == [1.0, 2.0, 4.0], (
            f"Exponential backoff should be [1.0, 2.0, 4.0], got {sleep_log}"
        )

    def test_simulated_429_retry_after_header_overrides_backoff(self):
        """Retry-After header takes precedence; backoff still doubles internally."""
        db = _make_db()
        calls = []

        def fn(ctx):
            calls.append(True)
            if len(calls) <= 2:
                raise RateLimitError(retry_after=5.0)  # explicit Retry-After
            return "ok"

        sleep_log = []
        rem = AutoRemediator(db, "ch", _sleep=lambda s: sleep_log.append(s))
        rem.run(fn)

        assert all(s == 5.0 for s in sleep_log), (
            f"Retry-After=5.0 should override backoff; got {sleep_log}"
        )

    # ── Timeout loop ──────────────────────────────────────────────────────────

    def test_simulated_timeout_loop_scales_timeout_50pct_each_cycle(self):
        """
        fn raises OperationTimeout twice then returns "ok".
        ctx.timeout must scale ×1.5 each time (30→45→67.5).
        """
        db    = _make_db()
        timeouts_seen = []

        def fn(ctx):
            timeouts_seen.append(ctx.timeout)
            if len(timeouts_seen) <= 2:
                raise OperationTimeout("too slow")
            return "ok"

        rem, _ = _remediator(db=db)
        result = rem.run(fn, ctx=RemediationContext(timeout=30.0))

        assert result == "ok"
        assert abs(timeouts_seen[0] - 30.0) < 0.01
        assert abs(timeouts_seen[1] - 45.0) < 0.01
        assert abs(timeouts_seen[2] - 67.5) < 0.01

    def test_simulated_timeout_loop_halves_chunk_size_each_cycle(self):
        """
        ctx.chunk_size is halved on each timeout cycle.
        """
        db   = _make_db()
        chunks_seen = []

        def fn(ctx):
            chunks_seen.append(ctx.chunk_size)
            if len(chunks_seen) <= 2:
                raise OperationTimeout("chunk too big")
            return "ok"

        rem, _ = _remediator(db=db)
        rem.run(fn, ctx=RemediationContext(chunk_size=1024))

        assert chunks_seen[0] == 1024
        assert chunks_seen[1] == 512
        assert chunks_seen[2] == 256

    def test_simulated_timeout_loop_resolves_without_human_input(self):
        db = _make_db()
        calls = []

        def fn(ctx):
            calls.append(True)
            if len(calls) <= 2:
                raise OperationTimeout()
            return "done"

        rem, _ = _remediator(db=db)
        result = rem.run(fn)

        assert result == "done"
        review_calls = [c for c in db.collection.call_args_list if c[0][0] == REVIEW_COLLECTION]
        assert len(review_calls) == 0

    # ── OAuth loop ────────────────────────────────────────────────────────────

    def test_simulated_oauth_loop_refreshes_token_and_resumes_transparently(self):
        """
        fn raises OAuthExpiredError once.  token_refresher is called; fn receives
        the new token in ctx.token on the next attempt and returns "uploaded".
        """
        db       = _make_db()
        refresher = MagicMock(return_value="new-access-token-xyz")
        calls     = []
        tokens_seen = []

        def fn(ctx):
            calls.append(True)
            tokens_seen.append(ctx.token)
            if len(calls) == 1:
                raise OAuthExpiredError("token expired")
            return "uploaded"

        rem = AutoRemediator(db, "sport-chan", token_refresher=refresher, _sleep=lambda s: None)
        result = rem.run(fn)

        assert result == "uploaded"
        refresher.assert_called_once()
        assert tokens_seen[0] is None       # first attempt: no token yet
        assert tokens_seen[1] == "new-access-token-xyz"   # refreshed token applied

    def test_simulated_oauth_loop_audit_record_created(self):
        db        = _make_db()
        refresher = MagicMock(return_value="tok")
        calls     = []

        def fn(ctx):
            calls.append(True)
            if len(calls) == 1:
                raise OAuthExpiredError()
            return "ok"

        rem = AutoRemediator(db, "ch", token_refresher=refresher, _sleep=lambda s: None)
        rem.run(fn)

        audit_calls = [c for c in db.collection.call_args_list if c[0][0] == AUDIT_COLLECTION]
        assert len(audit_calls) >= 1
        written = db.collection.return_value.add.call_args_list
        oauth_records = [
            w[0][0] for w in written
            if w[0][0].get("error_type") == "OAUTH_EXPIRED"
        ]
        assert len(oauth_records) >= 1

    # ── Mixed cascade ─────────────────────────────────────────────────────────

    def test_simulated_mixed_cascade_429_timeout_oauth_all_resolve(self):
        """
        Cycle 1: RateLimitError  → sleep + backoff
        Cycle 2: OperationTimeout → scale timeout/chunk
        Cycle 3: OAuthExpiredError → refresh token
        Cycle 4: success

        All four cycles must complete without human interaction.
        """
        db        = _make_db()
        refresher = MagicMock(return_value="refreshed-tok")
        sleep_log = []
        cycles    = []

        def fn(ctx):
            cycles.append(len(cycles) + 1)
            n = len(cycles)
            if n == 1:
                raise RateLimitError(retry_after=0.0)
            if n == 2:
                raise OperationTimeout("slow")
            if n == 3:
                raise OAuthExpiredError("expired")
            return f"success-after-{n}-cycles"

        rem = AutoRemediator(
            db, "sport-chan",
            token_refresher=refresher,
            _sleep=lambda s: sleep_log.append(s),
            max_retries=5,
        )
        result = rem.run(fn)

        assert result == "success-after-4-cycles"
        assert len(sleep_log) == 1          # only the 429 slept
        refresher.assert_called_once()      # OAuth refresher called exactly once
        review_calls = [c for c in db.collection.call_args_list if c[0][0] == REVIEW_COLLECTION]
        assert len(review_calls) == 0, "Mixed-cascade should resolve without operator review"

    # ── Max retries exhaustion ────────────────────────────────────────────────

    def test_max_retries_exceeded_raises_after_n_attempts(self):
        db = _make_db()

        def fn(ctx):
            raise RateLimitError(retry_after=0.0)

        rem = AutoRemediator(db, "ch", _sleep=lambda s: None, max_retries=3)
        with pytest.raises(MaxRetriesExceeded):
            rem.run(fn)

    def test_max_retries_exhaustion_writes_operator_review(self):
        db = _make_db()

        def fn(ctx):
            raise RateLimitError(retry_after=0.0)

        rem = AutoRemediator(db, "ch", _sleep=lambda s: None, max_retries=3)
        with pytest.raises(MaxRetriesExceeded):
            rem.run(fn)

        review_calls = [c for c in db.collection.call_args_list if c[0][0] == REVIEW_COLLECTION]
        assert len(review_calls) >= 1, "Exhausted retries must create an operator review"

    def test_unknown_error_escalates_immediately_without_retry(self):
        """An unrecognised exception must NOT be retried — escalates on attempt 1."""
        db    = _make_db()
        calls = []

        def fn(ctx):
            calls.append(True)
            raise KeyError("unexpected data shape")

        rem = AutoRemediator(db, "ch", _sleep=lambda s: None)
        with pytest.raises(KeyError):
            rem.run(fn)

        assert len(calls) == 1, "Unknown error must not be retried"

    def test_unknown_error_writes_operator_review_immediately(self):
        db = _make_db()

        def fn(ctx):
            raise ValueError("schema mismatch")

        rem = AutoRemediator(db, "ch", _sleep=lambda s: None)
        with pytest.raises(ValueError):
            rem.run(fn)

        review_calls = [c for c in db.collection.call_args_list if c[0][0] == REVIEW_COLLECTION]
        assert len(review_calls) >= 1

    def test_original_exception_is_chained_in_max_retries_exceeded(self):
        db = _make_db()

        def fn(ctx):
            raise OperationTimeout("root cause")

        rem = AutoRemediator(db, "ch", _sleep=lambda s: None, max_retries=2)
        with pytest.raises(MaxRetriesExceeded) as exc_info:
            rem.run(fn)

        assert exc_info.value.__cause__ is not None
        assert isinstance(exc_info.value.__cause__, OperationTimeout)

    # ── with_remediation convenience wrapper ──────────────────────────────────

    def test_with_remediation_convenience_wrapper_returns_result(self):
        db    = _make_db()
        calls = []

        def fn(ctx):
            calls.append(True)
            if len(calls) == 1:
                raise RateLimitError(retry_after=0.0)
            return 42

        result = with_remediation(
            db, "ch", fn, _sleep=lambda s: None, max_retries=3
        )
        assert result == 42

    def test_with_remediation_passes_ctx_to_fn(self):
        db         = _make_db()
        ctx_seen   = []
        custom_ctx = RemediationContext(timeout=99.0)

        def fn(ctx):
            ctx_seen.append(ctx)
            return "ok"

        with_remediation(db, "ch", fn, ctx=custom_ctx, _sleep=lambda s: None)
        assert ctx_seen[0] is custom_ctx
        assert ctx_seen[0].timeout == 99.0
