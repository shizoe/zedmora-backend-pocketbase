# Zedmora System Architecture
## Video Ingestion, Hosting & Streaming Platform

**Version:** 2.0  
**Last Updated:** June 2026  
**Status:** Production

---

## 1. System Overview

Zedmora is an automated video ingestion and streaming platform. It scrapes publicly available short film content from Dailymotion source channels, re-hosts the content on the Internet Archive (archive.org) for permanent free hosting, and maintains a Firestore catalog that serves as the backend for a Netflix-style Android streaming application.

```
┌─────────────────────────────────────────────────────────────────────────┐
│                          ZEDMORA PLATFORM                               │
│                                                                         │
│  ┌──────────────┐    ┌──────────────────┐    ┌─────────────────────┐   │
│  │  Dailymotion │    │  Ingestion       │    │   Internet Archive  │   │
│  │  Source      │───►│  Pipeline        │───►│   (archive.org)     │   │
│  │  Channels    │    │  (Python/systemd)│    │   Video Hosting     │   │
│  └──────────────┘    └────────┬─────────┘    └─────────────────────┘   │
│                               │                         │               │
│                               ▼                         │               │
│                    ┌──────────────────┐                 │               │
│                    │    Firebase      │                 │               │
│                    │    Firestore     │◄────────────────┘               │
│                    │  (dailymora-     │    catalog cards written        │
│                    │   5df34)         │                                 │
│                    └────────┬─────────┘                                │
│                             │                                           │
│              ┌──────────────┼──────────────┐                           │
│              ▼              ▼              ▼                           │
│    ┌──────────────┐ ┌──────────────┐ ┌─────────────────┐              │
│    │  Admin       │ │  FastAPI     │ │  Android App    │              │
│    │  Dashboard   │ │  REST API    │ │  (Mobile + TV)  │              │
│    │  (React/Vite)│ │  (Python)    │ │  [Planned]      │              │
│    └──────────────┘ └──────────────┘ └─────────────────┘              │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Component Breakdown

### 2.1 Ingestion Pipeline (`src/orchestrator/`)

**Runtime:** Python 3.12 in a virtualenv  
**Trigger:** systemd timer — fires at 02:00, 08:00, 14:00, 20:00 UTC daily  
**Service file:** `/etc/systemd/system/zedmora-pipeline.service`  
**Timer file:** `/etc/systemd/system/zedmora-pipeline.timer`

The pipeline is the core of the platform. Each run executes the following loop:

```
for each SOURCE_CHANNEL:
  1. SCRAPE    — yt-dlp extract_flat=True → list of video IDs + URLs
  2. DEDUPLICATE — check ingestion_ledger in Firestore (skip COMPLETED)
  3. ENRICH    — yt-dlp full metadata fetch per video (title, thumbnail, tags, duration)
  4. DOWNLOAD  — yt-dlp downloads video to /tmp/current_download.mp4
  5. UPLOAD    — HTTP PUT to https://s3.us.archive.org/{identifier}/{filename}
  6. CATALOG   — write movies document to Firestore with stream_url + all metadata
  7. LEDGER    — mark video COMPLETED in ingestion_ledger
