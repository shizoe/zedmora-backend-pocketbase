# Zedmora Video Orchestration Platform

> Complete application and maintainer documentation  
> Repository scope: Python ingestion pipeline, FastAPI service, React dashboard, Firestore, BigQuery analytics, and Linux deployment assets.

## 1. Overview

### What the application does

Zedmora automates the ingestion and redistribution of video content. It discovers videos on configured Dailymotion source channels, prevents duplicate processing, uploads eligible videos to a private destination Dailymotion account, and creates catalog records for successful uploads.

The repository also contains an operations dashboard and supporting capabilities for retries, dead-letter handling, alerting, analytics, anomaly detection, scheduling, and adaptive resource allocation.

### Purpose and problem solved

Without Zedmora, an operator would need to inspect source channels, track previously handled videos, download and upload each asset, create catalog metadata, and diagnose failures manually. Zedmora turns that sequence into a repeatable pipeline with a persistent audit trail.

### Target users

- Content operations teams managing Dailymotion catalogs.
- Platform operators monitoring ingestion health and failures.
- Developers extending ingestion, analytics, and automation behavior.
- Site reliability engineers deploying and observing the services.

### Key features

- Metadata discovery through `yt-dlp` flat-playlist extraction.
- Firestore-backed ingestion ledger and exact duplicate prevention.
- Direct URL ingestion → zero-disk streaming pipeline (yt-dlp | FFmpeg | multipart POST) → disk-based fallback, in priority order.
- Dynamic upload budget: queries Dailymotion account limits at startup and subtracts 24-hour Firestore consumption before processing any videos.
- Rate-limit circuit breaker: `RateLimitedError` halts the pipeline cleanly (exit code 0, no dead-letter) when the Dailymotion quota is hit mid-run.
- Copyright/blocked classification separated from transient failures.
- Bounded retry policy and a Firestore dead-letter collection.
- Private Dailymotion publishing and Firestore movie-card creation.
- Structured JSON logs, Prometheus instruments, health probes, and activity events.
- React dashboard for overview, channels, videos, errors, and analytics.
- BigQuery daily, hourly, channel, and error-type aggregates.
- Optional alert, reporting, anomaly, schedule, remediation, and resource-allocation engines.

### Technology stack

| Layer | Technology |
|---|---|
| Pipeline/API | Python 3.11+ (production deployment uses 3.12) |
| HTTP API | FastAPI, Gunicorn, Uvicorn |
| Source extraction | `yt-dlp`, FFmpeg |
| Destination integration | Dailymotion SDK and REST upload endpoints |
| Operational database | Firebase Admin SDK and Google Firestore |
| Analytics warehouse | Google BigQuery |
| ML/automation | scikit-learn Isolation Forest, XGBoost, NumPy |
| Scheduling | APScheduler and systemd timers |
| Observability | structlog and Prometheus client |
| Frontend | React 18, TypeScript, Vite, Tailwind CSS |
| Client data | Firebase JS SDK, TanStack Query |
| Testing | pytest, Vitest, Testing Library, MSW |
| Edge/deployment | Nginx and systemd |

## 2. Architecture

### Architectural style

Zedmora is a client-server application built around an event-producing batch pipeline:

- The **pipeline worker** performs a finite ingestion pass and persists state in Firestore.
- The **API service** is a continuously running FastAPI application that reads Firestore and BigQuery.
- The **dashboard** is a React single-page application served at `/dashboard`.
- **Firestore** is the operational source of truth and event stream.
- **BigQuery** stores derived analytical aggregates.
- **systemd** runs the pipeline four times per day and keeps the API online.

The design is closer to a modular monolith with separate runtime processes than to microservices. Modules share Python packages and data stores, while the pipeline and API have independent process lifecycles.

```mermaid
flowchart LR
    S[Dailymotion source channels] --> Y[yt-dlp discovery]
    Y --> P[Python ingestion pipeline]
    P --> L[(Firestore ledger)]
    P --> E[(Firestore activity log)]
    P --> D[Dailymotion destination]
    P --> M[(Firestore movies)]
    P --> F[(Firestore failed videos)]
    E --> W[Warehouse aggregation]
    W --> B[(BigQuery)]
    L --> A[FastAPI service]
    E --> A
    F --> A
    B --> A
    A --> R[React dashboard]
    E -. real-time Firestore listeners .-> R
    N[Nginx] --> A
    N --> R
```

### Runtime processes

| Process | Entry point | Lifecycle | Responsibility |
|---|---|---|---|
| Pipeline | `python -m src.orchestrator.orchestrator` | One-shot | Discover, deduplicate, upload, catalog, and emit events |
| API | `src.orchestrator.api.main:app` | Continuous | Health, dashboard API, analytics API, and static SPA |
| Frontend dev server | `npm run dev` in `frontend/` | Development | Vite HMR and proxy to port 8888 |
| Production scheduler | `zedmora-pipeline.timer` | Four UTC runs/day | Starts the one-shot pipeline at 02:00, 08:00, 14:00, and 20:00 |

### Active versus available capabilities

The production pipeline directly starts the alert evaluator and uses the duplicate predictor and current resource delay. The following modules expose start functions but are **not automatically started by the current production entry point**: Firestore ingestion scheduler, resource allocator scheduler, BigQuery warehouse scheduler, anomaly scheduler, and monthly report scheduler. Wire these into a dedicated worker or startup lifecycle before relying on them in production.

