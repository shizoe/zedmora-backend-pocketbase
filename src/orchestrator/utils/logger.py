"""
Async JSON Lines structured logger for the Zedmora orchestration pipeline.

Log schema (one JSON object per line):
  timestamp        — ISO-8601 UTC
  log_level        — DEBUG / INFO / WARNING / ERROR / CRITICAL
  operation_id     — UUID for the current pipeline run
  video_id         — Dailymotion video ID being processed
  stage            — scrape | upload | catalog
  duration         — elapsed seconds for this stage (float)
  status           — IN_PROGRESS | COMPLETED | FAILED | BLOCKED | SKIP
  error_context    — {error_type, stack_trace, remediation_hint} (errors only)

Retention constraint: configure log sinks for 90-day retention (all levels)
and 1-year retention for ERROR/CRITICAL records. Query pattern:
  jsonPayload.log_level="ERROR" AND timestamp>"-90d"
  jsonPayload.video_id="<id>"   AND jsonPayload.stage="upload"

Async design: a stdlib QueueHandler buffers records in a thread-safe queue;
a QueueListener drains the queue on a daemon thread so the calling thread
never blocks on sink I/O.
"""
from __future__ import annotations

import atexit
import copy
import logging
import logging.handlers
import queue
import sys
from typing import Any

import structlog
from structlog.contextvars import (
    bind_contextvars,
    clear_contextvars,
    merge_contextvars,
)

# ── Async stdlib transport ─────────────────────────────────────────────────────


class _PassthroughQueueHandler(logging.handlers.QueueHandler):
    """QueueHandler that preserves the original LogRecord without formatting it.

    The default QueueHandler.prepare() calls self.format() which converts
    record.msg (structlog's event dict) to a string, breaking ProcessorFormatter.
    Skipping that step lets the downstream handler's formatter process the dict.
    """

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        return copy.copy(record)  # shallow copy; msg stays as the original dict


_log_queue: queue.Queue[Any] = queue.Queue(-1)  # unbounded; QueueHandler needs .put_nowait
_queue_handler = _PassthroughQueueHandler(_log_queue)

_stdout_handler = logging.StreamHandler(sys.stdout)
_stdout_handler.setLevel(logging.DEBUG)

_listener = logging.handlers.QueueListener(
    _log_queue, _stdout_handler, respect_handler_level=True
)
_listener.start()
atexit.register(_listener.stop)

_root = logging.getLogger()
_root.setLevel(logging.DEBUG)
if not any(isinstance(h, logging.handlers.QueueHandler) for h in _root.handlers):
    _root.addHandler(_queue_handler)


# ── Custom structlog processors ────────────────────────────────────────────────

def _rename_level(
    logger: Any, method: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Rename 'level' → 'log_level' to match the required schema."""
    if "level" in event_dict:
        event_dict["log_level"] = event_dict.pop("level")
    return event_dict


def _build_error_context(
    logger: Any, method: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Collapse error_type / stack_trace / remediation_hint into error_context."""
    error_type       = event_dict.pop("error_type", None)
    stack_trace      = event_dict.pop("stack_trace", None)
    remediation_hint = event_dict.pop("remediation_hint", None)
    if any((error_type, stack_trace, remediation_hint)):
        event_dict["error_context"] = {
            k: v for k, v in {
                "error_type":       error_type,
                "stack_trace":      stack_trace,
                "remediation_hint": remediation_hint,
            }.items()
            if v is not None
        }
    return event_dict


# ── structlog ↔ stdlib bridge ─────────────────────────────────────────────────

_shared_pre_chain: list[Any] = [
    merge_contextvars,
    structlog.stdlib.add_logger_name,
    structlog.stdlib.add_log_level,
    structlog.processors.TimeStamper(fmt="iso", utc=True),
    structlog.processors.StackInfoRenderer(),
]

_formatter = structlog.stdlib.ProcessorFormatter(
    foreign_pre_chain=_shared_pre_chain,
    processors=[
        _rename_level,
        _build_error_context,
        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
        structlog.processors.JSONRenderer(sort_keys=True),
    ],
)
_stdout_handler.setFormatter(_formatter)

structlog.configure(
    processors=_shared_pre_chain
    + [structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)


# ── Public API ─────────────────────────────────────────────────────────────────

def get_logger(name: str = "orchestrator") -> structlog.stdlib.BoundLogger:
    """Return a structlog BoundLogger backed by the async stdlib transport."""
    return structlog.get_logger(name)


def bind_context(**kwargs: Any) -> None:
    """
    Bind fields into the current context; every subsequent log call in this
    scope will include them automatically.

    Common keys: operation_id, video_id, stage, status
    """
    bind_contextvars(**kwargs)


def clear_context() -> None:
    """Reset all context-bound fields (call between independent pipeline runs)."""
    clear_contextvars()
