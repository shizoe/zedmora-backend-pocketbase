# Internet Archive Migration Guide
## Replacing Dailymotion with Archive.org for Video Hosting

---

## 1. Why We Switched

The pipeline previously uploaded videos to a private Dailymotion destination channel. This proved unworkable in production:

| Issue | Detail |
|-------|--------|
| **Strict rate limits** | `access_forbidden: You reached your upload rate limit, please slow down.` on every run |
| **Opaque quota** | Dailymotion's API does not expose the daily upload count limit — only per-video size/duration caps |
| **No partner-tier relief** | Even `partner: true` accounts hit the same ingest rate limiter |
| **Zero successful uploads** | After multiple test runs, no video was ever successfully delivered to users |

**Archive.org** (Internet Archive) resolves every one of these:

| Property | Archive.org |
|----------|-------------|
| Rate limits | None per-account |
| Programmatic upload | S3-compatible PUT API (no SDK needed) |
| ExoPlayer support | Direct MP4 URL available immediately; HLS/DASH auto-generated within 1–12 h |
| Content organization | Collections, subjects, metadata |
| Cost | Free, forever |
| Android TV support | Yes — direct URL streams work with `SimpleExoPlayer` / `Media3` |

---

## 2. Architecture Before vs After

### Before (Dailymotion)

```
yt-dlp (source channel)
  └─► Firestore dedup check
        └─► Dailymotion /file/upload (get upload slot)
              └─► [Strategy 1] Direct URL ingestion (DM pulls from source)
              └─► [Strategy 2] yt-dlp | FFmpeg | MultipartEncoder → upload slot
              └─► [Strategy 3] yt-dlp → disk → multipart POST
                    └─► Dailymotion /me/videos commit (private_id, dm_id)
                          └─► Firestore movies card (native_dailymotion_id, private_id)
```

### After (Archive.org)

```
yt-dlp (source channel)
  └─► Firestore dedup check
        └─► yt-dlp → /tmp/current_download.mp4
              └─► PUT https://s3.us.archive.org/{identifier}/{filename}
                    └─► Firestore movies card (archive_identifier, stream_url, embed_url)
```

Simpler by design: Archive.org has no rate limits, so the three-tier upload strategy and circuit breaker are gone. The pipeline now has a clear two-step inner loop: **download → upload**.

---

## 3. Archive.org Credentials Setup

### 3.1 Create a Free Account