The root-level `orchestrator.py` is an older, simpler standalone implementation. The systemd deployment and current advanced behavior use `src/orchestrator/orchestrator.py`.

## 3. Project Structure

```text
zedmora-backend/
|-- src/
|   |-- orchestrator/
|   |   |-- orchestrator.py          # Current ingestion entry point
|   |   |-- retry_policy.py          # Tenacity retry and dead-letter routing
|   |   |-- auto_remediation.py      # Adaptive remediation library
|   |   |-- api/
|   |   |   |-- health.py            # FastAPI app and dependency probes
|   |   |   `-- main.py              # Dashboard/analytics routes and SPA mount
|   |   |-- services/alerts.py       # Firestore rules and webhook alerts
|   |   `-- utils/
|   |       |-- events.py             # Capped Firestore event stream
|   |       |-- logger.py             # Async structured JSON logging
|   |       `-- metrics.py            # Prometheus instruments/push loop
|   |-- automation/
|   |   |-- dedup_predictor.py        # XGBoost duplicate classifier (disabled in prod)
|   |   `-- resource_allocator.py     # Delay recommendation and cost cap
|   |-- analytics/
|   |   |-- warehouse.py              # Firestore-to-BigQuery aggregation
|   |   |-- anomaly_detection.py      # Isolation Forest anomaly engine
|   |   `-- reports.py                # Monthly report/recommendation engine
|   `-- scheduler/manager.py           # Cron schedules and distributed locks
|-- frontend/
|   |-- src/
|   |   |-- pages/                     # Five routed dashboard screens
|   |   |-- hooks/                     # API and Firestore data hooks
|   |   |-- components/                # Layout, navigation, cards, UI primitives
|   |   |-- lib/                       # Firebase, QueryClient, formatting helpers
|   |   |-- types/                     # Shared frontend interfaces
|   |   `-- __tests__/                 # Component tests
|   |-- package.json                   # Frontend commands and dependencies
|   |-- vite.config.ts                 # `/dashboard` base and local API proxy
|   `-- vitest.config.ts                # jsdom test configuration
|-- tests/                              # Python unit/integration-style tests
|-- deploy/                             # systemd, Nginx, env templates, deploy script
|-- archive/
|   |-- orchestrator.legacy.py          # Archived legacy pipeline (no events; do not use)
|   `-- README.md                       # Archive capability comparison table
|-- requirements.txt                    # Pinned Python dependencies
|-- app-pipeline.env                    # Pipeline secrets and tuning (chmod 600)
|-- app-api.env                         # API service secrets (chmod 600)
|-- .env.example                        # Minimal pipeline environment template
|-- SETUP.md                            # Original concise setup notes
|-- README.md                           # Original project introduction
|-- ROADMAP.md                          # Planned work; not a runtime contract
|-- CHANGES_AND_IMPLEMENTATION.md       # Chronological audit of all production changes
`-- bare-metal-hosting-setup.md          # Host provisioning guide
```

## 4. Core Components and Modules

### Ingestion orchestrator

**File:** `src/orchestrator/orchestrator.py`

**Responsibility:** Own one complete ingestion pass.

Important functions:

| Function | Behavior |
|---|---|
| `_require` | Fails at module import when a required credential variable is absent |
| `get_firestore_client` | Initializes Firebase once and returns the Firestore client |
| `list_channel_videos` | Uses `yt-dlp` flat extraction and updates scrape metrics/health state |
| `fetch_dm_upload_limit` | `GET /me?fields=limits` to read the account's daily upload ceiling; falls back to `MAX_DAILY_UPLOADS` |
| `count_uploads_last_24h` | Counts `VIDEO_UPLOADED` events in `activity_log` where `server_ts >= now−24h` |
| `calculate_upload_budget` | Combines the API limit and 24-hour consumption into a safe slot count for this run |
| `download_video` | Disk-based fallback: downloads pre-muxed `best` stream to `TMP_FILE` |
| `_stream_to_upload_url` | Zero-disk pipeline: yt-dlp stdout → FFmpeg (fragmented MP4) stdout → `MultipartEncoder` POST |
| `upload_via_direct_url` | Asks Dailymotion to ingest the source URL server-side; re-raises `RateLimitedError` immediately |
| `upload_via_stream` | Obtains an upload slot, runs `_stream_to_upload_url`, commits the returned file URL |
| `upload_via_local_file` | Obtains an upload slot, posts `TMP_FILE` as multipart, commits the returned file URL |
| `upload_video` | Strategy dispatcher: direct URL → streaming pipeline → disk fallback |
| `_attempt_upload` | Converts errors to `BlockedVideoError` / `RateLimitedError` / `FailedVideoError`; applies retry decorator |
| `process_video` | Validates, deduplicates, uploads, catalogs, records state, and cleans up; propagates `RateLimitedError` |
| `run` | Initializes dependencies, calculates dynamic budget, exits if quota exhausted, iterates channels and videos |

Dependencies include Firestore, Dailymotion SDK, `yt-dlp`, FFmpeg (subprocess), Requests, `requests-toolbelt`, `curl_cffi`, the event/logger/metric utilities, retry policy, alert scheduler, and resource allocator.

### Retry and dead-letter policy

**File:** `src/orchestrator/retry_policy.py`

Three exception classes with distinct routing:

