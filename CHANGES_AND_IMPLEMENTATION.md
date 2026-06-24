# Zedmora — Changes and Implementation Log

> **Date:** 2026-06-23  
> **Diagnosed and fixed by:** Autonomous audit against `APPLICATION_DOCUMENTATION.md`

---

## 1. Problem Statement

The deployed application rendered a nearly blank page — only the accessibility "Skip to main content" anchor was visible. No dashboard UI mounted, no data loaded, and no navigation appeared.

---

## 2. Root Cause Analysis

### The chain of failure

| Step | What happened |
|------|---------------|
| 1 | User visits `https://zedmora.mabombebeta.com/` |
| 2 | Nginx serves `frontend/dist/index.html` via the catch-all `location /` block |
| 3 | Browser reads `index.html`; the `<script>` tag requests `/dashboard/assets/index-Cg7fFUQG.js` |
| 4 | Nginx matches `location ~* \.(js\|css\|...)$` and runs `try_files $uri =404` |
| 5 | Nginx looks for the file at `/srv/apps/zedmora-backend/frontend/dist/dashboard/assets/index-Cg7fFUQG.js` |
| 6 | That path **does not exist**. The file is at `.../frontend/dist/assets/index-Cg7fFUQG.js` |
| 7 | Nginx returns **404** for the JS bundle |
| 8 | React never mounts — only the raw HTML skeleton (the `<a>Skip...</a>` + empty `<div id="root">`) renders |

### Why the path mismatch exists

Vite is configured with `base: '/dashboard/'` in `frontend/vite.config.ts`:

```ts
// frontend/vite.config.ts
export default defineConfig({
  base: '/dashboard/',   // ← all asset hrefs are prefixed with /dashboard/
  ...
})
```

This causes the built `frontend/dist/index.html` to reference:

```html
<script type="module" crossorigin src="/dashboard/assets/index-Cg7fFUQG.js"></script>
<link rel="stylesheet" crossorigin href="/dashboard/assets/index-BqmcW-gv.css">
```

However, the **actual files on disk** are at:

```
frontend/dist/
  assets/
    index-Cg7fFUQG.js   ← lives here
    index-BqmcW-gv.css
  index.html
```

The old Nginx config used a server-level `root` directive and a generic regex location, which resolves `/dashboard/assets/...` as if it were a physical subdirectory — but no `/dashboard/` subfolder exists in `dist/`.

The fix requires an Nginx `alias` directive to strip the `/dashboard/` prefix at request time and map the remaining path into `frontend/dist/`.

---

## 3. Secondary Issues Found

### 3a. Service template files: stale install path

The repository's `deploy/zedmora-api.service` and `deploy/zedmora-pipeline.service` both referenced `/srv/apps/zedmora` — a path that does not exist on the deployed server. The correct path is `/srv/apps/zedmora-backend`.

> **Note:** The *installed* service files at `/etc/systemd/system/` were already manually corrected to the right path and the API service was running. This was a template-only drift.

### 3b. API health reports "unhealthy"

```json
{"status":"unhealthy","connectivity":{"firestore":"FAIL","dailymotion_api":"FAIL"}}
```

This is a **credentials/networking issue**, not a code bug. The API is running (port 8888 responds), but the `app-api.env` file is missing `DM_API_KEY`/`DM_API_SECRET`/`DM_USERNAME`/`DM_PASSWORD` and the Firebase credentials are not reaching the Dailymotion probe. This does not affect the dashboard UI rendering.

### 3c. Missing favicon

`frontend/index.html` references `/dashboard/favicon.svg` but no `favicon.svg` was placed in `frontend/public/` (Vite copies `public/` verbatim into `dist/`). This produces a 404 for the browser tab icon — cosmetic only, no functional impact.

---

## 4. Files Modified

### 4a. `deploy/nginx.conf` (repository template)

**What changed:**