1. Go to [https://archive.org/account/signup](https://archive.org/account/signup)
2. Verify your email address.

### 3.2 Get S3-like API Keys

1. Log in and visit: [https://archive.org/account/s3.php](https://archive.org/account/s3.php)
2. Click **Generate new keys**.
3. Copy the **Access Key** and **Secret Key**.

> Without keys the pipeline uploads anonymously. Anonymous uploads work but items may be placed in a temporary collection and could be rate-throttled during high-volume runs.

### 3.3 Add Keys to app-pipeline.env

```ini
IA_ACCESS_KEY=your_access_key_here
IA_SECRET_KEY=your_secret_key_here
IA_COLLECTION=opensource_movies
```

Restart the pipeline service after editing:

```bash
sudo systemctl restart zedmora-pipeline.timer
```

---

## 4. Firestore Schema Changes

### `movies` collection (updated)

| Field | Type | Description |
|-------|------|-------------|
| `title` | string | Video title from source channel |
| `description` | string | Video description |
| `category_id` | string | e.g. `"shortfilms"` |
| `source_video_id` | string | Original Dailymotion source video ID |
| `archive_identifier` | string | Archive.org item ID (`zedmora-{video_id}`) |
| `stream_url` | string | Direct MP4 URL — playable immediately in ExoPlayer |
| `embed_url` | string | `https://archive.org/embed/{identifier}` for web |
| `created_at` | timestamp | Firestore server timestamp |

**Removed fields** (no longer relevant):
- `native_dailymotion_id`
- `private_id`

### HLS URL (async, not stored)

Archive.org auto-generates HLS derivatives after ingest. The URL pattern is:

```
https://archive.org/download/{archive_identifier}/{archive_identifier}.mp4.m3u8
```

This is available within 1–12 hours of upload. The Android app should check for HLS availability and fall back to `stream_url` (direct MP4) if not yet ready.

### `ingestion_ledger` collection (unchanged)

The ledger uses `source_video_id` as the document key — no change required. The `RATE_LIMITED` status is no longer written (no more rate limit circuit breaker), but existing documents with that status are harmless.

### Required Firestore Indexes

The composite index for the 24-hour budget lookback has been removed (no longer needed). The only remaining query against `activity_log` is the prune check, which uses `.limit()` only — no composite index required.

---

## 5. ExoPlayer Integration (Android / Android TV)

### 5.1 Firestore Data Model in Kotlin

```kotlin
data class MovieCard(
    val id: String = "",
    val title: String = "",
    val description: String = "",
    val categoryId: String = "",
    val sourceVideoId: String = "",
    val archiveIdentifier: String = "",
    val streamUrl: String = "",         // use this for playback
    val embedUrl: String = "",
    val createdAt: Timestamp? = null,
) {
    // HLS URL becomes available 1–12 h after upload.
    // Use as primary source when available; fall back to streamUrl.
    val hlsUrl: String get() =
        "https://archive.org/download/$archiveIdentifier/$archiveIdentifier.mp4.m3u8"
}
```

### 5.2 Fetching the Catalog

```kotlin
// Fetch movies from Firestore
val db = FirebaseFirestore.getInstance()

db.collection("movies")
    .orderBy("created_at", Query.Direction.DESCENDING)
    .limit(50)
    .get()
    .addOnSuccessListener { snapshot ->
        val movies = snapshot.documents.mapNotNull { doc ->
            doc.toObject(MovieCard::class.java)?.copy(id = doc.id)
        }
        // bind to your RecyclerView / Leanback row adapter
    }
```

### 5.3 ExoPlayer Playback (Media3)

Add to `build.gradle`:

```groovy
implementation "androidx.media3:media3-exoplayer:1.3.1"
implementation "androidx.media3:media3-exoplayer-hls:1.3.1"
implementation "androidx.media3:media3-ui:1.3.1"
```

Playback with HLS fallback to MP4:

```kotlin
import androidx.media3.common.MediaItem
import androidx.media3.common.MimeTypes
import androidx.media3.exoplayer.ExoPlayer

fun playMovie(context: Context, movie: MovieCard) {
    val player = ExoPlayer.Builder(context).build()

    // Try HLS first; ExoPlayer auto-detects .m3u8 extension
    val mediaItem = MediaItem.Builder()
        .setUri(movie.hlsUrl)
        .setMimeType(MimeTypes.APPLICATION_M3U8)
        .build()

    player.setMediaItem(mediaItem)
    player.prepare()
    player.play()
}
```

For the direct MP4 fallback (before HLS is generated):

```kotlin
val mediaItem = MediaItem.fromUri(movie.streamUrl)  // direct MP4
```

**Both URLs work with ExoPlayer on phone and Android TV without any additional configuration.**

### 5.4 Android TV Leanback Integration

```kotlin
// In your BrowseSupportFragment
private fun loadCatalog() {
    db.collection("movies")
        .orderBy("category_id")
        .get()
        .addOnSuccessListener { snapshot ->
            val grouped = snapshot.documents
                .mapNotNull { it.toObject(MovieCard::class.java)?.copy(id = it.id) }
                .groupBy { it.categoryId }

            grouped.forEach { (category, movies) ->
                val row = ListRow(
                    HeaderItem(category),
                    ArrayObjectAdapter(CardPresenter()).apply {
                        movies.forEach { add(it) }
                    }
                )
                rowsAdapter.add(row)
            }
        }
}
```

---

## 6. Content Policy

**Archive.org requires that uploaded content be freely redistributable.**

Acceptable content:
- Public domain works (pre-1928 in the US, or explicitly released)
- Creative Commons licensed works (CC-BY, CC-BY-SA, CC0, etc.)
- Works for which you hold the distribution rights

The source channels currently configured (`TheMorningShoot`, `Glacier.Motion`, `Voltage.Cinema`, `Velvet.Memories`) must be verified against this policy before uploading at scale.

Archive.org processes DMCA takedown requests post-upload. Uploading copyrighted content you do not have rights to will result in item deletion and possible account suspension.

---

## 7. Environment Variable Reference

### app-pipeline.env

| Variable | Default | Description |
|----------|---------|-------------|
| `IA_ACCESS_KEY` | `""` | Archive.org S3 access key (get at archive.org/account/s3.php) |
| `IA_SECRET_KEY` | `""` | Archive.org S3 secret key |
| `IA_COLLECTION` | `opensource_movies` | Archive.org collection for uploaded items |
| `MAX_DAILY_UPLOADS` | `50` | Per-run upload cap (not API-enforced; courtesy limit) |
| `INTER_VIDEO_DELAY` | `10` | Seconds between uploads (reduced from 30 — no rate limit) |
| `FIREBASE_CREDENTIALS_PATH` | — | Path to Firebase service-account JSON |
| `LOG_LEVEL` | `info` | Structlog output level |
| `SKIP_HEALTH_SERVER` | `true` | Prevents pipeline starting a duplicate uvicorn on port 8888 |

**Removed variables** (no longer read):
- `DM_API_KEY`
- `DM_API_SECRET`
- `DM_USERNAME`
- `DM_PASSWORD`

---

## 8. Pipeline Event Types

The `activity_log` Firestore collection records these events (11 total):

| Event | When |
|-------|------|
| `SCRAPE_STARTED` | Channel scrape begins |
| `SCRAPE_COMPLETED` | Channel scrape returns results |
| `SCRAPE_FAILED` | yt-dlp failed to fetch a channel |
| `VIDEO_DISCOVERED` | Entry found in channel listing |
| `VIDEO_SKIPPED` | Dedup hit or bad entry |
| `VIDEO_PROCESSING` | Pipeline begins work on a video |
| `VIDEO_UPLOADED` | Successful Archive.org upload |
| `VIDEO_BLOCKED` | (Reserved for future content policy enforcement) |
| `UPLOAD_VIA_ARCHIVE_ORG` | Upload path confirmation |
| `UPLOAD_RETRY` | Tenacity retry triggered |
| `CATALOG_CARD_WRITTEN` | Firestore `movies` document created |

**Removed event** (no longer emitted):
- `UPLOAD_VIA_DIRECT_URL` — was Dailymotion server-side pull, not applicable to Archive.org
- `UPLOAD_VIA_LOCAL` — merged into `UPLOAD_VIA_ARCHIVE_ORG`

---

## 9. Operational Scripts

### 9.1 Get Archive.org Credentials (Manual)

```
1. Open: https://archive.org/account/s3.php
2. Log in if prompted.
3. Click "Generate new keys".
4. Copy access_key and secret_key.
5. Add to /srv/apps/zedmora-backend/app-pipeline.env:
       IA_ACCESS_KEY=<access_key>
       IA_SECRET_KEY=<secret_key>
6. sudo systemctl restart zedmora-pipeline.timer
```

### 9.2 Verify Archive.org Credentials

```bash
# From the server, test an authenticated upload of a tiny text file
ACCESS_KEY="your_key"
SECRET_KEY="your_secret"
IDENTIFIER="zedmora-credential-test-$(date +%s)"

curl -v \
  -H "Authorization: LOW ${ACCESS_KEY}:${SECRET_KEY}" \
  -H "x-archive-auto-make-bucket: 1" \
  -H "x-archive-meta-mediatype: texts" \
  -H "x-archive-meta-title: Credential Test" \
  -H "Content-Type: text/plain" \
  --data "credential test" \
  "https://s3.us.archive.org/${IDENTIFIER}/test.txt"

# Expected: HTTP 200 OK
# Verify: https://archive.org/details/${IDENTIFIER}
```

### 9.3 Run the Pipeline Manually

```bash
sudo systemctl start zedmora-pipeline.service
journalctl -u zedmora-pipeline.service -f
```

### 9.4 Check What Was Uploaded

```bash
# List recent Archive.org uploads by this account
curl "https://archive.org/advancedsearch.php?q=identifier:zedmora-*&output=json&rows=20" \
  | python3 -m json.tool | grep '"identifier"'
```

Or check Firestore directly:

```bash
source /srv/apps/zedmora-backend/app-pipeline.env
.venv/bin/python3 - <<'EOF'
import firebase_admin
from firebase_admin import credentials, firestore

cred = credentials.Certificate("/srv/apps/zedmora-backend/credentials/dailymora-firebase-service-account.json")
firebase_admin.initialize_app(cred)
db = firestore.client()

docs = db.collection("movies").order_by("created_at", direction=firestore.Query.DESCENDING).limit(10).get()
for d in docs:
    data = d.to_dict()
    print(f"{data['title'][:50]:<52} {data['stream_url']}")
EOF
```

### 9.5 Check Item Status on Archive.org

```bash
# Replace IDENTIFIER with the value from the movies document
IDENTIFIER="zedmora-x1y2z3a"
curl "https://archive.org/metadata/${IDENTIFIER}" | python3 -m json.tool | grep -E '"server"|"d1"|"d2"|"files"'

# Check if HLS derivative is ready
curl "https://archive.org/metadata/${IDENTIFIER}/files" | python3 -c "
import sys, json
files = json.load(sys.stdin)
hls = [f['name'] for f in files.get('result', []) if f['name'].endswith('.m3u8')]
print('HLS ready:', hls if hls else 'Not yet generated')
"
```

### 9.6 Delete a Specific Archive.org Item

```bash
# Only needed for test uploads — production items should not be deleted
ACCESS_KEY="your_key"
SECRET_KEY="your_secret"
IDENTIFIER="zedmora-test-item"

curl -X DELETE \
  -H "Authorization: LOW ${ACCESS_KEY}:${SECRET_KEY}" \
  "https://s3.us.archive.org/${IDENTIFIER}"
```

### 9.7 Clear Firestore `movies` Collection (Fresh Start)

Use the Firebase console to avoid SDK quota exhaustion:

```
1. Open: https://console.firebase.google.com/project/dailymora-5df34/firestore
2. Click the `movies` collection in the left panel.
3. Click the three-dot menu (⋮) next to the collection name.
4. Select "Delete collection".
5. Confirm by typing "movies".
```

The `ingestion_ledger` should also be cleared so the pipeline re-processes all videos:

```
Repeat step 3–5 for the `ingestion_ledger` collection.
```

---

## 10. Monitoring and Observability

### Pipeline Logs

```bash
# Live tail
journalctl -u zedmora-pipeline.service -f

# Last run summary
journalctl -u zedmora-pipeline.service --since "1 hour ago" | grep -E '"stage":"catalog"|pipeline_complete'
```

### Key Log Events to Watch

```
pipeline_starting          — run begins; shows destination=archive.org
channel_scraped            — how many videos found per channel
archive_upload_starting    — upload begins; shows size_mb and identifier
archive_upload_ok          — upload succeeded; stream_url is live
catalog_card_written       — Firestore movies doc written
pipeline_complete          — run ends; shows successful_uploads count
```

### Dashboard (https://zedmora.mabombebeta.com)

The dashboard reads from `activity_log` and `ingestion_ledger` — no changes needed. The `VIDEO_UPLOADED` event is still emitted after each successful Archive.org upload, so upload counts, success rates, and per-channel metrics work identically.

### Timer Schedule

The pipeline fires at 02:00, 08:00, 14:00, 20:00 UTC daily (every 6 hours):

```bash
systemctl list-timers zedmora-pipeline.timer
```

---

## 11. Troubleshooting

### Upload returns HTTP 403

```
Cause:  IA_ACCESS_KEY or IA_SECRET_KEY is wrong.
Fix:    Regenerate keys at https://archive.org/account/s3.php
        and update app-pipeline.env. Restart the pipeline.
```

### Upload returns HTTP 503 or times out

```
Cause:  Archive.org ingest cluster is under load (common during peak hours).
Fix:    The tenacity retry policy will retry up to 3 times with exponential
        backoff. If all retries fail, the video goes to dead_letter.
        It will be retried automatically in the next scheduled run.
```

### HLS not available after 24 hours

```
Cause:  Archive.org derive queue can lag during high traffic.
Fix:    Force re-derive by touching the item's metadata:
        curl -X PATCH \
          -H "Authorization: LOW KEY:SECRET" \
          -H "x-archive-meta-subject: zedmora;streaming" \
          https://s3.us.archive.org/{identifier}
        Or wait — derives complete eventually.
```

### `download_failed` in logs

```
Cause:  yt-dlp could not download the source video (geo-block, deleted, format error).
Fix:    Check if the source URL is still accessible.
        Update yt-dlp: pip install -U yt-dlp
        The video is dead-lettered in `failed_videos` for manual inspection.
```

### Firestore `ResourceExhausted` (50K reads/day Spark plan)

```
Cause:  dailymora-5df34 is on the Spark (free) plan: 50K reads/day.
        Each pipeline run checks ~500+ videos against ingestion_ledger.
Fix:    Option A — Upgrade to Blaze plan (pay-as-you-go, ~$0.06/100K reads).
        Option B — Reduce SOURCE_CHANNELS until ledger fills up and skip rate rises.
```

---

## 12. File Change Summary

| File | Change |
|------|--------|
| [src/orchestrator/orchestrator.py](src/orchestrator/orchestrator.py) | Complete upload tier rewrite — Archive.org replaces Dailymotion |
| [src/orchestrator/retry_policy.py](src/orchestrator/retry_policy.py) | Removed `RateLimitedError` and `BlockedVideoError`; simplified docstring |
| [src/orchestrator/utils/events.py](src/orchestrator/utils/events.py) | `UPLOAD_VIA_DIRECT_URL` → `UPLOAD_VIA_ARCHIVE_ORG`; removed `UPLOAD_VIA_LOCAL` |
| [requirements.txt](requirements.txt) | Removed `dailymotion==0.2.5` and `requests-toolbelt`; no new deps |
| [app-pipeline.env](app-pipeline.env) | Replaced `DM_*` vars with `IA_ACCESS_KEY`, `IA_SECRET_KEY`, `IA_COLLECTION` |
| [frontend/src/types/index.ts](frontend/src/types/index.ts) | Added `MovieCard` interface with Archive.org fields |