```

**Key source files:**

| File | Responsibility |
|------|---------------|
| [src/orchestrator/orchestrator.py](src/orchestrator/orchestrator.py) | Main pipeline loop, all upload + catalog logic |
| [src/orchestrator/retry_policy.py](src/orchestrator/retry_policy.py) | Tenacity retry decorator, dead-letter routing |
| [src/orchestrator/utils/events.py](src/orchestrator/utils/events.py) | Firestore `activity_log` event stream |
| [src/orchestrator/utils/metrics.py](src/orchestrator/utils/metrics.py) | Prometheus counters and histograms |
| [src/orchestrator/utils/logger.py](src/orchestrator/utils/logger.py) | Structured JSON logging via structlog |
| [src/orchestrator/api/health.py](src/orchestrator/api/health.py) | Health check endpoint |
| [src/orchestrator/services/alerts.py](src/orchestrator/services/alerts.py) | APScheduler-driven alert evaluation |
| [src/automation/dedup_predictor.py](src/automation/dedup_predictor.py) | XGBoost ML dedup (disabled — false positives on flat entries) |
| [src/automation/resource_allocator.py](src/automation/resource_allocator.py) | Dynamic inter-video delay |

**Pipeline configuration** (`app-pipeline.env`):

| Variable | Value | Purpose |
|----------|-------|---------|
| `FIREBASE_CREDENTIALS_PATH` | `credentials/dailymora-firebase-service-account.json` | Firestore auth |
| `IA_ACCESS_KEY` | `nd6wZOwhXkMBptZG` | Archive.org S3 auth |
| `IA_SECRET_KEY` | `jEUXypWdwz82qDIq` | Archive.org S3 auth |
| `IA_COLLECTION` | `opensource_movies` | Archive.org collection |
| `MAX_DAILY_UPLOADS` | `50` | Per-run upload cap |
| `INTER_VIDEO_DELAY` | `10` | Seconds between uploads |
| `LOG_LEVEL` | `info` | Structlog verbosity |

---

### 2.2 Video Hosting — Internet Archive (archive.org)

**Protocol:** S3-compatible REST API (HTTP PUT)  
**Endpoint:** `https://s3.us.archive.org/{identifier}/{filename}`  
**Auth:** `Authorization: LOW {access_key}:{secret_key}`

Each video becomes a publicly accessible Archive.org **item**:

```
Item identifier:  zedmora-{dailymotion_video_id}
                  e.g. zedmora-xai1ety

Direct MP4 URL:   https://archive.org/download/{identifier}/{video_id}.mp4
HLS playlist:     https://archive.org/download/{identifier}/{identifier}.mp4.m3u8
                  (auto-generated by Archive.org within 1–12 hours of upload)
Embed URL:        https://archive.org/embed/{identifier}
```

Archive.org generates the following derivatives automatically post-ingest:
- Multiple MP4 quality levels
- HLS adaptive playlist (`.m3u8`)
- Thumbnail sprites
- OCR/metadata indexing

**Why Archive.org:**
- No upload rate limits (Dailymotion: strict daily cap → `access_forbidden`)
- Permanent free hosting with CDN delivery
- HLS auto-generation (ExoPlayer-compatible)
- Public S3-like API requiring no SDK
- Immutable item URLs (no link rot)

---

### 2.3 Firebase (Project: `dailymora-5df34`)

**Service account:** `firebase-adminsdk-fbsvc@dailymora-5df34.iam.gserviceaccount.com`  
**SDK:** `firebase-admin==6.5.0` (Python, server-side)  
**Plan:** Spark (free) — 50K reads/day, 20K writes/day, 1 GB storage

#### Firestore Collections

**`movies`** — The content catalog consumed by the Android app

```
{
  title:               string   // "No Second Chance for Regret"
  description:         string   // full description text
  category_id:         string   // "shortfilms" (expandable)
  source_video_id:     string   // Dailymotion source ID, e.g. "xai1ety"
  archive_identifier:  string   // "zedmora-xai1ety"
  stream_url:          string   // https://archive.org/download/zedmora-xai1ety/xai1ety.mp4
  embed_url:           string   // https://archive.org/embed/zedmora-xai1ety
  thumbnail_url:       string   // 1080p thumbnail for hero/backdrop display
  thumbnail_small_url: string   // 480p thumbnail for card grid display
  duration_seconds:    number   // 2631 → format as "43 min" in UI
  view_count:          number   // Dailymotion views at time of ingestion
  tags:                string[] // ["Drama", "Dramabox", "English Sub"]
  upload_date:         string   // "20260623" (YYYYMMDD)
  created_at:          timestamp // Firestore server timestamp
}
```

**`ingestion_ledger`** — Deduplication state per source video

```
{
  status:     "COMPLETED" | "IN_PROGRESS" | "FAILED" | "BLOCKED"
  updated_at: timestamp
  error:      string? // populated on FAILED
}
Document ID = source_video_id (e.g. "xai1ety")
```

**`activity_log`** — Append-only pipeline event stream (capped at 50K docs)