| Exception | Cause | Retry | Dead-letter | Ledger status |
|-----------|-------|-------|-------------|---------------|
| `BlockedVideoError` | Copyright / DMCA keyword in error text | No | No | `BLOCKED` |
| `RateLimitedError` | `"rate limit"`, `"slow down"`, or `"upload rate"` in error text | **No** | **No** | `RATE_LIMITED` |
| `FailedVideoError` | Any other transient upload or API error | Yes (3×) | Yes | `FAILED` |

- `video_upload_retry` uses Tenacity with at most three attempts, exponential waits (2 s → 4 s → 8 s), and random jitter bounded by `INTER_VIDEO_DELAY`. Only `FailedVideoError` is retried; `RateLimitedError` and `BlockedVideoError` propagate immediately.
- `send_to_dead_letter` writes exhausted failures to `failed_videos/{video_id}` with title, source URL, retry count, truncated traceback, and server timestamp.

### API and health service

**Files:** `src/orchestrator/api/health.py`, `src/orchestrator/api/main.py`

`health.py` creates the FastAPI instance. It concurrently probes Firestore and the Dailymotion API with a 400 ms timeout budget and derives `healthy`, `degraded`, or `unhealthy`.

`main.py` extends the same app with CORS, Firestore dashboard routes, BigQuery analytics routes, and a `/dashboard` static mount when `frontend/dist` exists. Firestore and BigQuery accessors are lazy so the application can start even when a dependency is temporarily unavailable.

### Activity events

**File:** `src/orchestrator/utils/events.py`

The append-only `activity_log` provides operational history and dashboard input. Twelve event types cover scraping, discovery, processing, outcomes, retry strategy, and catalog writes. Fields are truncated to keep documents below 1 KB. Every 100 writes, the module probes the cap and deletes a batch of the oldest records when necessary. The intended live cap is 50,000 documents.

At pipeline startup, before any channel scraping, `run()` writes a `SCRAPE_STARTED` event with `extra.phase = "quota_check"` containing `calculated_safe_slots`, `account_limit`, and `uploads_last_24h`. This is visible in the dashboard's live activity feed and provides an audit trail of the dynamic budget decision.

The 24-hour lookback query (`count_uploads_last_24h`) filters `activity_log` on `event_type == "VIDEO_UPLOADED"` and `server_ts >= now−24h`. This requires a composite Firestore index on `(event_type ASC, server_ts ASC)`. Firestore surfaces the index-creation URL in the query error message if the index is absent.

### Logging and metrics

**Files:** `src/orchestrator/utils/logger.py`, `src/orchestrator/utils/metrics.py`

- Logging uses structlog, context variables, a non-blocking queue, and JSON Lines output.
- Common fields include operation ID, video ID, stage, duration, status, and structured error context.
- Metrics include videos scraped, uploads by strategy, blocked/failed outcomes, upload duration, and Firestore latency.
- When `PROMETHEUS_PUSHGATEWAY_URL` is set, a daemon loop pushes the isolated registry every 60 seconds.

### Alert engine

**File:** `src/orchestrator/services/alerts.py`

Every five minutes, the active alert scheduler loads enabled `alert_rules` and evaluates:

- Error rate over one hour.
- No uploads over a configurable stall window.
- Estimated Firestore operations per minute.
- Dailymotion daily upload-limit usage.
- Dead-letter queue size.

Triggered rules update their Firestore document and optionally post a Slack (`text`) or Discord (`content`) webhook payload. Delivery failures are logged and do not stop the scheduler.

### Duplicate predictor

**File:** `src/automation/dedup_predictor.py`

The XGBoost classifier extracts deterministic numeric features from video metadata, including hashed title features. A singleton trains from synthetic examples on first use. `process_video` can skip a candidate when its predicted duplicate probability reaches the configured threshold. The exact Firestore ledger remains the authoritative duplicate check for candidates not skipped by ML.

**Production status: disabled.** `yt-dlp` flat-playlist extraction (`extract_flat: True`) returns `duration=0` and `filesize=0` for all entries. These zero values fall inside the synthetic duplicate archetype range (1–5 min, 5–50 MB) and cause 100% false-positive classification. The predictor is therefore set to `None` in `run()` and bypassed entirely. The Firestore `ingestion_ledger` is the sole deduplication authority. The module remains available for future use once real labeled data is available for training.

### Resource allocator

**File:** `src/automation/resource_allocator.py`

The allocator measures recent event load, dead-letter depth, failure rate, and time-of-day pressure. It computes a normalized load score, recommends an inter-video delay, estimates daily cost, applies a cost cap, and stores the decision in `resource_config/inter_video_delay`. The pipeline reads this stored delay after every processed video. `start_allocator_scheduler` must be started separately to refresh it automatically.

### Auto remediation

**File:** `src/orchestrator/auto_remediation.py`

`AutoRemediator` wraps operations and adapts to specific failures:

- Rate limiting increases bounded exponential backoff.
- Timeouts increase timeout duration and reduce chunk size.
- Expired OAuth invokes a supplied token refresh callback.
- Every action is written to `remediation_audit`.
- Exhaustion or uncertain cases are sent to `operator_reviews`.

This is a reusable library and is not currently called by the main upload flow.

### Ingestion scheduler

**File:** `src/scheduler/manager.py`

