"""
Auto-Remediation Interceptor — Zedmora Video Pipeline

An intelligent wrapper that traps well-known transient failures and applies
automated fixes mid-flight so the pipeline can recover without human input.
Every remediation action (and every unresolvable failure) is written to
Firestore audit structures for post-hoc operator review.

Handled error classes
─────────────────────
RateLimitError (HTTP 429)
    Sleep for the ``Retry-After`` period (or the current exponential backoff
    window if no header is present), then retry.  The backoff doubles on each
    successive 429, capped at MAX_BACKOFF_SECONDS, so the pipeline automatically
    slows ingestion cadence under sustained API pressure.

OperationTimeout
    Scale the operation's network timeout up by 50 % (TIMEOUT_SCALE_FACTOR) and
    halve the chunked-transfer window size.  Both values are carried in the
    mutable ``RemediationContext`` passed to the target function so the next
    attempt uses the updated parameters transparently.

OAuthExpiredError (HTTP 401 / token expiry)
    Invoke the caller-supplied ``token_refresher`` callable to obtain a fresh
    access token, store it in ``RemediationContext.token``, then resume the
    target function immediately.

Unknown exceptions
    Any exception not in the above set is treated as unresolvable: it is logged
    once, written to the ``operator_reviews`` Firestore collection, and re-raised
    immediately (no retry).

Audit trail
───────────
Every intercepted error and the action taken are written to the Firestore
``remediation_audit`` collection as individual documents.  Fields:
  channel_id, error_type, action, attempt, resolved, detail, timestamp

Operator review queue
─────────────────────
Unresolvable failures (unknown exceptions and max-retry exhaustion) are written
to ``operator_reviews`` with status ``"pending"``:
  channel_id, error_type, message, attempt, status, timestamp

Usage
─────
    def do_upload(ctx: RemediationContext) -> str:
        resp = requests.post(url, timeout=ctx.timeout, headers=ctx.headers)
        return resp.json()

    result = with_remediation(
        db,
        channel_id="sport-chan",
        fn=do_upload,
        token_refresher=my_oauth_refresh_fn,
    )
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import structlog

from .utils.logger import get_logger

log = get_logger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────
AUDIT_COLLECTION      = "remediation_audit"
REVIEW_COLLECTION     = "operator_reviews"

MAX_RETRIES           = 5
MAX_BACKOFF_SECONDS   = 300.0    # 5 minutes ceiling for 429 back-off
TIMEOUT_SCALE_FACTOR  = 1.5      # +50 % on each timeout
CHUNK_REDUCE_FACTOR   = 2        # halve chunk size on each timeout
INITIAL_TIMEOUT       = 30.0     # seconds
INITIAL_CHUNK_SIZE    = 1 * 1024 * 1024    # 1 MiB


# ══════════════════════════════════════════════════════════════════════════════
# Exception hierarchy
# ══════════════════════════════════════════════════════════════════════════════

class RemediationError(Exception):
    """Base class for errors intercepted by AutoRemediator."""


class RateLimitError(RemediationError):
    """
    HTTP 429 Too Many Requests.

    Attributes:
        retry_after: Suggested wait in seconds from the ``Retry-After``
                     response header, or None if the header was absent.
    """
    def __init__(self, retry_after: float | None = None, *args: Any) -> None:
        self.retry_after = retry_after
        super().__init__(f"Rate limited (retry_after={retry_after})", *args)


class OperationTimeout(RemediationError):
    """Network or processing timeout during pipeline execution."""


class OAuthExpiredError(RemediationError):
    """OAuth access token has expired (HTTP 401 or SDK token-expiry signal)."""


class MaxRetriesExceeded(RemediationError):
    """All retry attempts have been exhausted without resolution."""


# ══════════════════════════════════════════════════════════════════════════════
# Mutable execution context
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class RemediationContext:
    """
    Mutable state threaded through successive retry attempts.

    The target function receives this object as a keyword argument (``ctx``)
    and should use its fields for dynamic parameter selection:

        def upload(ctx: RemediationContext):
            r = requests.post(url, timeout=ctx.timeout,
                              headers={**ctx.headers, "Authorization": ctx.token})
            ...
    """
    timeout:             float = INITIAL_TIMEOUT
    chunk_size:          int   = INITIAL_CHUNK_SIZE
    rate_limit_backoff:  float = 1.0       # seconds; doubles on each 429
    token:               str | None = None  # refreshed mid-flight on OAuth error
    headers:             dict  = field(default_factory=dict)


# ══════════════════════════════════════════════════════════════════════════════
# Core remediator
# ══════════════════════════════════════════════════════════════════════════════

class AutoRemediator:
    """
    Intelligent interception wrapper for pipeline operations.

    Args:
        db:              Firestore client for audit / review persistence.
        channel_id:      Channel being processed; embedded in every audit record.
        token_refresher: Callable ``() -> str`` that returns a fresh OAuth token.
                         Required if ``OAuthExpiredError`` is expected.
        _sleep:          Override for ``time.sleep`` (for deterministic tests).
        max_retries:     Maximum number of attempts before raising
                         ``MaxRetriesExceeded`` (default ``MAX_RETRIES = 5``).
    """

    def __init__(
        self,
        db:              Any,
        channel_id:      str,
        token_refresher: Callable[[], str] | None = None,
        _sleep:          Callable[[float], None] | None = None,
        max_retries:     int = MAX_RETRIES,
    ) -> None:
        self.db              = db
        self.channel_id      = channel_id
        self.token_refresher = token_refresher
        self._sleep          = _sleep if _sleep is not None else time.sleep
        self.max_retries     = max_retries

    # ── Public entry point ─────────────────────────────────────────────────────

    def run(
        self,
        fn:   Callable[..., Any],
        *args:  Any,
        ctx:  RemediationContext | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        Execute ``fn(*args, ctx=ctx, **kwargs)`` with auto-remediation.

        The function receives *ctx* so it can adapt ``timeout``, ``chunk_size``,
        ``token``, and ``headers`` between retry attempts.

        Returns:
            Whatever *fn* returns on success.

        Raises:
            MaxRetriesExceeded: After ``max_retries`` failed attempts.
            Exception:          Immediately for unrecognised (non-remediable) errors.
        """
        if ctx is None:
            ctx = RemediationContext()

        last_exc: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            try:
                return fn(*args, ctx=ctx, **kwargs)

            except RateLimitError as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    break
                self._handle_rate_limit(ctx, exc, attempt)

            except OperationTimeout as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    break
                self._handle_timeout(ctx, exc, attempt)

            except OAuthExpiredError as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    break
                self._handle_oauth_expired(ctx, exc, attempt)

            except Exception as exc:
                # Unknown / unresolvable — log, audit, and escalate immediately
                self._log_audit(
                    error_type="UNKNOWN_ERROR",
                    action="escalated_to_operator_review",
                    attempt=attempt,
                    resolved=False,
                    detail=f"{type(exc).__name__}: {exc}",
                )
                self._drop_to_operator_review(exc, attempt)
                raise

        # All attempts consumed without success
        self._log_audit(
            error_type=type(last_exc).__name__,
            action="max_retries_exceeded",
            attempt=self.max_retries,
            resolved=False,
            detail=str(last_exc),
        )
        self._drop_to_operator_review(last_exc, self.max_retries)
        raise MaxRetriesExceeded(
            f"Channel {self.channel_id!r}: {self.max_retries} attempts exhausted"
            f" — last error: {last_exc}"
        ) from last_exc

    # ── Per-error-type handlers ────────────────────────────────────────────────

    def _handle_rate_limit(
        self,
        ctx:     RemediationContext,
        exc:     RateLimitError,
        attempt: int,
    ) -> None:
        """
        Sleep for the Retry-After period (or the current exponential backoff),
        then double the backoff ceiling for the next potential 429.
        """
        sleep_secs = (
            exc.retry_after
            if exc.retry_after is not None
            else ctx.rate_limit_backoff
        )
        self._log_audit(
            error_type="RATE_LIMIT_429",
            action=f"sleep_{sleep_secs:.2f}s_backoff_cadence_reduced",
            attempt=attempt,
            resolved=False,
            detail=f"retry_after={exc.retry_after} backoff={ctx.rate_limit_backoff:.2f}s",
        )
        self._sleep(sleep_secs)
        ctx.rate_limit_backoff = min(ctx.rate_limit_backoff * 2, MAX_BACKOFF_SECONDS)

    def _handle_timeout(
        self,
        ctx:     RemediationContext,
        exc:     OperationTimeout,
        attempt: int,
    ) -> None:
        """
        Scale the network timeout up by 50 % and halve the chunk-transfer window.
        The updated ctx values are read by fn on the next attempt.
        """
        old_timeout    = ctx.timeout
        old_chunk      = ctx.chunk_size
        ctx.timeout    = round(ctx.timeout    * TIMEOUT_SCALE_FACTOR, 3)
        ctx.chunk_size = max(ctx.chunk_size // CHUNK_REDUCE_FACTOR, 1)
        self._log_audit(
            error_type="OPERATION_TIMEOUT",
            action=(
                f"scale_timeout_{old_timeout:.1f}s→{ctx.timeout:.1f}s"
                f"_chunk_{old_chunk}B→{ctx.chunk_size}B"
            ),
            attempt=attempt,
            resolved=False,
            detail=str(exc),
        )

    def _handle_oauth_expired(
        self,
        ctx:     RemediationContext,
        exc:     OAuthExpiredError,
        attempt: int,
    ) -> None:
        """
        Refresh the OAuth token mid-flight and store it in ctx.token so the
        next invocation of fn picks it up transparently.
        """
        if self.token_refresher is None:
            # No refresh mechanism — treat as unresolvable
            self._log_audit(
                error_type="OAUTH_EXPIRED",
                action="no_refresher_configured_escalating",
                attempt=attempt,
                resolved=False,
                detail=str(exc),
            )
            self._drop_to_operator_review(exc, attempt)
            raise RuntimeError(
                f"OAuthExpiredError on channel {self.channel_id!r} but no "
                "token_refresher was configured"
            ) from exc

        new_token  = self.token_refresher()
        ctx.token  = new_token
        self._log_audit(
            error_type="OAUTH_EXPIRED",
            action="token_refreshed_resuming",
            attempt=attempt,
            resolved=False,
            detail="token_refresher returned new credential",
        )

    # ── Audit and escalation helpers ───────────────────────────────────────────

    def _log_audit(
        self,
        error_type: str,
        action:     str,
        attempt:    int,
        resolved:   bool,
        detail:     str = "",
    ) -> None:
        """
        Write a remediation audit event to the Firestore ``remediation_audit``
        collection.  Errors during the write are logged but never re-raised so
        the main retry loop is not disrupted by observability failures.
        """
        try:
            self.db.collection(AUDIT_COLLECTION).add({
                "channel_id": self.channel_id,
                "error_type": error_type,
                "action":     action,
                "attempt":    attempt,
                "resolved":   resolved,
                "detail":     detail[:2000],
                "timestamp":  datetime.now(timezone.utc).isoformat(),
            })
        except Exception as audit_exc:
            log.error(
                "audit_write_failed",
                channel_id=self.channel_id,
                error=str(audit_exc),
            )

        log.info(
            "remediation_action",
            channel_id=self.channel_id,
            error_type=error_type,
            action=action,
            attempt=attempt,
            resolved=resolved,
        )

    def _drop_to_operator_review(
        self,
        exc:     Exception | None,
        attempt: int,
    ) -> None:
        """
        Write an unresolvable failure to the ``operator_reviews`` Firestore
        collection with ``status = "pending"``.  The write failure is swallowed
        so the caller can still raise the original exception.
        """
        try:
            self.db.collection(REVIEW_COLLECTION).add({
                "channel_id": self.channel_id,
                "error_type": type(exc).__name__ if exc else "Unknown",
                "message":    str(exc)[:4000] if exc else "",
                "attempt":    attempt,
                "status":     "pending",
                "timestamp":  datetime.now(timezone.utc).isoformat(),
            })
            log.warning(
                "operator_review_required",
                channel_id=self.channel_id,
                error_type=type(exc).__name__ if exc else "Unknown",
                attempt=attempt,
            )
        except Exception as write_exc:
            log.error(
                "operator_review_write_failed",
                channel_id=self.channel_id,
                error=str(write_exc),
            )


# ── Convenience wrapper ────────────────────────────────────────────────────────

def with_remediation(
    db:              Any,
    channel_id:      str,
    fn:              Callable[..., Any],
    *args:           Any,
    token_refresher: Callable[[], str] | None = None,
    ctx:             RemediationContext | None = None,
    _sleep:          Callable[[float], None] | None = None,
    max_retries:     int = MAX_RETRIES,
    **kwargs:        Any,
) -> Any:
    """
    Execute *fn* with full auto-remediation in one call.

    Equivalent to::

        remediator = AutoRemediator(db, channel_id, token_refresher, _sleep)
        return remediator.run(fn, *args, ctx=ctx, **kwargs)
    """
    remediator = AutoRemediator(
        db,
        channel_id,
        token_refresher=token_refresher,
        _sleep=_sleep,
        max_retries=max_retries,
    )
    return remediator.run(fn, *args, ctx=ctx, **kwargs)
