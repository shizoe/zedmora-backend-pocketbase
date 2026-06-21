"""
Prometheus metrics for the Zedmora orchestration pipeline.

Instruments (no PII in any label — channel handles and strategy names only):
  videos_scraped_per_channel      Gauge   — videos discovered per source channel
  videos_uploaded                 Counter — successful uploads by strategy
  videos_blocked_or_failed        Counter — blocked/failed uploads by error type
  upload_duration_seconds         Summary — end-to-end upload latency
  firestore_latency_seconds       Summary — Firestore read/write latency by operation

Push model: a daemon thread pushes all metrics to PROMETHEUS_PUSHGATEWAY_URL
every 60 seconds. If the env var is unset, metrics are held in-process for
scrape-based collection (also the default in tests).
"""
from __future__ import annotations

import os
import threading
import time
from typing import Optional

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Summary,
    push_to_gateway,
)

# ── Registry ──────────────────────────────────────────────────────────────────
# Isolated registry prevents collisions with the default global registry in
# multi-process setups and test environments.
REGISTRY = CollectorRegistry()

# ── Instruments ───────────────────────────────────────────────────────────────

videos_scraped_per_channel = Gauge(
    "videos_scraped_per_channel",
    "Number of videos discovered in the latest scrape of a source channel",
    ["channel"],        # channel handle extracted from URL — public, not PII
    registry=REGISTRY,
)

videos_uploaded = Counter(
    "videos_uploaded",
    "Total videos successfully uploaded to the destination Dailymotion channel",
    ["strategy"],       # direct_url | local
    registry=REGISTRY,
)

videos_blocked_or_failed = Counter(
    "videos_blocked_or_failed",
    "Total videos that could not be uploaded (blocked by copyright or upload error)",
    ["error_type"],     # BLOCKED | FAILED — no PII (title/URL not in labels)
    registry=REGISTRY,
)

upload_duration_seconds = Summary(
    "upload_duration_seconds",
    "End-to-end upload duration in seconds (covers both direct-URL and local strategies)",
    registry=REGISTRY,
)

firestore_latency_seconds = Summary(
    "firestore_latency_seconds",
    "Firestore operation latency in seconds",
    ["operation"],      # read | write
    registry=REGISTRY,
)

# ── Push gateway (60-second interval) ─────────────────────────────────────────

_PUSH_INTERVAL_SECONDS = 60
_JOB_NAME = "zedmora_orchestrator"
_PUSHGATEWAY_URL: Optional[str] = os.environ.get("PROMETHEUS_PUSHGATEWAY_URL")


def _push_loop() -> None:
    while True:
        time.sleep(_PUSH_INTERVAL_SECONDS)
        try:
            push_to_gateway(_PUSHGATEWAY_URL, job=_JOB_NAME, registry=REGISTRY)
        except Exception:
            pass  # metric push failures must never crash the orchestrator


if _PUSHGATEWAY_URL:
    _push_thread = threading.Thread(
        target=_push_loop, daemon=True, name="metrics-push"
    )
    _push_thread.start()