`IngestionScheduler` loads enabled Firestore schedules, parses five-field cron expressions with IANA time zones, and registers APScheduler jobs. Before a channel run, it transactionally obtains `ingestion_locks/{channel_id}` with a 30-minute default TTL. Locks prevent two scheduler workers from processing the same channel concurrently. The current systemd timer invokes the whole hard-coded channel list instead; this scheduler is an alternative that requires explicit bootstrap.

### Analytics warehouse and reports

**Files:** `src/analytics/warehouse.py`, `src/analytics/reports.py`

The warehouse reads `activity_log` windows and produces BigQuery rows for daily, hourly, per-channel, and per-error-type tables. It creates the dataset/tables if needed and streams aggregate rows.

The reporting module queries the previous calendar month, produces reliability, burst-pressure, channel, retry, and resource recommendations, and stores `monthly_reports/{YYYY-MM}`. Its scheduler targets the first day of each month at 00:05 UTC.

### Anomaly detector

**File:** `src/analytics/anomaly_detection.py`

The detector trains an Isolation Forest on up to 30 days of hourly warehouse data, requiring at least 48 rows. It combines model output with rule-based causes and confidence bounds, builds a causal summary, and stores detected alerts in `anomaly_alerts`. Its scheduler is available but not started by the deployed entry points.

### React dashboard

**Directory:** `frontend/src`

| Route | Page | Purpose |
|---|---|---|
| `/dashboard/` | `Overview` | 24-hour statistics and recent activity |
| `/dashboard/channels` | `ChannelMonitor` | Per-channel scrape/upload/block health |
| `/dashboard/videos` | `VideoInspector` | Ledger search and status filtering |
| `/dashboard/errors` | `ErrorLog` | Dead-letter review and retry action |
| `/dashboard/analytics` | `Analytics` | BigQuery trend and distribution charts |

`App.tsx` supplies the QueryClient, browser router, shared layout, and error boundary. Overview/channel/error live data is read directly from Firestore through snapshot listeners; video inspection, retry, and analytics use the FastAPI endpoints. TanStack Query caches HTTP results and invalidates affected queries after mutations.

## 5. Data Flow and Component Interaction

### Normal ingestion flow

1. systemd starts `python -m src.orchestrator.orchestrator`.
2. Import-time configuration validates Firebase and Dailymotion credentials.
3. `run()` returns early if `SOURCE_CHANNELS` is empty.
4. The worker initializes Firestore, authenticates the Dailymotion client, configures the event emitter, and starts the alert scheduler.
5. **Dynamic budget check (once per run):** `calculate_upload_budget()` calls `GET /me?fields=limits` on Dailymotion and counts `VIDEO_UPLOADED` events in `activity_log` for the last 24 hours. The remaining headroom (`upload_budget`) is written to `activity_log` and used as the cap for this run. If `upload_budget == 0`, the pipeline logs `pipeline_quota_exhausted` and exits cleanly (code 0) without touching any video.
6. For each source channel, `yt-dlp` fetches a flat metadata playlist without downloading any media.
7. Scrape and discovery events are appended to `activity_log`.
8. The ML duplicate predictor is **disabled** in production (see Duplicate predictor section). The Firestore ledger is the sole deduplication check.
9. The ledger skips an entry whose status is already `COMPLETED`.
10. The worker writes `IN_PROGRESS` to the ledger and attempts upload via three strategies in order:
    - **Direct URL ingestion** — `POST /me/videos` with the source URL; Dailymotion pulls the file server-side (zero local I/O).
    - **Streaming pipeline** — `yt-dlp --hls-use-mpegts -o -` piped into `ffmpeg -movflags frag_keyframe+empty_moov` piped into `MultipartEncoder`; the fragmented MP4 streams directly to a Dailymotion upload slot with no temp file written.
    - **Disk fallback** — `yt-dlp` downloads to `/tmp/current_download.mp4` (or private tmpfs under systemd `PrivateTmp`); Requests posts it to the upload slot.
11. If the Dailymotion API returns a rate-limit error at any point, `RateLimitedError` propagates immediately — no retry, no dead-letter. The ledger is marked `RATE_LIMITED` and both channel and video loops break. The pipeline exits with code 0; remaining videos are left for the next scheduled run.
12. Transient failures are retried up to three times; a rights-related failure is marked `BLOCKED`; exhausted transient failures become `FAILED` and enter `failed_videos`.
13. Success writes a `movies` catalog card and changes the ledger to `COMPLETED`.
14. The temporary file is deleted in `finally`, regardless of outcome.
15. The worker sleeps for the current Firestore-configured delay before the next entry.

### Dashboard flow

1. Nginx serves/proxies the application and `/dashboard` loads the Vite bundle.
2. Firebase hooks subscribe to `activity_log` and `failed_videos`; Firestore pushes changes in real time.
3. The UI derives 24-hour stats and channel metrics client-side from recent events.
4. Video search calls `GET /api/videos`; analytics charts call `/api/analytics/*`.
5. Retrying calls `POST /api/retry`, which deletes both the dead-letter and ledger documents.
6. The next pipeline pass sees the video as new and processes it again.

### Analytics flow

1. Warehouse jobs read ISO-timestamped Firestore activity events.
2. Pure aggregation functions count outcomes and calculate success rates.
3. Rows are streamed into BigQuery aggregate tables.
4. FastAPI runs bounded queries against those tables.
5. TanStack Query returns cached loading/error/data state to the Analytics page.

## 6. API and Interface Documentation

