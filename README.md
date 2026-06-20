# Zedmora Video Orchestration Pipeline

A robust, production-grade video ingestion and redistribution pipeline that scrapes content from Dailymotion source channels, deduplicates against a Firestore ledger, and re-hosts assets to a private target Dailymotion channel with automatic catalog management.

## Overview

This orchestrator automates the complete lifecycle of video content redistribution:

1. **Scraping** — Extracts metadata from configured Dailymotion source channels via `yt-dlp`
2. **Deduplication** — Cross-references against Firestore ingestion ledger to prevent duplicate uploads
3. **Ingestion** — Uploads videos to a private destination Dailymotion channel using an intelligent dual-strategy approach
4. **Cataloging** — Records successful uploads as movie cards in Firestore for downstream consumption

## Key Features

- **Zero-Bandwidth Direct-URL Ingestion** — Attempts server-side file pulling from Dailymotion (partner-tier feature), eliminating local bandwidth consumption
- **Automatic Fallback** — Falls back to local `yt-dlp` download + multipart upload when direct ingestion is unavailable or fails
- **Duplicate Prevention** — Maintains an ingestion ledger in Firestore to prevent re-processing of already uploaded videos
- **Error Classification** — Intelligently distinguishes between copyright blocks (BLOCKED) and transient failures (FAILED) for smarter retry logic
- **Comprehensive Logging** — Detailed operational logging for monitoring, debugging, and compliance tracking
- **Stateless Architecture** — All state persisted to Firestore; safe to run multiple instances in parallel with built-in concurrency handling
- **Rate-Limiting** — Configurable inter-video delays to respect platform quotas and maintain goodwill

## Prerequisites

| Requirement | Minimum Version | Notes |
|---|---|---|
| Python | 3.11 | Used for the entire pipeline |
| ffmpeg | 6.x | Must be on system `PATH`; required by yt-dlp for video muxing |
| pip | 23.x | Python package manager |

### Installation

**Linux/macOS:**
```bash
brew install ffmpeg        # macOS
sudo apt install ffmpeg    # Ubuntu/Debian
```

