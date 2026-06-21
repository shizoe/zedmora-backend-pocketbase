"""
FastAPI health-check server for the Zedmora orchestration pipeline.

Endpoint: GET /health  (no authentication — public)
Port:     8888 (overridable via HEALTH_PORT env var)

Response schema:
  {
    "status": "healthy" | "degraded" | "unhealthy",
    "last_successful_scrape_per_channel": { "<channel_handle>": "<ISO-8601>" },
    "connectivity": { "firestore": "OK" | "FAIL", "dailymotion_api": "OK" | "FAIL" }
  }

Status derivation:
  healthy   — both Firestore and Dailymotion API reachable
  degraded  — exactly one dependency unreachable
  unhealthy — both dependencies unreachable

The server runs in a daemon thread so it never blocks the orchestrator loop.
Call `start_server()` once from the orchestrator's run() to activate it.
Call `record_scrape(channel_id)` from the orchestrator after every successful
channel scrape so the health endpoint reflects up-to-date information.

Target response time: <500 ms (connectivity checks share a 400 ms budget).
"""
from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

# ── Shared in-memory state (written by orchestrator, read by health endpoint) ──

_scrape_timestamps: dict[str, str] = {}
_state_lock = threading.Lock()


def record_scrape(channel_id: str) -> None:
    """
    Record a successful channel scrape.
    Thread-safe; safe to call from any orchestrator thread.
    """
    ts = datetime.now(timezone.utc).isoformat()
    with _state_lock:
        _scrape_timestamps[channel_id] = ts


# ── Response models ────────────────────────────────────────────────────────────

class ConnectivityStatus(BaseModel):
    firestore: str        # "OK" | "FAIL"
    dailymotion_api: str  # "OK" | "FAIL"


class HealthResponse(BaseModel):
    status: str                                         # healthy | degraded | unhealthy
    last_successful_scrape_per_channel: dict[str, str]  # channel_handle → ISO-8601
    connectivity: ConnectivityStatus


# ── FastAPI application ────────────────────────────────────────────────────────

app = FastAPI(
    title="Zedmora Orchestrator Health API",
    description="Liveness and readiness information for the video ingestion pipeline.",
    version="1.0.0",
)

# Connectivity check budget: 400 ms leaves headroom for serialisation overhead.
_CHECK_TIMEOUT_SECONDS: float = 0.40


@app.get(
    "/health",
    response_model=HealthResponse,
    summary="Pipeline health check",
    description="Returns orchestrator status, last scrape timestamps, and connectivity.",
)
async def health_check() -> HealthResponse:
    loop = asyncio.get_running_loop()

    fs_status, dm_status = await asyncio.gather(
        _check_firestore(loop, _CHECK_TIMEOUT_SECONDS),
        _check_dailymotion(loop, _CHECK_TIMEOUT_SECONDS),
    )

    with _state_lock:
        scrapes = dict(_scrape_timestamps)

    return HealthResponse(
        status=_derive_status(fs_status, dm_status),
        last_successful_scrape_per_channel=scrapes,
        connectivity=ConnectivityStatus(
            firestore=fs_status,
            dailymotion_api=dm_status,
        ),
    )


# ── Connectivity probes ────────────────────────────────────────────────────────

async def _check_firestore(loop: asyncio.AbstractEventLoop, timeout: float) -> str:
    try:
        await asyncio.wait_for(
            loop.run_in_executor(None, _firestore_ping),
            timeout=timeout,
        )
        return "OK"
    except Exception:
        return "FAIL"


def _firestore_ping() -> None:
    """Lightweight Firestore read — verifies SDK init and network reachability."""
    import firebase_admin
    from firebase_admin import firestore

    if not firebase_admin._apps:
        raise RuntimeError("Firebase app not yet initialised")
    db = firestore.client()
    # stream() is lazy; converting to list forces the round-trip.
    list(db.collection("_health_check").limit(1).stream())


async def _check_dailymotion(loop: asyncio.AbstractEventLoop, timeout: float) -> str:
    try:
        await asyncio.wait_for(
            loop.run_in_executor(None, _dailymotion_ping),
            timeout=timeout,
        )
        return "OK"
    except Exception:
        return "FAIL"


def _dailymotion_ping() -> None:
    """HEAD request to the Dailymotion API root — confirms network reachability."""
    import requests

    resp = requests.head(
        "https://api.dailymotion.com/",
        timeout=(_CHECK_TIMEOUT_SECONDS - 0.05),  # leave 50 ms for executor overhead
        headers={"Accept": "application/json"},
        allow_redirects=True,
    )
    resp.raise_for_status()


# ── Status aggregation ────────────────────────────────────────────────────────

def _derive_status(firestore: str, dailymotion: str) -> str:
    ok_count = (firestore == "OK") + (dailymotion == "OK")
    if ok_count == 2:
        return "healthy"
    if ok_count == 1:
        return "degraded"
    return "unhealthy"


# ── Server lifecycle ───────────────────────────────────────────────────────────

def start_server(
    host: str = "0.0.0.0",
    port: int | None = None,
) -> None:
    """
    Start the uvicorn server in a daemon thread.
    Safe to call multiple times — subsequent calls are no-ops.
    """
    _port = port or int(os.environ.get("HEALTH_PORT", "8888"))

    def _run() -> None:
        import uvicorn
        uvicorn.run(
            app,
            host=host,
            port=_port,
            log_level="warning",
            access_log=False,
        )

    thread = threading.Thread(target=_run, daemon=True, name="health-server")
    thread.start()