FastAPI generates OpenAPI documentation at `/docs` by default. In production, Nginx exposes it below the `/api/` proxy as configured by the host routing.

### Endpoints

| Method | Path | Input | Output |
|---|---|---|---|
| `GET` | `/health` | None | Dependency health and last in-process scrape timestamps |
| `GET` | `/api/stats` | None | 24-hour counts, rate, and total events |
| `GET` | `/api/channels` | None | 24-hour metrics grouped by channel |
| `GET` | `/api/videos` | `video_id`, `status`, `limit=1..200` | Ledger entries |
| `GET` | `/api/errors` | `limit=1..500` | Dead-letter entries |
| `POST` | `/api/retry` | JSON `video_ids` array | Number requeued; maximum 50 IDs |
| `GET` | `/api/analytics/daily` | `days=1..365` | Daily BigQuery aggregates |
| `GET` | `/api/analytics/hourly` | `hours=1..168` | Hourly BigQuery aggregates |
| `GET` | `/api/analytics/by-channel` | `days=1..365` | Channel totals and average success |
| `GET` | `/api/analytics/by-error-type` | `days=1..365` | Error counts and average percentages |

### Examples

```bash
curl http://localhost:8888/health
curl "http://localhost:8888/api/videos?status=FAILED&limit=20"
curl "http://localhost:8888/api/analytics/daily?days=30"
curl -X POST http://localhost:8888/api/retry \
  -H "Content-Type: application/json" \
  -d '{"video_ids":["x123","x456"]}'
```

Example health response:

```json
{
  "status": "healthy",
  "last_successful_scrape_per_channel": {"channel-a": "2026-06-22T08:00:00+00:00"},
  "connectivity": {"firestore": "OK", "dailymotion_api": "OK"}
}
```

Example retry response:

```json
{"retried": 2}
```

### Authentication and failure semantics

The repository currently implements **no HTTP authentication or authorization**. CORS restricts browser origins but is not an access-control mechanism. Firestore-backed endpoints often return empty data or an `error` field when a dependency is unavailable instead of an HTTP 5xx response. BigQuery endpoints also return `[]` on query errors. Clients must distinguish empty data from service failure where the response exposes an error marker.

## 7. Business Logic Explanation

### Deduplication

Deduplication has two layers:

1. The predictive classifier estimates duplicate probability from metadata and can avoid a Firestore read.
2. `ingestion_ledger/{source_video_id}` is checked for exact status `COMPLETED`.

Only `COMPLETED` is permanently skipped by the ledger. A failed record is eligible when explicitly requeued by deleting its ledger/dead-letter records through the retry API.

### Upload strategy

Three strategies are tried in priority order within `upload_video()`:

| Priority | Strategy | Local I/O | Description |
|----------|----------|-----------|-------------|
| 1 | **Direct URL ingestion** | None | `POST /me/videos` with source URL; Dailymotion pulls the file server-side. Requires partner-tier API access. |
| 2 | **Streaming pipeline** | None | `yt-dlp --hls-use-mpegts -o -` → `ffmpeg -c copy -f mp4 -movflags frag_keyframe+empty_moov pipe:1` → `MultipartEncoder` streaming POST → commit. Upload begins while the download is in progress; no temp file is ever written. |
| 3 | **Disk fallback** | `~500 MB` write | `yt-dlp` downloads `best` pre-muxed stream to `TMP_FILE`; standard multipart POST; commit. Used when the streaming pipeline fails. |

`RateLimitedError` raised by any strategy propagates immediately through `_attempt_upload` → `process_video` → `run()` without triggering retries, dead-letter writes, or further downloads.

Destination video parameters make the item published but private and request fields including ID and private ID. Catalog cards use category `shortfilms`.

### Error classification

An exception is permanent/blocked when its lowercased text contains `copyright`, `content_owner`, `blocked`, `dmca`, or `takedown`. All other upload exceptions become transient failures. This keyword approach is explicit but depends on upstream error wording.

### Validation and transformation rules

- A video must have both an ID and URL; otherwise it is skipped.
- Missing titles become `Untitled`; descriptions become empty strings.
- Ledger errors are truncated to 2,000 characters.
- Dead-letter errors are truncated to 4,000 characters.
- API error previews are truncated to 200 or 500 characters.
- Activity fields are length-limited and `extra` accepts at most five keys.
- API retry requests process at most the first 50 IDs.
- API video limits are 1-200; error limits are 1-500.

### Resource allocation

Load metrics are normalized and combined into a score. Higher queue/failure/traffic pressure leads to a shorter recommended delay, while cost estimation can impose a slower delay. Decisions persist both the chosen delay and explanatory metadata, keeping the worker stateless between runs.

## 8. Database Design

### Firestore collections

Firestore is schemaless; the following shapes are enforced by application code.

