# Setup & Execution Guide

## 1. Prerequisites

| Requirement | Minimum version |
|---|---|
| Python | 3.11 |
| ffmpeg | 6.x (must be on system PATH — used by yt-dlp for muxing) |
| pip | 23.x |

Install ffmpeg on Linux/Mac: `brew install ffmpeg` or `sudo apt install ffmpeg`
Install ffmpeg on Windows: download from https://ffmpeg.org/download.html and add the `bin/` folder to your PATH.

---

## 2. Python environment

```bash
python3.11 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

---

## 3. Firebase service account

1. Open [Firebase Console](https://console.firebase.google.com) → your project → **Project Settings → Service Accounts**.
2. Click **Generate new private key** and download the `.json` file.
3. Store it somewhere safe on the server (e.g. `/etc/secrets/firebase.json`).
4. Set permissions so only your OS user can read it: `chmod 600 /etc/secrets/firebase.json`

Your Firestore database must have two collections (they are created automatically on first write):

| Collection | Purpose |
|---|---|
| `ingestion_ledger` | Deduplication state per source video ID |
| `movies` | Production catalog cards for successfully uploaded videos |

---

## 4. Dailymotion API credentials

1. Log in to the **destination** Dailymotion account (the one that will host the videos).
2. Go to **Settings → Developer** and create an API application.
3. Copy the **API Key** and **API Secret**.

> **Partner API note:** The zero-bandwidth *direct-URL ingestion* path (where Dailymotion pulls the file server-to-server) requires partner-level API access on the destination account. If your account does not have this tier, the pipeline automatically falls back to the local download → multipart upload path, which works on all API tiers.

---

## 5. Environment variables

**Never hardcode credentials in source files.** Set the variables one of these ways:

### Option A — shell export (current session only)

```bash
export FIREBASE_CREDENTIALS_PATH=/etc/secrets/firebase.json
export DM_API_KEY=xxxxxxxxxxxxxxxx
export DM_API_SECRET=xxxxxxxxxxxxxxxx
export DM_USERNAME=you@example.com
export DM_PASSWORD=your_password
```

### Option B — `.env` file with a loader (recommended for local dev)

```bash
cp .env.example .env
# Edit .env and fill in real values — never commit this file to git.
```

Then load it before running:

```bash
set -a && source .env && set +a    # bash/zsh
python orchestrator.py
```

Or use `python-dotenv`:

```bash
pip install python-dotenv
```

And add at the very top of `orchestrator.py`:

```python
from dotenv import load_dotenv
load_dotenv()
```

### Option C — systemd / Docker secrets (production)

Inject via `Environment=` in a systemd unit file, or via Docker `--env-file` /
`--secret` flags. Never bake secrets into container images.

---

## 6. Configure source channels

Open `orchestrator.py` and populate the `SOURCE_CHANNELS` list:

```python
SOURCE_CHANNELS: list[str] = [
    "https://www.dailymotion.com/user/HANDLE_ONE/videos",
    "https://www.dailymotion.com/user/HANDLE_TWO/videos",
]
```

---

## 7. Run the pipeline

```bash
python orchestrator.py
```

Logs are written to stdout. Run with `tee` to capture them:

```bash
python orchestrator.py 2>&1 | tee pipeline_$(date +%Y%m%d_%H%M%S).log
```

---

## 8. Automate with cron

```cron
# Run every day at 03:00 AM
0 3 * * *  cd /srv/zedmora && .venv/bin/python orchestrator.py >> /var/log/zedmora.log 2>&1
```

---

## 9. Firestore ledger document schema

`ingestion_ledger/{source_video_id}`:

```json
{
  "status": "COMPLETED | IN_PROGRESS | FAILED | BLOCKED",
  "updated_at": "<server timestamp>",
  "error": "<traceback string, only on FAILED/BLOCKED>"
}
```

`movies/{auto_id}`:

```json
{
  "title": "Video title",
  "description": "Original description",
  "category_id": "shortfilms",
  "native_dailymotion_id": "x1a2b3c",
  "private_id": "k1AbcDefGhi",
  "created_at": "<server timestamp>"
}
```

---

## 10. Security checklist

- [ ] `.env` is in `.gitignore`
- [ ] Firebase JSON key has `chmod 600` permissions
- [ ] Dailymotion API app scope is limited to `manage_videos` only
- [ ] `/tmp/current_download.mp4` is deleted after each video (the script handles this in a `finally` block)
- [ ] Firestore security rules restrict write access to your service account only