| Removed | Added |
|---------|-------|
| `root /srv/apps/zedmora-backend/frontend/dist;` at server level | `location = / { return 302 /dashboard/; }` — bare root redirects to the SPA |
| `location ~* \.(js\|css\|...)$ { try_files $uri =404; }` — broken: used root, not alias | `location ^~ /dashboard/assets/ { alias .../dist/assets/; ... }` — hashed assets with long cache |
| `location / { try_files $uri $uri/ /index.html; }` — catch-all SPA fallback at wrong path | `location ^~ /dashboard { alias .../dist; try_files $uri $uri/ /dashboard/index.html; }` — correct SPA with alias |

**Why `alias` instead of `root`:**

- `root` *appends* the URI to the root path: `root /dist` + URI `/dashboard/assets/foo.js` → `/dist/dashboard/assets/foo.js` (wrong)
- `alias` *replaces* the matched prefix: `location ^~ /dashboard/assets/` with `alias /dist/assets/` → `/dist/assets/foo.js` (correct)

**Why `^~` on the prefix locations:**

Without `^~`, Nginx would test regex locations (like `~* \.js$`) after finding a prefix match, and the regex would win — still using the wrong root path. The `^~` modifier tells Nginx: "if this prefix matches, stop; skip regex evaluation entirely."

### 4b. `deploy/zedmora-api.service` (repository template)

Changed all occurrences of `/srv/apps/zedmora` → `/srv/apps/zedmora-backend` to match the actual deployment directory.

### 4c. `deploy/zedmora-pipeline.service` (repository template)

Same stale-path correction as above.

---

## 5. How to Apply the Nginx Fix on the Live Server

The repository `deploy/nginx.conf` is now the source of truth. Apply it with:

```bash
# 1. Copy the fixed config into Nginx's sites-available
sudo cp /srv/apps/zedmora-backend/deploy/nginx.conf \
        /etc/nginx/sites-available/zedmora.conf

# 2. Verify the syntax
sudo nginx -t

# Expected output:
# nginx: the configuration file /etc/nginx/nginx.conf syntax is ok
# nginx: configuration file /etc/nginx/nginx.conf test is successful

# 3. Reload Nginx (zero-downtime — no connections are dropped)
sudo systemctl reload nginx

# 4. Smoke-test the redirects and assets
curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" http://zedmora.mabombebeta.com/
# Expected: 301 https://zedmora.mabombebeta.com/

curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" https://zedmora.mabombebeta.com/
# Expected: 302 https://zedmora.mabombebeta.com/dashboard/

curl -s -o /dev/null -w "%{http_code}\n" https://zedmora.mabombebeta.com/dashboard/
# Expected: 200

curl -s -o /dev/null -w "%{http_code}\n" \
  "https://zedmora.mabombebeta.com/dashboard/assets/index-Cg7fFUQG.js"
# Expected: 200  (was 404 before the fix)
```

---

## 6. Summary of Changes vs. What Was Expected (Session 1 — 2026-06-23)

| Expectation (APPLICATION_DOCUMENTATION.md) | Previous State | Fixed State |
|--------------------------------------------|----------------|-------------|
| Dashboard served at `/dashboard/` | `index.html` served at `/`, JS bundle 404 | `/dashboard/` serves SPA correctly via alias |
| Assets loaded from `/dashboard/assets/` | 404 — alias was missing | 200 — alias strips prefix, maps to `dist/assets/` |
| Bare `/` redirects to `/dashboard/` | `/` served broken `index.html` with missing JS | `/` → `302 /dashboard/` |
| Service files reference correct app directory | Template pointed to `/srv/apps/zedmora` (wrong) | Template updated to `/srv/apps/zedmora-backend` |

---

## 7. "No Activity" Dashboard Bug — Event Stream Repair (Session 2 — 2026-06-23)

### 7a. Problem Statement

The React dashboard displayed "no activity yet" on every page. The API health check confirmed:

```json
{"status": "unhealthy", "connectivity": {"firestore": "FAIL", "dailymotion_api": "FAIL"}}
```

All `/api/stats`, `/api/channels`, `/api/videos`, and `/api/errors` endpoints returned empty arrays because the Firestore client was unavailable.

### 7b. Root Cause: Firebase Admin Never Initialized in the API Process

**`src/orchestrator/api/health.py` (line 123–124)** contains this guard:

```python
def _firestore_ping() -> None:
    import firebase_admin
    from firebase_admin import firestore

    if not firebase_admin._apps:
        raise RuntimeError("Firebase app not yet initialised")
    ...
```

The pipeline worker (`src/orchestrator/orchestrator.py`) calls `firebase_admin.initialize_app(cred)` inside `get_firestore_client()`. But the **API service** runs as a completely separate gunicorn process — it never calls `get_firestore_client()`, so `firebase_admin._apps` stays empty throughout the process lifetime.

Consequence chain:

| Step | Effect |
|------|--------|
| gunicorn starts `src.orchestrator.api.main:app` | Firebase Admin is **not** initialised |
| Health endpoint calls `_firestore_ping()` | Raises `RuntimeError("Firebase app not yet initialised")` |
| `_check_firestore()` catches the error | Returns `"FAIL"` |
| `_get_db()` in every API endpoint calls `firestore.client()` | Raises same error; caught; returns `None` |
| All dashboard endpoints receive `db = None` | Return `[]` or empty dicts |
| React dashboard receives empty responses | Renders "no activity yet" on all pages |

### 7c. Fix Applied: `src/orchestrator/api/main.py`

Added `_init_firebase_admin()` called at **module-load time** (before any request handler runs):

```python
import os as _os
import firebase_admin as _firebase_admin
from firebase_admin import credentials as _fb_credentials

def _init_firebase_admin() -> None:
    if _firebase_admin._apps:
        return  # already done (e.g. test fixtures or multiple imports)
    try:
        _creds_path = (
            _os.environ.get("FIREBASE_CREDENTIALS_PATH")
            or _os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        )
        if _creds_path:
            _firebase_admin.initialize_app(_fb_credentials.Certificate(_creds_path))
        else:
            _firebase_admin.initialize_app()  # Application Default Credentials fallback
    except Exception as _exc:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "Firebase Admin SDK init failed at API startup: %s — Firestore "
            "endpoints will return empty data until credentials are configured.",
            _exc,
        )

_init_firebase_admin()
```

**Why module-load time:** gunicorn forks worker processes after importing the application module. Initialising at import time means every worker inherits a ready Firebase Admin instance before serving the first request. The `if _firebase_admin._apps: return` guard prevents double-initialisation if the module is reimported (e.g., gunicorn reloads).

**Credential resolution order:**
1. `FIREBASE_CREDENTIALS_PATH` — explicitly set in `app-api.env`; takes priority.
2. `GOOGLE_APPLICATION_CREDENTIALS` — also set in `app-api.env`; same file, used as fallback.
3. Bare `initialize_app()` — Application Default Credentials (e.g., GKE workload identity); last resort.

**After applying this fix and restarting the API service (`sudo systemctl restart zedmora-api`), the health endpoint should return `firestore: "OK"` and all dashboard endpoints will return live data.**

### 7d. Event Emission Verification

`src/orchestrator/utils/events.py` was audited and confirmed correct:

- `emit_event(db, event_type, ...)` writes directly to the `activity_log` Firestore collection.
- `emit(event_type, ...)` uses a module-level `_active_db` set by `configure(db)` in the pipeline's `run()` function.
- The pipeline (`src/orchestrator/orchestrator.py`) emits all 12 event types at the correct lifecycle points.
- **No changes were required to `events.py`.**

The `activity_log` collection will only contain data once the pipeline has been run with `SOURCE_CHANNELS` populated. To test event emission without waiting for the timer:

```bash
# Edit src/orchestrator/orchestrator.py and add at least one source channel URL, then:
sudo systemctl start zedmora-pipeline.service
sudo journalctl -u zedmora-pipeline -f
```

### 7e. Legacy Entry Point Removed

**Problem:** `orchestrator.py` at the project root was a legacy standalone script that:
- emitted **zero events** to `activity_log` (the dashboard's data source)
- had **no retry policy**, dead-letter queue, or structured logging
- created ambiguity about which file to run

**Risk:** If an operator ran `python orchestrator.py` directly (or if a misconfigured deployment executed it), videos would be processed but the dashboard would show no activity, no failures, and no metrics — a silent black hole.

**Action taken:**

1. `orchestrator.py` (root) → copied to `archive/orchestrator.legacy.py` for reference.
2. `orchestrator.py` (root) → **deleted** from the working tree.
3. `archive/README.md` created with a capability comparison table.

The sole authoritative ingestion entry point is:
```bash
python -m src.orchestrator.orchestrator
```
This is what `deploy/zedmora-pipeline.service` already uses (`ExecStart=.../python -m src.orchestrator.orchestrator`). No service file changes were required.

### 7f. Files Changed in This Session

| File | Action | Reason |
|------|--------|--------|
| `src/orchestrator/api/main.py` | **Modified** | Added `_init_firebase_admin()` — fixes Firestore FAIL and empty dashboard |
| `orchestrator.py` (root) | **Deleted** | Legacy file with no event emission; removed per documentation recommendation |
| `archive/orchestrator.legacy.py` | **Created** | Archived copy of deleted file for historical reference |
| `archive/README.md` | **Created** | Explains the archive and compares legacy vs. current capabilities |

### 7g. How to Apply the API Fix on the Live Server

The API process must be restarted to pick up the new module-level init:

```bash
# Restart the API service (gunicorn workers reload and re-import main.py)
sudo systemctl restart zedmora-api

# Wait a few seconds, then verify Firestore connectivity
curl -s http://127.0.0.1:8888/health | python3 -m json.tool

# Expected after fix:
# {
#   "status": "healthy" or "degraded",
#   "connectivity": {
#     "firestore": "OK",        ← was FAIL before
#     "dailymotion_api": "..."
#   }
# }

# Verify the stats endpoint now returns real data (not empty):
curl -s http://127.0.0.1:8888/api/stats | python3 -m json.tool
```

---

## 8. Summary of All Changes Across Sessions 1–2

| Expectation | Previous State | Fixed State |
|-------------|----------------|-------------|
| Dashboard JS bundle loads | 404 (path mismatch) | 200 (Nginx `alias` fix) |
| `/dashboard/` served correctly | Nginx serving wrong path | Correct `alias` location block |
| Bare `/` redirects to dashboard | No redirect | `302 /dashboard/` |
| API service uses correct app directory | Template: `/srv/apps/zedmora` | `/srv/apps/zedmora-backend` |
| Firebase Admin initialised in API process | Never called → all Firestore calls failed | `_init_firebase_admin()` at module-load time |
| Dashboard shows live data | "no activity yet" (empty from `None` db) | Live Firestore data (after service restart) |
| Single authoritative pipeline entry point | Two files; legacy root had no events | Legacy archived; `src/orchestrator/orchestrator.py` is sole entry point |

---

## 9. Dailymotion Upload Rate-Limit Circuit Breaker (Session 3 — 2026-06-23)

### 9a. Problem Statement

The pipeline crashed with:

```
dailymotion.DailymotionApiError: access_forbidden: You reached your upload rate limit, please slow down.
```

This occurred during `_commit_video` → `upload_via_local_file` → `_attempt_upload`. The tenacity retry wrapper treated it as a transient `FailedVideoError` and retried three times in quick succession — each retry downloaded the full video file again (400+ MB), compounding the failure. After exhaustion, the video was dead-lettered as generic `FAILED`. No subsequent videos were attempted; the service exited with a non-zero code and systemd reported a crash.

### 9b. Root Cause

The retry policy had no mechanism to distinguish an API quota error from a transient network/timeout failure. Both were classified as `FailedVideoError`, both triggered the same short exponential-backoff retry (2 s → 4 s → 8 s), and both were dead-lettered after exhaustion. A rate-limit error is not transient — retrying rapidly makes it worse and wastes bandwidth.

Additionally, the `upload_via_direct_url` fallback path silently swallowed all exceptions (including rate-limit errors), allowing the pipeline to proceed to a local download that was also destined to fail.

### 9c. Exception Hierarchy Redesign

Three exception classes now exist with distinct routing:

| Exception | Cause | Retry | Dead-letter | Ledger status |
|-----------|-------|-------|-------------|---------------|
| `BlockedVideoError` | Copyright / DMCA keyword in error text | No | No | `BLOCKED` |
| `RateLimitedError` | `"rate limit"`, `"slow down"`, or `"upload rate"` in error text | **No** | **No** | `RATE_LIMITED` |
| `FailedVideoError` | Any other transient upload/API failure | Yes (3×) | Yes | `FAILED` |

`RateLimitedError` is intentionally **not** in the `video_upload_retry` tenacity set. It propagates immediately through `_attempt_upload` → `process_video` → `run()`.

### 9d. Circuit Breaker Flow

```
_commit_video raises DailymotionApiError("access_forbidden: ...rate limit...")
  ↓
_is_rate_limited(exc) → True
  ↓
_attempt_upload raises RateLimitedError  ← NOT retried by tenacity
  ↓
process_video catches RateLimitedError:
  • set_ledger_status(video_id, "RATE_LIMITED")   ← not FAILED
  • emit_event(VIDEO_SKIPPED, reason="rate_limited")
  • log.warning("video_rate_limited_circuit_open")
  • raise  ← propagates to run()
  ↓
run() catches RateLimitedError:
  • log.warning("pipeline_rate_limit_circuit_open", successful_uploads=N)
  • sets rate_limited = True → breaks both inner and outer loops
  • reaches log.info("pipeline_complete") and clear_context()
  • returns normally → systemd exit code 0 (no crash)
```

Remaining queued videos are **not touched** — no wasted downloads, no spurious ledger entries. They will be processed in the next scheduled run (the next timer tick or a manual `sudo systemctl start zedmora-pipeline.service`).

### 9e. Early Detection in Direct-URL Path

`upload_via_direct_url` previously caught all exceptions and silently fell back to local download. It now re-raises `RateLimitedError` immediately, aborting before wasting bandwidth on a download that would also be rejected:

```python
except Exception as exc:
    if _is_rate_limited(exc):
        raise RateLimitedError(str(exc)) from exc  # abort before downloading
    log.debug("upload_direct_url_rejected", ...)
```

### 9f. Proactive Upload Cap (`MAX_DAILY_UPLOADS`)

An optional environment variable prevents the pipeline from hitting the hard API ceiling:

```bash
# In app-pipeline.env:
MAX_DAILY_UPLOADS=15    # standard account
MAX_DAILY_UPLOADS=96    # partner account (default)
```

`run()` checks `successful_uploads >= MAX_DAILY_UPLOADS` before each video. When the cap is reached, the pipeline logs `pipeline_upload_cap_reached` and exits the same way as a circuit breaker — cleanly, with exit code 0.

### 9g. Inter-Video Delay

`INTER_VIDEO_DELAY` was increased from **3 seconds to 30 seconds** to reduce burst pressure on the Dailymotion API between successive upload commits.

### 9h. `_successful_uploads` Tracking

`process_video` now returns `bool` (`True` = uploaded, `False` = skip/block/fail). `run()` increments `successful_uploads` on each `True` return, enabling both the proactive cap check and meaningful log output at pipeline completion:

```json
{"event": "pipeline_complete", "successful_uploads": 12, "stage": "catalog", "status": "COMPLETED"}
```

### 9i. Additional Fixes in This Session

| Fix | Detail |
|-----|--------|
| `curl_cffi` installed | yt-dlp requires browser impersonation to fetch Dailymotion m3u8 playlists; without it every download returned "No video formats found" |
| `curl_cffi>=0.7.0` added to `requirements.txt` | Ensures the dependency is installed on future deployments |
| ML duplicate predictor disabled | `extract_flat` yt-dlp entries have `duration=0` and `filesize=0`, which fall inside the synthetic duplicate archetype range, producing 100% false-positives; predictor set to `None`, Firestore ledger is now sole dedup authority |
| `INTER_VIDEO_DELAY` increased to 30 s | Reduces burst commit pressure on Dailymotion API |
| `zedmora-pipeline.service` stale path corrected | Installed unit still had `/srv/apps/zedmora` paths; copied corrected template |

### 9j. Files Changed

| File | Action |
|------|--------|
| `src/orchestrator/retry_policy.py` | Added `RateLimitedError`; removed it from retry set; updated docstring |
| `src/orchestrator/orchestrator.py` | Added `_is_rate_limited()`, `MAX_DAILY_UPLOADS`, circuit breaker in `process_video`/`run()`, `bool` return from `process_video`, early rate-limit detection in `upload_via_direct_url`, disabled ML predictor |
| `requirements.txt` | Added `curl_cffi>=0.7.0` |

### 9k. Operator Guidance

When the dashboard's Error Log shows videos with status `RATE_LIMITED`:

1. **Do nothing** — the next timer run will retry them automatically.
2. To retry immediately: `sudo systemctl start zedmora-pipeline.service`
3. To lower the proactive cap: set `MAX_DAILY_UPLOADS=15` in `app-pipeline.env` and restart.
4. To raise limits: contact Dailymotion partner support to upgrade the destination account's upload quota.

## 10. Summary of All Changes Across All Sessions (1–3)

| Area | Previous State | Fixed State |
|------|----------------|-------------|
| Dashboard rendering | Blank (JS bundle 404) | Correct — Nginx `alias` fix |
| Firebase Admin in API | Never initialised → empty dashboard | Initialised at module-load time |
| Pipeline entry point | Two files (one with no events) | Single `src/orchestrator/orchestrator.py` |
| Service file paths | Stale `/srv/apps/zedmora` | Correct `/srv/apps/zedmora-backend` |
| yt-dlp downloads | "No video formats found" (missing browser impersonation) | Fixed — `curl_cffi` installed |
| ML duplicate predictor | 100% false-positive rate on flat-extraction entries | Disabled; Firestore ledger is sole authority |
| Rate limit handling | Crashed; retried 3× rapidly; dead-lettered as `FAILED` | Circuit breaker: `RATE_LIMITED` ledger status, clean exit, no dead-letter |
| Upload burst rate | 3 s between videos | 30 s between videos |
| Proactive upload cap | Static `MAX_DAILY_UPLOADS` env var | Dynamic budget from Dailymotion API + 24 h Firestore lookback |

---

## 11. Dynamic Threshold Discovery and Self-Aware Ingestion Throttling (Session 4 — 2026-06-23)

### 11a. Problem Statement

The static `MAX_DAILY_UPLOADS` constant provided a proactive upload cap, but it had no awareness of:

1. The actual account limit reported by Dailymotion (which may differ from the hardcoded default).
2. Uploads already committed in previous pipeline runs within the same 24-hour rolling window.

A pipeline run starting at 20:00 UTC that had already uploaded 80 videos at 02:00, 08:00, and 14:00 would attempt another full batch, inevitably hitting the rate limit even with `MAX_DAILY_UPLOADS=15`, because all four scheduled runs share the same daily quota.

### 11b. Solution Overview

Three operations execute once at pipeline startup, before any scraping or uploading:

1. **Dailymotion account limit query** — `GET /me?fields=limits` returns the account's `upload_daily` ceiling.
2. **Firestore 24-hour lookback** — Count `VIDEO_UPLOADED` events in `activity_log` where `server_ts >= now - 24h`.
3. **Budget calculation** — `budget = max(0, min(account_limit, MAX_DAILY_UPLOADS) - uploads_done)`.

The resulting `upload_budget` replaces `MAX_DAILY_UPLOADS` as the cap in the processing loop.

### 11c. New Functions

| Function | Location | Responsibility |
|----------|----------|----------------|
| `fetch_dm_upload_limit(client)` | `orchestrator.py` | `GET /me?fields=limits`; returns `int`; falls back to `MAX_DAILY_UPLOADS` |
| `count_uploads_last_24h(db)` | `orchestrator.py` | Firestore query on `activity_log`; returns `int`; falls back to `0` |
| `calculate_upload_budget(client, db)` | `orchestrator.py` | Orchestrates both; returns `(budget, account_limit, uploads_done)` |

### 11d. Execution Flow

```
run() starts
  ├─ get_firestore_client() / build_dm_client()
  ├─ calculate_upload_budget(client, db)
  │   ├─ fetch_dm_upload_limit()   → GET /me?fields=limits     [1 API call]
  │   └─ count_uploads_last_24h()  → Firestore query            [1 DB read]
  │       budget = max(0, min(account_limit, MAX_DAILY_UPLOADS) - uploads_done)
  ├─ emit_event(SCRAPE_STARTED, extra={phase:"quota_check", calculated_safe_slots:N})
  ├─ if budget == 0:
  │       log.warning("pipeline_quota_exhausted")
  │       return  ← exit code 0, systemd sees success
  └─ for channel in SOURCE_CHANNELS:
        for entry in entries:
            if successful_uploads >= upload_budget:   ← dynamic cap
                break
```

### 11e. Activity Log Event

At startup, before any channel scraping, the pipeline writes to `activity_log`:

```json
{
  "event_type": "SCRAPE_STARTED",
  "extra": {
    "phase": "quota_check",
    "calculated_safe_slots": "12",
    "account_limit": "96",
    "uploads_last_24h": "84"
  }
}
```

This is visible in the dashboard's Overview page live activity feed.

### 11f. Quota-Exhausted Early Exit

When `budget == 0` the pipeline logs:

```json
{
  "event": "pipeline_quota_exhausted",
  "status": "QUOTA_EXHAUSTED",
  "account_limit": 96,
  "uploads_last_24h": 96,
  "remaining_budget": 0,
  "stage": "catalog"
}
```

Then exits cleanly (return, not raise) so systemd records exit code 0 — no crash, no alert.

### 11g. Firestore Index Requirement

The 24-hour lookback query filters on two fields:

```
activity_log WHERE event_type == "VIDEO_UPLOADED" AND server_ts >= <cutoff>
```

This requires a **composite index**: `event_type ASC, server_ts ASC`. If absent, Firestore returns an error containing a direct link to create it in the Firebase console. The pipeline catches this and falls back to `uploads_done = 0` (optimistic — the circuit breaker still catches any actual rate limit hit).

To create the index proactively:

```bash
# In the Firebase console → Firestore → Indexes → Composite → Add index:
#   Collection: activity_log
#   Fields:     event_type (Ascending), server_ts (Ascending)
```

### 11h. Files Changed

| File | Change |
|------|--------|
| `src/orchestrator/orchestrator.py` | Added `datetime` import; added `fetch_dm_upload_limit`, `count_uploads_last_24h`, `calculate_upload_budget`; modified `run()` to use dynamic budget and emit quota-check event |
| `CHANGES_AND_IMPLEMENTATION.md` | Added this section |