```
{
  event_type:   string   // see Event Types below
  timestamp:    string   // ISO-8601
  server_ts:    timestamp
  video_id:     string?
  channel:      string?
  operation_id: string?
  extra:        map<string,string>?
}
```

**`failed_videos`** — Dead-letter queue for videos that exhausted all retries

```
{
  video_id:    string
  title:       string
  source_url:  string
  retry_count: number
  error:       string  // full traceback (4000 char limit)
  failed_at:   timestamp
}
```

#### Activity Log Event Types

| Event | Emitted When |
|-------|-------------|
| `SCRAPE_STARTED` | Channel scrape begins |
| `SCRAPE_COMPLETED` | Channel listing returned |
| `SCRAPE_FAILED` | yt-dlp failed to fetch channel |
| `VIDEO_DISCOVERED` | Entry found in channel listing |
| `VIDEO_SKIPPED` | Dedup hit or bad entry |
| `VIDEO_PROCESSING` | Pipeline begins work on video |
| `VIDEO_UPLOADED` | Successful Archive.org upload |
| `VIDEO_BLOCKED` | Reserved for content policy enforcement |
| `UPLOAD_VIA_ARCHIVE_ORG` | Upload path confirmation |
| `UPLOAD_RETRY` | Tenacity retry triggered |
| `CATALOG_CARD_WRITTEN` | Firestore movies document created |

---

### 2.4 Admin Dashboard (`frontend/`)

**Framework:** React 18 + TypeScript + Vite  
**Firebase SDK:** `firebase@10.x` (JS, client-side)  
**Served by:** Nginx at `https://zedmora.mabombebeta.com`  
**Build output:** `frontend/dist/` (static files)

The dashboard is a pipeline monitoring tool — not a content viewer. It reads from:
- `activity_log` — event timeline, upload counts
- `ingestion_ledger` — per-video status
- `failed_videos` — dead-letter inspection
- `GET /api/stats` — 24h aggregated pipeline metrics

Firebase project environment (`frontend/.env.production`):
```
VITE_FIREBASE_PROJECT_ID=dailymora-5df34
VITE_FIREBASE_API_KEY=AIzaSyAix-J7NLfwffASKKC9BlLL_voZiXLeWhc
VITE_FIREBASE_APP_ID=1:49906406146:web:d1363347a4c73f0fa7681b
```

---

### 2.5 FastAPI REST API (`src/orchestrator/api/`)

**Runtime:** Uvicorn behind Nginx  
**Service:** `zedmora-api.service`  
**Port:** 8888 (proxied via Nginx)  
**Metrics port:** 9100 (Prometheus scrape)

| Endpoint | Description |
|----------|-------------|
| `GET /health` | Liveness check + last scrape timestamps |
| `GET /api/stats` | 24h upload/block/fail counts, success rate |
| `GET /metrics` | Prometheus exposition format |

---

### 2.6 Infrastructure

**Host:** Oracle Cloud VM (Linux 6.8.0 oracle)  
**App directory:** `/srv/apps/zedmora-backend/`  
**Reverse proxy:** Nginx  
**Process manager:** systemd  
**Python env:** virtualenv at `.venv/`

**systemd services:**

| Unit | Purpose |
|------|---------|
| `zedmora-api.service` | FastAPI server (always-on) |
| `zedmora-pipeline.service` | One-shot pipeline run |
| `zedmora-pipeline.timer` | Fires pipeline at 02:00/08:00/14:00/20:00 UTC |

---

## 3. Data Flow — End to End