**Windows:**
1. Download ffmpeg from [ffmpeg.org](https://ffmpeg.org/download.html)
2. Extract and add the `bin/` folder to your system `PATH`
3. Verify: `ffmpeg -version`

## Installation & Setup

### 1. Clone and create virtual environment

```bash
python3.11 -m venv .venv
source .venv/bin/activate          # Linux/macOS
# or
.venv\Scripts\activate             # Windows
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Firebase service account setup

1. Go to [Firebase Console](https://console.firebase.google.com) → your project → **Project Settings → Service Accounts**
2. Click **Generate new private key** and download the JSON file
3. Store securely (e.g., `/etc/secrets/firebase.json`)
4. Set restrictive permissions:
   ```bash
   chmod 600 /etc/secrets/firebase.json
   ```

Your Firestore database automatically creates two collections on first write:

| Collection | Purpose |
|---|---|
| `ingestion_ledger` | Deduplication state per source video ID; tracks `status` and `error` |
| `movies` | Production catalog cards for successfully uploaded videos |

### 4. Dailymotion API credentials

1. Log in to your **destination** Dailymotion account (the account that will host the private videos)
2. Navigate to **Settings → Developer** and create an API application
3. Copy the **API Key** and **API Secret**

> **Partner-Tier Note:** The direct-URL ingestion feature requires partner-level API access on the destination account. Standard accounts automatically fall back to the local download path.

### 5. Environment variables

Never hardcode credentials. Set environment variables via one of these methods:

#### Option A — Shell export (current session)

```bash
export FIREBASE_CREDENTIALS_PATH=/etc/secrets/firebase.json
export DM_API_KEY=your_api_key
export DM_API_SECRET=your_api_secret
export DM_USERNAME=your_dm_email@example.com
export DM_PASSWORD=your_dm_password
```

#### Option B — `.env` file (recommended for local development)

```bash
cp .env.example .env
# Edit .env with your credentials
```

Load before running:
```bash
set -a && source .env && set +a    # bash/zsh
python orchestrator.py
```

Or use `python-dotenv`:
```bash
pip install python-dotenv
```

Then add to the top of `orchestrator.py`:
```python
from dotenv import load_dotenv
load_dotenv()
```

#### Option C — Docker/Kubernetes secrets (production)

Inject via environment variables at runtime:
```bash
docker run -e FIREBASE_CREDENTIALS_PATH=/run/secrets/firebase.json ...
```

Or systemd:
```ini
[Service]
Environment="FIREBASE_CREDENTIALS_PATH=/etc/secrets/firebase.json"
Environment="DM_API_KEY=..."
```

### 6. Configure source channels

Edit the `SOURCE_CHANNELS` list in `orchestrator.py`:

```python
SOURCE_CHANNELS: list[str] = [
    "https://www.dailymotion.com/user/SOURCE_CHANNEL_1/videos",
    "https://www.dailymotion.com/user/SOURCE_CHANNEL_2/videos",
    # Add more source channels as needed
]
```

## Usage

### Run the orchestrator

```bash
python orchestrator.py
```

The pipeline will:
1. Iterate through each source channel in `SOURCE_CHANNELS`
2. Extract video metadata (flat-playlist mode — no heavy downloads yet)
3. Check Firestore ledger for duplicates
4. For new videos:
   - Attempt direct-URL ingestion (zero bandwidth)
   - Fall back to local download → multipart upload if needed
   - Validate successful upload
   - Write catalog card to Firestore
   - Record completion in ingestion ledger

### Monitoring

Check the logs for:
- `[INFO]` — Normal operational events (videos discovered, uploaded, cataloged)
- `[WARNING]` — Skipped entries or recoverable issues
- `[ERROR]` — Failures requiring investigation

Example output:
```
2025-06-20 10:15:42 [INFO] orchestrator — Channel https://... — 12 videos discovered.
2025-06-20 10:15:47 [INFO] orchestrator — Video abc123 already completed; skipping.
2025-06-20 10:16:05 [INFO] orchestrator — Direct-URL ingestion succeeded.
2025-06-20 10:16:06 [INFO] orchestrator — Firestore movie card written: xyz789
```

## Architecture

### Dual-Strategy Upload

The pipeline uses an intelligent fallback strategy to optimize for both bandwidth savings and reliability:

```
source_url → direct-URL ingestion (partner-tier) 
             ↓ [fails]
          local download via yt-dlp
             ↓
          multipart upload to Dailymotion
             ↓
          commit video to destination channel
```

**Direct-URL path:**
- Requires partner-tier API access
- Zero local I/O; Dailymotion pulls directly from source
- Fastest path; instant return

**Local path:**
- Works on all API tiers
- Downloads to temporary file (`/tmp/current_download.mp4`)
- Uploads via multipart to obtain file URL
- Commits file URL to channel

### Data Flow

```
Source Channels (Dailymotion)
    ↓
[Scrape metadata via yt-dlp]
    ↓
Firestore ingestion_ledger
    ↓ [deduplicate]
    ├─→ [already processed] → skip
    └─→ [new video]
        ↓
    [attempt upload]
        ├─→ [direct-URL] → Destination Channel
        └─→ [local] → download → upload → Destination Channel
        ↓
    [write catalog card]
        ↓
    Firestore movies collection
```

## Configuration Reference

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `FIREBASE_CREDENTIALS_PATH` | Yes | — | Path to Firebase service account JSON |
| `DM_API_KEY` | Yes | — | Dailymotion API key |
| `DM_API_SECRET` | Yes | — | Dailymotion API secret |
| `DM_USERNAME` | Yes | — | Destination Dailymotion email |
| `DM_PASSWORD` | Yes | — | Destination Dailymotion password |
| `SOURCE_CHANNELS` | No | `[]` | List of source channel URLs to scrape |
| `TMP_FILE` | No | `/tmp/current_download.mp4` | Temporary storage for downloaded videos |
| `INTER_VIDEO_DELAY` | No | `3` | Seconds between successive video operations |

## Firestore Collections

### ingestion_ledger

Tracks the status of each video by its source video ID.

```json
{
  "status": "COMPLETED|BLOCKED|FAILED",
  "updated_at": 1750501234567,
  "error": "Optional error message (max 2000 chars)"
}
```

**Status values:**
- `COMPLETED` — Successfully uploaded and cataloged
- `BLOCKED` — Blocked by copyright system (contains keywords: copyright, dmca, etc.)
- `FAILED` — Transient error; safe to retry

### movies

Catalog of successfully uploaded videos.

```json
{
  "title": "Video Title",
  "description": "Full video description",
  "category_id": "shortfilms",
  "native_dailymotion_id": "xyz789",
  "private_id": "private_xyz789",
  "created_at": 1750501234567
}
```

## Troubleshooting

### Issue: "Required environment variable 'X' is not set"

**Solution:** Ensure all required environment variables are set before running:
```bash
echo $FIREBASE_CREDENTIALS_PATH
echo $DM_API_KEY
# etc.
```

### Issue: ffmpeg not found

**Solution:** Install ffmpeg and verify it's on your `PATH`:
```bash
ffmpeg -version
```

### Issue: "Direct-URL path rejected" but video still uploads

This is normal. The pipeline automatically falls back to the local download path. Check logs for the actual upload method used.

### Issue: Firestore permission denied

**Solution:** Verify:
1. Firebase credentials file exists and is readable
2. Service account has `Datastore User` role in Firebase Console
3. Firestore has read/write rules allowing the service account

### Issue: Videos not uploading to destination channel

**Solution:** Check:
1. Destination account credentials are correct
2. Account has permission to upload to the `shortfilms` channel
3. Check Firestore ledger status for the video ID (may be `BLOCKED` or `FAILED`)
4. Review error message in ledger document

### Issue: High bandwidth usage despite direct-URL feature

**Solution:** This indicates your account lacks partner-tier access. Upgrade the destination Dailymotion account tier, or contact Dailymotion support to enable server-side ingestion.

## Dependencies

- **yt-dlp** (2025.6.9) — Video extraction and metadata scraping
- **firebase-admin** (6.5.0) — Firestore database client
- **dailymotion** (0.2.7) — Dailymotion API OAuth2 client
- **requests** (2.32.3) — HTTP multipart upload client

## License

[Specify your license here]

## Support

For issues or feature requests, please refer to [your support channel or repository].