| Collection | Document ID | Key fields | Purpose |
|---|---|---|---|
| `ingestion_ledger` | Source video ID | `status`, `updated_at`, `error?` | Idempotency and outcome state |
| `movies` | Auto ID | `title`, `description`, `category_id`, Dailymotion IDs, `created_at` | Successful catalog |
| `activity_log` | Auto ID | `event_type`, ISO `timestamp`, server timestamp, optional context | Operational event stream |
| `failed_videos` | Source video ID | title, URL, retry count, error, `failed_at` | Dead-letter queue |
| `alert_rules` | Rule ID | condition, enabled, threshold, webhook, last trigger | Alert configuration/state |
| `resource_config` | `inter_video_delay` | delay and decision metadata | Adaptive worker pacing |
| `ingestion_schedules` | Schedule ID | channel, cron, timezone, enabled | Optional channel scheduling |
| `ingestion_locks` | Channel ID | worker, acquired/expiry timestamps | Distributed mutual exclusion |
| `remediation_audit` | Auto ID | remediation action/context | Automated action audit |
| `operator_reviews` | Auto ID | exhausted/uncertain failure context | Human review queue |
| `monthly_reports` | `YYYY-MM` | summary, recommendations, aggregate arrays | Monthly report archive |
| `anomaly_alerts` | Derived ID | metrics, causes, confidence, summary | Detected anomalies |

Example ledger document:

```json
{
  "status": "COMPLETED",
  "updated_at": "<Firestore server timestamp>"
}
```

Example activity event:

```json
{
  "event_type": "VIDEO_UPLOADED",
  "timestamp": "2026-06-22T08:15:12.531+00:00",
  "server_ts": "<Firestore server timestamp>",
  "video_id": "x123",
  "channel": "source-channel",
  "extra": {"dm_id": "x999"}
}
```

### BigQuery dataset

Dataset: `zedmora_analytics`

| Table | Primary time dimension | Measures/dimensions |
|---|---|---|
| `analytics_daily` | `date` | events, uploaded, blocked, scrape failures, retries, success rate |
| `analytics_hourly` | `hour_ts` | Same measures at hourly resolution |
| `analytics_by_channel` | `date`, `channel` | scrapes, discovered, uploaded, blocked, success rate |
| `analytics_by_error_type` | `date`, `error_type` | count and percentage |

There are no relational foreign keys. Source video IDs correlate ledger, activity, and failed-video records; Dailymotion destination IDs correlate movie cards with the external platform.

## 9. Setup and Installation

### Prerequisites

- Python 3.11 or newer (production uses 3.12).
- Node.js and npm compatible with the checked-in lock file.
- FFmpeg 4.4 or newer on `PATH` (`/usr/bin/ffmpeg` on the production host).
- `curl_cffi` Python package (listed in `requirements.txt`): required by `yt-dlp` for browser TLS impersonation when fetching Dailymotion HLS manifests. Without it every video extraction fails with "No video formats found."
- A Firebase project, Firestore database, and service-account JSON key.
- Dailymotion application and destination-account credentials.
- Optional: a GCP project with BigQuery permissions.
- **Firestore composite index** on `activity_log`: fields `event_type ASC, server_ts ASC`. Required for the 24-hour upload consumption lookback. Firestore will provide the creation URL in the first query error if the index is missing.

### Backend setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Populate these required variables in the shell or an environment loader:

| Variable | Required by | Purpose |
|---|---|---|
| `FIREBASE_CREDENTIALS_PATH` | Pipeline | Firebase service-account JSON path |
| `GOOGLE_APPLICATION_CREDENTIALS` | API/BigQuery | Google application-default credentials path |
| `DM_API_KEY` | Pipeline | Dailymotion app key |
| `DM_API_SECRET` | Pipeline | Dailymotion app secret |
| `DM_USERNAME` | Pipeline | Destination account login |
| `DM_PASSWORD` | Pipeline | Destination account password |
| `MAX_DAILY_UPLOADS` | Pipeline | Proactive upload cap per run (default `96` partner / `15` standard). Acts as a ceiling on the dynamic budget even when the API reports a higher limit. Set in `app-pipeline.env`. |
| `INTER_VIDEO_DELAY` | Pipeline | Seconds between video operations (default `30`). Read by both `orchestrator.py` and `retry_policy.py`. |
| `HEALTH_PORT` | Optional | Sidecar health port; default `8888` |
| `SKIP_HEALTH_SERVER` | Production pipeline | Avoid collision with the standalone API service |
| `CORS_ALLOWED_ORIGINS` | Optional API | Extra comma-separated browser origins |
| `PROMETHEUS_PUSHGATEWAY_URL` | Optional pipeline | Periodic metric destination |

The code does not automatically load `.env`; export its contents with your shell, use a process manager `EnvironmentFile`, or add a local dotenv launcher.

Configure source channels in `SOURCE_CHANNELS` inside `src/orchestrator/orchestrator.py`. It is currently a code constant, not an environment variable.

**Firebase Admin bootstrap:** `src/orchestrator/api/main.py` calls `_init_firebase_admin()` at module-load time before any request handler runs. This function reads `FIREBASE_CREDENTIALS_PATH` (or `GOOGLE_APPLICATION_CREDENTIALS`) from the environment and calls `firebase_admin.initialize_app()`. A `if _firebase_admin._apps: return` guard prevents double-initialisation on gunicorn worker forks. This means the API and pipeline processes each maintain an independent Firebase Admin instance and both work correctly without coordination.

### Frontend setup

```powershell
Set-Location frontend
npm ci
Copy-Item .env.example .env.local
npm run dev
```

Fill all `VITE_FIREBASE_*` settings in `.env.local`. The Vite server listens on port 5173 and proxies `/api` and `/health` to `http://localhost:8888`.

### Run locally

Terminal 1, API:

```powershell
.\.venv\Scripts\python.exe -m uvicorn src.orchestrator.api.main:app --host 127.0.0.1 --port 8888 --reload
```

Terminal 2, dashboard:

```powershell
npm --prefix frontend run dev
```