```
[02:00 UTC] systemd timer fires
      │
      ▼
zedmora-pipeline.service starts
      │
      ▼
orchestrator.run()
      │
      ├─► get_firestore_client()         → connect to dailymora-5df34
      │
      ├─► for each SOURCE_CHANNEL:
      │       │
      │       ├─► list_channel_videos()  → yt-dlp extract_flat=True
      │       │       returns ~500 entries {id, url}
      │       │
      │       └─► for each entry:
      │               │
      │               ├─► is_completed(db, video_id)
      │               │       COMPLETED? → skip (Firestore read)
      │               │
      │               ├─► fetch_video_metadata(video_url)
      │               │       → yt-dlp full page fetch (no download)
      │               │       → title, description, thumbnails, duration, tags
      │               │
      │               ├─► download_video(video_url)
      │               │       → yt-dlp → /tmp/current_download.mp4
      │               │
      │               ├─► upload_to_archive_org(video_id, title, description)
      │               │       → PUT https://s3.us.archive.org/zedmora-{id}/{id}.mp4
      │               │       → returns stream_url, identifier, embed_url
      │               │
      │               ├─► write_movie_card(db, ...)
      │               │       → Firestore movies.add({title, stream_url,
      │               │           thumbnail_url, duration_seconds, tags, ...})
      │               │
      │               └─► set_ledger_status(db, video_id, "COMPLETED")
      │
      └─► pipeline_complete logged (successful_uploads count)

[Android App] reads Firestore movies collection
      │
      └─► ExoPlayer.setMediaUri(stream_url)  → streams from archive.org CDN
```

---

## 4. Retry & Fault Tolerance

### Upload Retry Policy (tenacity)

```
MAX_ATTEMPTS = 3
Backoff: exponential (2s → 4s → 8s) + random jitter (0–10s)
Retryable: FailedVideoError (network timeouts, Archive.org 5xx)
Non-retryable: any other exception surfaces immediately
```

### Dead-Letter Queue

After 3 failed attempts: video written to `failed_videos` Firestore collection for manual inspection.

### Firestore Quota Guard

If Firestore returns `ResourceExhausted` (50K reads/day Spark limit exceeded):
- Pipeline exits cleanly (exit code 0)
- systemd does not record a crash
- Processing resumes at next scheduled run (quota resets midnight Pacific)

---

## 5. Observability

| Layer | Tool | Where |
|-------|------|-------|
| Structured logs | structlog (JSON) | `journalctl -u zedmora-pipeline` |
| Metrics | Prometheus client | `http://localhost:9100/metrics` |
| Event stream | Firestore `activity_log` | Dashboard / direct query |
| Crash reporting | systemd journal | `journalctl -u zedmora-*.service` |

**Key Prometheus metrics:**

| Metric | Type | Description |
|--------|------|-------------|
| `videos_uploaded_total` | Counter | Successful uploads by strategy |
| `videos_blocked_or_failed_total` | Counter | Failures by error type |
| `videos_scraped_per_channel` | Gauge | Videos found per channel |
| `upload_duration_seconds` | Histogram | End-to-end upload timing |
| `firestore_latency_seconds` | Histogram | Firestore read/write latency |

---

## 6. Security

| Concern | Mitigation |
|---------|-----------|
| Service account keys | `chmod 600`, never committed to git |
| Pipeline env file | `chmod 600 app-pipeline.env` |
| Nginx | TLS termination, proxies only to localhost |
| Firebase rules | Server-side Admin SDK bypasses client rules; client rules lock down direct access |
| Firestore | Android app reads `movies` collection only (read-only rules recommended) |

---

## 7. Source Channels

Currently configured in `orchestrator.py`:

| Channel | Handle |
|---------|--------|
| TheMorningShoot | Drama / full movies (English sub) |
| Glacier.Motion | Short films |
| Voltage.Cinema | Short films |
| Velvet.Memories | Short films |

---

## 8. Technology Stack Summary

| Layer | Technology |
|-------|-----------|
| Pipeline language | Python 3.12 |
| Video extraction | yt-dlp 2025.6.9 |
| Video hosting | Internet Archive (S3 API) |
| Database | Firebase Firestore (dailymora-5df34) |
| Pipeline API | FastAPI + Uvicorn |
| Admin frontend | React 18 + TypeScript + Vite |
| Scheduling | systemd timer |
| Retry logic | tenacity |
| Logging | structlog (JSON) |
| Metrics | Prometheus client |
| Alerting | APScheduler + Firebase |
| Server | Oracle Cloud VM / Nginx / systemd |
| Android playback | ExoPlayer / Media3 (planned) |