Terminal 3, one pipeline pass after setting credentials/channels:

```powershell
$env:SKIP_HEALTH_SERVER = "true"
.\.venv\Scripts\python.exe -m src.orchestrator.orchestrator
```

Open `http://localhost:5173/dashboard/`.

### Production deployment

The intended Ubuntu deployment is described by `deploy/deploy.sh`:

1. Validate user, Python 3.12, Node, npm, Git, credentials, and env files.
2. Fetch/clone the configured branch.
3. Create/update the virtual environment and install Python dependencies.
4. Run `npm ci` and build `frontend/dist`.
5. Install/restart systemd API and pipeline timer units.
6. Install and validate Nginx configuration.
7. Smoke-test `http://127.0.0.1:8888/health`.

The deploy script performs destructive Git synchronization (`reset --hard` and `clean`) on the server checkout; keep secrets only in its explicitly excluded paths.

## 10. Usage Guide

### Operator workflow

1. Add source channel URLs and deploy.
2. Start a manual pipeline pass or wait for the systemd timer.
3. Use Overview to inspect recent throughput and activity.
4. Use Channel Monitor to identify inactive or highly blocked channels.
5. Use Video Inspector to search by source ID and filter ledger status.
6. Use Error Log to inspect exhausted failures.
7. Fix the upstream or credential problem, select failed videos, and retry them.
8. Use Analytics to compare daily/hourly trends and channel/error distributions after warehouse jobs have populated BigQuery.

### Common operational commands

```bash
sudo systemctl status zedmora-api
sudo systemctl list-timers zedmora-pipeline.timer
sudo systemctl start zedmora-pipeline.service
sudo journalctl -u zedmora-pipeline -f
sudo journalctl -u zedmora-api -f
curl -s http://127.0.0.1:8888/health
```

## 11. Testing

### Python tests

The pytest suite covers warehouse aggregation, schedules and locks, retries and health, resource allocation, observability, fault tolerance, events and alerts, duplicate prediction, remediation, and anomaly detection.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Most tests use fake Firestore/BigQuery collaborators or mocks; they do not require production credentials.

### Frontend tests

Vitest uses jsdom, Testing Library, and mocked Firebase modules. Component tests cover all five pages.

```powershell
npm --prefix frontend test
npm --prefix frontend run lint
npm --prefix frontend run build
```

## 12. Error Handling and Edge Cases

| Condition | Handling |
|---|---|
| Required pipeline env missing | Immediate `EnvironmentError` during import |
| Empty source channel list | Warning and clean return without initializing dependencies |
| Dailymotion limits API unavailable | `fetch_dm_upload_limit` logs warning, falls back to `MAX_DAILY_UPLOADS` |
| Firestore 24h lookback index absent | `count_uploads_last_24h` logs warning with index URL, falls back to 0 (optimistic) |
| Dynamic budget exhausted at startup | `pipeline_quota_exhausted` warning logged; pipeline exits cleanly (code 0); no videos touched |
| Scrape failure | `SCRAPE_FAILED`, structured error, continue to next channel |
| Entry missing ID or URL | Skip and emit `VIDEO_SKIPPED` |
| Existing completed ledger entry | Skip without upload |
| ML predictor enabled (future) | Skip before exact ledger read; currently disabled — predictor is `None` |
| Direct ingestion unsupported | Fall through to streaming pipeline |
| Streaming pipeline fails | `upload_stream_failed_falling_back_to_disk` warning; fall through to disk download |
| Copyright/DMCA wording in exception | Mark `BLOCKED`; no retry/dead-letter |
| Rate-limit wording in exception | `RateLimitedError` raised immediately; no retry; ledger marked `RATE_LIMITED`; pipeline breaks all loops; exits code 0 |
| Dynamic budget cap reached mid-run | `pipeline_upload_cap_reached` warning; same clean exit as rate limit |
| Transient upload error | Retry up to 3×; then mark `FAILED` and dead-letter |
| Temporary file remains after error | Deleted in `finally` |
| Firestore unavailable in API | Empty/default response, sometimes with `firestore_unavailable` |
| BigQuery unavailable/query fails | Empty analytics list |
| Webhook failure | Warning only; scheduler continues |
| Distributed lock held | Optional scheduler returns `skipped` |
| Unknown schedule timezone | Warning and UTC fallback |
| Dashboard rendering exception | React error boundary replaces the failed view |

Important edge cases for maintainers:

- `record_scrape` state is process-local. With two Gunicorn workers, API workers do not share the pipeline worker's in-memory timestamps; production health may therefore show an empty scrape map.
- Direct Firestore browser listeners require correctly configured Firestore Security Rules and indexes, especially `orderBy` queries.
- The keyword-based blocked and rate-limit classifiers can produce false positives/negatives when upstream error messages change wording.
- A direct URL attempt catches every exception before fallback, so its rejection reason is visible only at debug level.
- The ML predictor is trained on synthetic data; `yt-dlp` flat extraction returns `duration=0`/`filesize=0` which causes 100% false positives — the predictor is disabled in production and should only be re-enabled with labeled real data.
- The 24-hour lookback counts `VIDEO_UPLOADED` events in `activity_log`, not `COMPLETED` entries in `ingestion_ledger`. If activity events were purged or the collection was cleared, the budget calculation will be optimistic. The circuit breaker still applies as a hard backstop.
- Under `systemd PrivateTmp=yes`, the pipeline's `/tmp/current_download.mp4` lives in a private tmpfs mount invisible from the host's `/tmp`. This is expected behavior — the file is accessible within the pipeline process.
- The streaming pipeline (`_stream_to_upload_url`) starts the HTTP POST before the download is complete. If Dailymotion's upload endpoint times out before the full video is transferred, the POST will fail and the pipeline falls through to the disk download path.

## 13. Security Considerations

### Existing protections

- Credentials are supplied through environment files and ignored secret paths.
- Production systemd units use `NoNewPrivileges`, private temporary storage, filesystem protection, and limited writable paths.
- Nginx denies dotfiles, applies request limits, and restricts the configured metrics location to loopback.
- Uploaded videos are marked private.
- Activity events bound field size and avoid placing titles/URLs in Prometheus labels.
- Retry batches are capped to limit Firestore mutation size.

### Required deployment controls

- Protect service-account JSON and env files with owner-only permissions.
- Apply least-privilege Firebase IAM and Firestore Security Rules.
- Terminate TLS at Nginx and redirect HTTP to HTTPS.
- Restrict Dailymotion scopes to those actually required.
- Treat Slack/Discord webhook URLs as secrets.
- Configure log retention and prevent tracebacks from exposing credentials.
- Back up Firestore and define BigQuery retention/partitioning policies.

### Current security gaps

- FastAPI endpoints, including destructive retry, have no authentication.
- The frontend directly reads Firestore and implements no Firebase Authentication.
- CORS is not authorization and non-browser clients can call the API.
- `/health` is deliberately public and reveals dependency availability.
- API query exceptions are swallowed, which reduces information leakage but can conceal attacks or outages from clients.

Before exposing the service publicly, add identity-aware authentication, role checks for retry operations, restrictive Firestore rules, request/audit logging, and CSRF protection if cookie-based authentication is chosen.

## 14. Extensibility and Future Improvements

### Adding a new activity event

1. Add the value to `EventType`.
2. Emit it at the appropriate state transition.
3. Update warehouse aggregations and dashboard types if it affects metrics.
4. Add event, aggregate, API, and UI tests.

### Adding an API endpoint

1. Add the route to `api/main.py` before the static mount.
2. Define Pydantic request/response models.
3. Keep query bounds explicit and return meaningful HTTP failures.
4. Add a frontend hook/type if consumed by React.
5. Add authorization before introducing new mutations.

For production API routes that depend on Firestore, first centralize Firebase Admin initialization so API startup fails visibly when credentials are missing instead of returning empty dashboard data.

### Adding a dashboard page

1. Create the page under `frontend/src/pages`.
2. Add hooks/types and a route in `App.tsx`.
3. Add a Navigation entry.
4. Add loading, empty, failure, and populated-state tests.

### Adding an upload provider

Extract the Dailymotion functions behind a provider interface with methods for authentication, direct ingestion, local upload, and commit. Preserve the orchestrator's outcome contract (`id`, optional `private_id`) so ledger and catalog logic remain unchanged.

### Recommended improvements

- Move source-channel configuration from code constant to validated environment variable or Firestore `ingestion_schedules`.
- Authenticate API users and use role-based authorization for retries and configuration.
- Remove direct browser Firestore access or secure it with Firebase Authentication and strict rules.
- Replace swallowed API exceptions with structured error responses and server-side correlation IDs.
- Persist scrape health in Firestore so it works across processes and Gunicorn workers.
- Bootstrap warehouse, allocator, anomaly, report, and optional ingestion schedulers in explicit dedicated services.
- Reconcile Prometheus deployment configuration with the actual registry exposure; the code currently supports Pushgateway, while Nginx references `/metrics`.
- Add idempotent uniqueness for movie cards to prevent duplicate catalog records after partial failures.
- Replace keyword-based error classification with typed Dailymotion SDK error codes to eliminate false positives/negatives when upstream messages change wording.
- Train the duplicate predictor on labeled production data and re-enable it with a fail-open feature flag.
- Partition/cluster BigQuery tables and prevent duplicate aggregate inserts on reruns.
- Add end-to-end tests against Firebase/BigQuery emulators or disposable projects.
- Create the composite Firestore index on `activity_log (event_type ASC, server_ts ASC)` before the first successful upload to avoid the optimistic fallback in the budget lookback.

## 15. Summary

Zedmora is an operations-focused video ingestion platform. Its one-shot pipeline discovers Dailymotion content, applies Firestore-backed exact deduplication, queries its own account limits at startup to compute a safe upload budget, then uploads eligible videos through a three-tier strategy (direct URL → zero-disk streaming pipeline → disk fallback). A circuit breaker ensures rate-limit errors halt the pipeline cleanly rather than crashing. Outcomes are recorded durably in Firestore and exposed through events, analytics, and a React dashboard.

Firestore connects most components: it is the ledger, catalog, event stream, dead-letter queue, and configuration store. BigQuery provides longer-term aggregates. FastAPI supplies health and query interfaces, while the frontend combines HTTP queries with real-time Firestore subscriptions. systemd and Nginx provide the production process and edge layer.

For a new maintainer, the critical path is `src/orchestrator/orchestrator.py` -> Firestore/Dailymotion -> `src/orchestrator/api/main.py` -> `frontend/src`. Advanced automation modules are implemented and tested, but several require deliberate runtime wiring before they become active production behavior.
