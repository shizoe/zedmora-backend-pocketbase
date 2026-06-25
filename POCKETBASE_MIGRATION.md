# Zedmora — PocketBase Migration Guide
## Replacing Firebase / Firestore with a Self-Hosted PocketBase Instance

**Version:** 1.0  
**Date:** June 2026  
**Status:** Reference document — migration is optional and not required at current scale  
**When to migrate:** When Firestore Spark free-tier quota becomes a persistent constraint, or when self-hosting all data is required for privacy/compliance reasons

---

## 1. What PocketBase Is

PocketBase is an open-source backend shipped as a **single ~20 MB Go binary**. It bundles:
- Embedded SQLite database (WAL mode, high read concurrency)
- Real-time subscriptions via Server-Sent Events (SSE)
- Built-in authentication (email/password, OAuth2 providers, anonymous)
- File storage (local disk or S3-compatible)
- Admin UI at `/pb/_/`
- REST API at `/api/`
- JavaScript, Dart, and community Kotlin/Python SDKs

It runs on the **existing Oracle Cloud VM** alongside the current Nginx and FastAPI stack — no new infrastructure required.

**What it replaces:**

| Firebase service | PocketBase equivalent |
|---|---|
| Firestore collections | PocketBase collections (SQLite-backed) |
| Firebase Auth | PocketBase auth (email, Google OAuth2) |
| Firestore security rules | PocketBase collection API rules |
| Firestore `onSnapshot` | PocketBase SSE real-time subscriptions |
| Firebase Admin SDK (Python) | `pocketbase` Python SDK or plain `requests` |
| Firebase JS SDK (dashboard) | `pocketbase` JS SDK |

**What it does NOT replace** (keep Firebase for these):
- Firebase Analytics (`firebase-analytics-ktx`) — no PocketBase equivalent; keep as-is
- Firebase Crashlytics — keep as-is
- Google Play Billing integration — unrelated to Firebase database

---

## 2. Architecture Comparison

### Current (Firebase)

```
Pipeline (Python)
  └─► firebase-admin SDK ──► Firestore (Google Cloud)
                                    │
              ┌─────────────────────┼─────────────────────┐
              ▼                     ▼                     ▼
    Dashboard (React)        FastAPI /api/*         Android App
    firebase JS SDK          firebase-admin         firebase-firestore-ktx
    onSnapshot listeners     .stream() reads        .get() / .addSnapshotListener()
    (burns quota)
```

### After Migration (PocketBase)

```
Pipeline (Python)
  └─► pocketbase Python SDK ──► PocketBase (Oracle VM, SQLite)
          (HTTP REST calls)              │
              ┌───────────────────────────┼──────────────────────┐
              ▼                           ▼                      ▼
    Dashboard (React)             FastAPI /api/*          Android App
    pocketbase JS SDK             pocketbase Python SDK   pocketbase-kotlin SDK
    SSE subscriptions             HTTP REST calls         HTTP REST + SSE
    (zero quota)                  (zero quota)            (zero quota)
```

**Zero external quota.** All data stays on the Oracle VM. Reads and writes are bounded only by SQLite I/O and network bandwidth — both effectively unlimited at this scale.

---

## 3. Collection Mapping

Every Firestore collection maps directly to a PocketBase collection. Field types change from Firestore's document model to SQLite-backed typed columns.

### 3.1 `movies` → PocketBase `movies` collection

**Type:** Base collection (public read, no write from clients)

| Firestore field | PocketBase field | PocketBase type |
|---|---|---|
| `title` | `title` | Text (required) |
| `description` | `description` | Editor (long text) |
| `category_id` | `category_id` | Text |
| `source_video_id` | `source_video_id` | Text (unique index) |
| `archive_identifier` | `archive_identifier` | Text |
| `stream_url` | `stream_url` | URL |
| `embed_url` | `embed_url` | URL |
| `thumbnail_url` | `thumbnail_url` | URL |
| `thumbnail_small_url` | `thumbnail_small_url` | URL |
| `duration_seconds` | `duration_seconds` | Number |
| `view_count` | `view_count` | Number |
| `tags` | `tags` | JSON (array) |
| `upload_date` | `upload_date` | Text (YYYYMMDD) |
| `created` (auto) | `created` | Auto-managed by PocketBase |

**API Rules:**
```
List/Search: ""   (empty = public)
View:        ""   (empty = public)
Create:      @request.auth.id != ""   (only authenticated — used by pipeline admin)
Update:      @request.auth.id != ""
Delete:      @request.auth.id != ""
```
In practice, create/update/delete are called only by the pipeline using the admin token — these rules are a safety net.

**Equivalent query examples:**
```
# Firestore: movies orderBy created_at DESC limit 50
GET /api/collections/movies/records?sort=-created&perPage=50

# Firestore: movies where tags array-contains "Drama"
GET /api/collections/movies/records?filter=(tags~'"Drama"')&sort=-created&perPage=50

# Firestore: movies where category_id == "shortfilms"
GET /api/collections/movies/records?filter=(category_id='shortfilms')&sort=-created&perPage=50
```

---

### 3.2 `activity_log` → PocketBase `activity_log` collection

**Type:** Base collection (public read for dashboard, pipeline writes)

| Firestore field | PocketBase field | PocketBase type |
|---|---|---|
| `event_type` | `event_type` | Text |
| `timestamp` | `timestamp` | Text (ISO-8601; also use `created` auto field) |
| `video_id` | `video_id` | Text |
| `channel` | `channel` | Text |
| `operation_id` | `operation_id` | Text |
| `extra` | `extra` | JSON |
| `server_ts` | `created` | Auto (PocketBase manages this) |

**API Rules:** Public read (dashboard), pipeline-only write.

**Real-time for dashboard:**
```javascript
// PocketBase JS SDK — replaces Firestore onSnapshot
pb.collection('activity_log').subscribe('*', (e) => {
  console.log(e.action, e.record)
  // e.action: 'create' | 'update' | 'delete'
})
// Unsubscribe:
pb.collection('activity_log').unsubscribe('*')
```

---

### 3.3 `ingestion_ledger` → PocketBase `ingestion_ledger` collection

**Type:** Base collection (no public read; pipeline + FastAPI only)

| Firestore field | PocketBase field | PocketBase type |
|---|---|---|
| doc ID (video_id) | `video_id` | Text (unique index) |
| `status` | `status` | Select: COMPLETED/IN_PROGRESS/FAILED/BLOCKED |
| `updated_at` | `updated` | Auto-managed |
| `error` | `error` | Editor (long text) |

**API Rules:** All rules set to `@request.auth.id != ""` — only accessible with valid auth token. The pipeline uses the admin token; the FastAPI proxies queries.

---

### 3.4 `failed_videos` → PocketBase `failed_videos` collection

**Type:** Base collection (FastAPI + dashboard read, pipeline writes)

| Firestore field | PocketBase field | PocketBase type |
|---|---|---|
| doc ID (video_id) | `video_id` | Text (unique index) |
| `title` | `title` | Text |
| `source_url` | `source_url` | URL |
| `retry_count` | `retry_count` | Number |
| `error` | `error` | Editor (long text, 4000 char) |
| `failed_at` | `created` | Auto-managed |

---

### 3.5 `users/{uid}/watch_history` → PocketBase `watch_history` collection

**Type:** Base collection (auth-scoped read/write)

| Firestore field | PocketBase field | PocketBase type |
|---|---|---|
| doc ID (movieId) | `movie_id` | Text |
| `positionMs` | `position_ms` | Number |
| `durationMs` | `duration_ms` | Number |
| `lastWatched` | `updated` | Auto-managed |
| `completed` | `completed` | Bool |
| `thumbnailSmallUrl` | `thumbnail_small_url` | URL |
| `title` | `title` | Text |
| user (implicit from path) | `user_id` | Relation → `users` collection |

**API Rules:**
```
List/Search: @request.auth.id != "" && user_id = @request.auth.id
View:        @request.auth.id != "" && user_id = @request.auth.id
Create:      @request.auth.id != ""
Update:      @request.auth.id != "" && user_id = @request.auth.id
Delete:      @request.auth.id != "" && user_id = @request.auth.id
```

---

### 3.6 `users/{uid}/watchlist` → PocketBase `watchlist` collection

Same pattern as `watch_history`. Fields: `movie_id`, `user_id`, `title`, `thumbnail_small_url`, `added_at` (use `created`).

---

### 3.7 `users/{uid}/subscription` → PocketBase `subscriptions` collection

Fields: `user_id`, `tier` (select: free/premium), `purchase_token`, `product_id`, `expiry_ms`, `auto_renewing`.

**API Rules:** User can read own, cannot write directly (subscription status must be set server-side after Play Store verification).

---

## 4. Installation on Oracle Cloud VM

```bash
# 1. Download latest PocketBase binary (check https://github.com/pocketbase/pocketbase/releases)
cd /srv/apps
mkdir pocketbase && cd pocketbase
wget https://github.com/pocketbase/pocketbase/releases/download/v0.29.3/pocketbase_0.29.3_linux_amd64.zip
unzip pocketbase_0.29.3_linux_amd64.zip
chmod +x pocketbase
rm pocketbase_0.29.3_linux_amd64.zip

# 2. Create data directory
mkdir -p /srv/apps/pocketbase/pb_data

# 3. Create systemd service
sudo tee /etc/systemd/system/pocketbase.service > /dev/null <<'EOF'
[Unit]
Description=PocketBase — Zedmora self-hosted backend
After=network.target

[Service]
Type=simple
User=mabo
WorkingDirectory=/srv/apps/pocketbase
ExecStart=/srv/apps/pocketbase/pocketbase serve --http=127.0.0.1:8090
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable pocketbase
sudo systemctl start pocketbase

# 4. Verify
curl http://localhost:8090/api/health
```

---

## 5. Nginx Configuration

Add a location block to the existing Nginx config (alongside the existing `/api/` proxy):

```nginx
# /etc/nginx/sites-available/zedmora (add inside the server {} block)

location /pb/ {
    proxy_pass         http://127.0.0.1:8090/;
    proxy_set_header   Host $host;
    proxy_set_header   X-Real-IP $remote_addr;
    proxy_set_header   X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header   X-Forwarded-Proto $scheme;
    
    # Required for SSE real-time subscriptions
    proxy_http_version 1.1;
    proxy_set_header   Connection "";
    proxy_buffering    off;
    proxy_cache        off;
    proxy_read_timeout 3600s;
}
```

PocketBase admin UI: `https://zedmora.mabombebeta.com/pb/_/`  
PocketBase API: `https://zedmora.mabombebeta.com/pb/api/`

---

## 6. Pipeline Changes (`src/orchestrator/orchestrator.py`)

### 6.1 New dependency

```bash
# In requirements.txt — add:
pocketbase==0.12.0
```

```bash
# Install
.venv/bin/pip install pocketbase
```

### 6.2 Environment variables (`app-pipeline.env`)

```ini
# Replace Firebase vars with:
PB_URL=http://127.0.0.1:8090
PB_ADMIN_EMAIL=admin@zedmora.local
PB_ADMIN_PASSWORD=<strong-password-here>
```

### 6.3 Client initialisation (replaces `get_firestore_client()`)

```python
# src/orchestrator/orchestrator.py

from pocketbase import PocketBase as _PBClient

PB_URL           = os.environ.get("PB_URL", "http://127.0.0.1:8090")
PB_ADMIN_EMAIL   = os.environ.get("PB_ADMIN_EMAIL", "")
PB_ADMIN_PASSWORD= os.environ.get("PB_ADMIN_PASSWORD", "")

def get_pb_client() -> _PBClient:
    """Return an authenticated PocketBase admin client."""
    client = _PBClient(PB_URL)
    client.admins.auth_with_password(PB_ADMIN_EMAIL, PB_ADMIN_PASSWORD)
    return client
```

### 6.4 `write_movie_card()` replacement

```python
def write_movie_card(pb: _PBClient, *, title: str, description: str,
                     category_id: str, source_video_id: str,
                     archive_identifier: str, stream_url: str, embed_url: str,
                     thumbnail_url: str, thumbnail_small_url: str,
                     duration_seconds: int, view_count: int,
                     tags: list[str], upload_date: str) -> None:
    import json
    pb.collection("movies").create({
        "title":               title,
        "description":         description,
        "category_id":         category_id,
        "source_video_id":     source_video_id,
        "archive_identifier":  archive_identifier,
        "stream_url":          stream_url,
        "embed_url":           embed_url,
        "thumbnail_url":       thumbnail_url,
        "thumbnail_small_url": thumbnail_small_url,
        "duration_seconds":    duration_seconds,
        "view_count":          view_count,
        "tags":                json.dumps(tags),
        "upload_date":         upload_date,
    })
    log.info("catalog_card_written_pb", source_video_id=source_video_id, title=title[:80])
```

### 6.5 `is_completed()` replacement

```python
def is_completed_pb(pb: _PBClient, video_id: str) -> bool:
    try:
        rec = pb.collection("ingestion_ledger").get_first_list_item(
            f'video_id="{video_id}" && status="COMPLETED"'
        )
        return rec is not None
    except Exception:
        return False
```

### 6.6 `set_ledger_status()` replacement

```python
def set_ledger_status_pb(pb: _PBClient, video_id: str,
                          status: str, error: str = "") -> None:
    try:
        rec = pb.collection("ingestion_ledger").get_first_list_item(
            f'video_id="{video_id}"'
        )
        pb.collection("ingestion_ledger").update(rec.id, {
            "status": status, "error": error[:4000],
        })
    except Exception:
        pb.collection("ingestion_ledger").create({
            "video_id": video_id, "status": status, "error": error[:4000],
        })
```

### 6.7 `emit_event()` replacement (`src/orchestrator/utils/events.py`)

```python
def emit_event_pb(pb, event_type: str, *, video_id=None,
                  channel=None, operation_id=None, extra=None) -> None:
    from datetime import datetime, timezone
    payload = {
        "event_type":   str(event_type)[:32],
        "timestamp":    datetime.now(timezone.utc).isoformat(),
        "video_id":     (video_id or "")[:128],
        "channel":      (channel or "")[:64],
        "operation_id": (operation_id or "")[:64],
        "extra":        extra or {},
    }
    pb.collection("activity_log").create(payload)
```

### 6.8 `send_to_dead_letter()` replacement

```python
def send_to_dead_letter_pb(pb, video_id: str, entry: dict,
                            error_text: str, retry_count: int = 3) -> None:
    pb.collection("failed_videos").create({
        "video_id":    video_id,
        "title":       (entry.get("title") or "Unknown").strip(),
        "source_url":  entry.get("url") or "",
        "retry_count": retry_count,
        "error":       error_text[:4000],
    })
```

---

## 7. FastAPI API Changes (`src/orchestrator/api/main.py`)

The `_get_db()` helper is replaced by a PocketBase client accessor. All Firestore `.stream()` calls become PocketBase REST `.get_full_list()` or `.get_list()` calls.

```python
# Replace _get_db() with:
from pocketbase import PocketBase as _PBClient

def _get_pb() -> _PBClient | None:
    try:
        pb = _PBClient(os.environ.get("PB_URL", "http://127.0.0.1:8090"))
        pb.admins.auth_with_password(
            os.environ["PB_ADMIN_EMAIL"],
            os.environ["PB_ADMIN_PASSWORD"],
        )
        return pb
    except Exception:
        return None
```

**`GET /api/stats` — PocketBase version:**
```python
@app.get("/api/stats")
async def get_stats():
    pb = _get_pb()
    if pb is None:
        return {"error": "pocketbase_unavailable", "uploads_24h": 0, ...}

    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    events = pb.collection("activity_log").get_full_list(
        query_params={"filter": f'timestamp>="{since}"'}
    )

    uploads = sum(1 for e in events if e.event_type == "VIDEO_UPLOADED")
    blocked  = sum(1 for e in events if e.event_type == "VIDEO_BLOCKED")
    failed   = sum(1 for e in events if e.event_type == "SCRAPE_FAILED")
    total = uploads + blocked + failed
    return {
        "uploads_24h": uploads, "blocked_24h": blocked, "failed_24h": failed,
        "success_rate": round(uploads / total * 100 if total else 0.0, 1),
        "uploads_per_hour": round(uploads / 24, 2),
        "total_events": len(events),
    }
```

**`GET /api/videos` — PocketBase version:**
```python
@app.get("/api/videos")
async def get_videos(video_id: str | None = None, status: str | None = None, limit: int = 50):
    pb = _get_pb()
    if pb is None:
        return []

    filters = []
    if status:
        filters.append(f'status="{status.upper()}"')
    if video_id:
        filters.append(f'video_id~"{video_id}"')   # ~ = contains

    result = pb.collection("ingestion_ledger").get_list(
        1, limit,
        query_params={"filter": " && ".join(filters) if filters else "", "sort": "-updated"},
    )
    return [
        {"video_id": r.video_id, "status": r.status,
         "updated_at": r.updated, "error": (r.error or "")[:200]}
        for r in result.items
    ]
```

**`GET /api/errors` — PocketBase version:**
```python
@app.get("/api/errors")
async def get_errors(limit: int = 100):
    pb = _get_pb()
    if pb is None:
        return []

    result = pb.collection("failed_videos").get_list(
        1, limit, query_params={"sort": "-created"}
    )
    return [
        {"video_id": r.video_id, "title": r.title, "source_url": r.source_url,
         "retry_count": r.retry_count, "error": (r.error or "")[:500],
         "failed_at": r.created}
        for r in result.items
    ]
```

**`POST /api/retry` — PocketBase version:**
```python
@app.post("/api/retry")
async def retry_videos(body: RetryRequest):
    pb = _get_pb()
    if pb is None:
        return {"retried": 0, "error": "pocketbase_unavailable"}

    count = 0
    for vid in body.video_ids[:50]:
        try:
            # Remove from failed_videos
            rec = pb.collection("failed_videos").get_first_list_item(f'video_id="{vid}"')
            pb.collection("failed_videos").delete(rec.id)
            # Remove ledger entry so next pipeline run re-processes it
            rec2 = pb.collection("ingestion_ledger").get_first_list_item(f'video_id="{vid}"')
            pb.collection("ingestion_ledger").delete(rec2.id)
            count += 1
        except Exception:
            pass
    return {"retried": count}
```

---

## 8. Dashboard Frontend Changes (`frontend/src/`)

### 8.1 New dependency

```bash
cd frontend
npm install pocketbase
```

### 8.2 Replace `src/lib/firebase.ts` with `src/lib/pocketbase.ts`

```typescript
import PocketBase from 'pocketbase'

// Points to the Nginx-proxied PocketBase instance
export const pb = new PocketBase(
  import.meta.env.VITE_PB_URL ?? '/pb'
)
```

Add to `frontend/.env.production`:
```ini
VITE_PB_URL=/pb
```

### 8.3 Replace `useActivityLog.ts`

```typescript
import { useState, useEffect } from 'react'
import { pb } from '@/lib/pocketbase'
import type { ActivityEvent } from '@/types'

export function useActivityLog(limitCount = 30) {
  const [events,  setEvents]  = useState<ActivityEvent[]>([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    // Initial fetch
    pb.collection('activity_log')
      .getList(1, limitCount, { sort: '-created' })
      .then(res => {
        setEvents(res.items as unknown as ActivityEvent[])
        setLoading(false)
      })

    // Real-time updates — SSE, no quota
    pb.collection('activity_log').subscribe('*', (e) => {
      if (e.action === 'create') {
        setEvents(prev => [e.record as unknown as ActivityEvent, ...prev].slice(0, limitCount))
      }
    })

    return () => { pb.collection('activity_log').unsubscribe('*') }
  }, [limitCount])

  return { events, loading, error: null }
}
```

`useStats`, `useChannelMetrics`, and `useFailedVideos` **do not change** — they already call the FastAPI REST endpoints (`/api/stats`, `/api/channels`, `/api/errors`) which will be updated to use PocketBase server-side.

### 8.4 Remove Firebase from the frontend entirely

```bash
cd frontend
npm uninstall firebase
```

Remove `src/lib/firebase.ts`.

Update `vite.config.ts` and `tsconfig.json` if there are any Firebase-specific aliases.

---

## 9. Android App Changes

### 9.1 Dependency changes (`app/build.gradle.kts`)

```kotlin
// Remove:
// implementation("com.google.firebase:firebase-firestore-ktx")
// implementation("com.google.firebase:firebase-auth-ktx")

// Add:
implementation("io.github.agrevster:pocketbase-kotlin:2.7.4")

// Keep (these don't touch Firestore):
implementation("com.google.firebase:firebase-analytics-ktx")
implementation("com.google.firebase:firebase-crashlytics-ktx")
implementation("com.android.billingclient:billing-ktx:7.0.0")
```

### 9.2 Replace `FirebaseModule.kt`

```kotlin
// core/di/PocketBaseModule.kt
@Module
@InstallIn(SingletonComponent::class)
object PocketBaseModule {

    @Provides
    @Singleton
    fun providePocketBase(): PocketBase =
        PocketBase("https://zedmora.mabombebeta.com/pb")
}
```

### 9.3 `MovieRepository` — PocketBase version

```kotlin
class MovieRepositoryImpl @Inject constructor(
    private val pb: PocketBase,
) : MovieRepository {

    override fun getMovies(limit: Int): Flow<List<MovieCard>> = flow {
        val result = pb.records.getList(
            collectionIdOrName = "movies",
            page = 1,
            perPage = limit,
            sort = "-created",
        )
        emit(result.items.map { it.toMovieCard() })
    }

    override fun getMoviesByTag(tag: String, limit: Int): Flow<List<MovieCard>> = flow {
        val result = pb.records.getList(
            collectionIdOrName = "movies",
            page = 1,
            perPage = limit,
            filter = """tags~'"$tag"'""",
            sort = "-created",
        )
        emit(result.items.map { it.toMovieCard() })
    }

    override suspend fun getRelatedMovies(tags: List<String>, excludeId: String): List<MovieCard> {
        if (tags.isEmpty()) return emptyList()
        val tagFilter = tags.joinToString(" || ") { """tags~'"$it"'""" }
        val result = pb.records.getList(
            collectionIdOrName = "movies",
            page = 1,
            perPage = 10,
            filter = "($tagFilter) && id!='$excludeId'",
        )
        return result.items.map { it.toMovieCard() }
    }

    // Extension: map PocketBase record to MovieCard
    private fun RecordModel.toMovieCard() = MovieCard(
        id                 = this.id,
        title              = this.data["title"] as? String ?: "",
        description        = this.data["description"] as? String ?: "",
        categoryId         = this.data["category_id"] as? String ?: "",
        sourceVideoId      = this.data["source_video_id"] as? String ?: "",
        archiveIdentifier  = this.data["archive_identifier"] as? String ?: "",
        streamUrl          = this.data["stream_url"] as? String ?: "",
        embedUrl           = this.data["embed_url"] as? String ?: "",
        thumbnailUrl       = this.data["thumbnail_url"] as? String ?: "",
        thumbnailSmallUrl  = this.data["thumbnail_small_url"] as? String ?: "",
        durationSeconds    = (this.data["duration_seconds"] as? Number)?.toInt() ?: 0,
        viewCount          = (this.data["view_count"] as? Number)?.toInt() ?: 0,
        tags               = (this.data["tags"] as? List<*>)?.map { it.toString() } ?: emptyList(),
        uploadDate         = this.data["upload_date"] as? String ?: "",
        createdAt          = null,
    )
}
```

### 9.4 Authentication — PocketBase version

```kotlin
// PocketBase supports email/password and OAuth2 (Google)
// In AuthViewModel:
suspend fun loginWithEmail(email: String, password: String) {
    val authData = pb.users.authWithPassword(email, password)
    // authData.token — save to DataStore for future requests
    pb.authStore.save(authData.token, authData.model)
}

suspend fun loginWithGoogle(context: Context) {
    // PocketBase OAuth2 — opens browser for Google sign-in
    val authData = pb.users.authWithOAuth2("google") { url ->
        // Open url in custom tab / browser
        context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
    }
}

fun logout() {
    pb.authStore.clear()
}

val isLoggedIn: Boolean get() = pb.authStore.isValid
val currentUserId: String? get() = pb.authStore.model?.id
```

### 9.5 Watch History — PocketBase version

```kotlin
// WatchHistoryRepository
suspend fun saveProgress(movieId: String, positionMs: Long, durationMs: Long) {
    val userId = pb.authStore.model?.id ?: return
    val completed = positionMs.toFloat() / durationMs > 0.9f

    try {
        // Try to update existing record
        val existing = pb.records.getFirstListItem(
            "watch_history",
            filter = "movie_id='$movieId' && user_id='$userId'",
        )
        pb.records.update("watch_history", existing.id, mapOf(
            "position_ms" to positionMs,
            "duration_ms" to durationMs,
            "completed"   to completed,
        ))
    } catch (e: Exception) {
        // Create new record
        pb.records.create("watch_history", mapOf(
            "movie_id"    to movieId,
            "user_id"     to userId,
            "position_ms" to positionMs,
            "duration_ms" to durationMs,
            "completed"   to completed,
        ))
    }
}

fun getContinueWatching(): Flow<List<WatchProgress>> = flow {
    val userId = pb.authStore.model?.id ?: return@flow
    val result = pb.records.getList(
        "watch_history",
        page = 1, perPage = 10,
        filter = "user_id='$userId' && completed=false",
        sort = "-updated",
    )
    emit(result.items.map { it.toWatchProgress() })
}
```

### 9.6 Keep Firebase Analytics & Crashlytics

**No changes needed** to `google-services.json`, `firebase-analytics-ktx`, or `firebase-crashlytics-ktx`. These services don't use Firestore and have no quota impact from the database migration. Remove only `firebase-firestore-ktx` and `firebase-auth-ktx`.

---

## 10. Data Migration (Firestore → PocketBase)

Run this once before cutting over. The script reads all existing Firestore collections via the admin SDK and inserts them into PocketBase.

```python
#!/usr/bin/env python3
"""
migrate_to_pocketbase.py
Run from /srv/apps/zedmora-backend:
  set -a && source app-pipeline.env && set +a
  .venv/bin/python3 migrate_to_pocketbase.py
"""
import os
import json
import firebase_admin
from firebase_admin import credentials, firestore
from pocketbase import PocketBase

# ── Firebase source ──────────────────────────────────────────────────────────
creds_path = os.environ["FIREBASE_CREDENTIALS_PATH"]
firebase_admin.initialize_app(credentials.Certificate(creds_path))
fs_db = firestore.client()

# ── PocketBase destination ───────────────────────────────────────────────────
pb = PocketBase(os.environ.get("PB_URL", "http://127.0.0.1:8090"))
pb.admins.auth_with_password(
    os.environ["PB_ADMIN_EMAIL"],
    os.environ["PB_ADMIN_PASSWORD"],
)

def migrate_collection(fs_collection: str, pb_collection: str, transform=None):
    docs = list(fs_db.collection(fs_collection).stream())
    print(f"Migrating {len(docs)} docs from {fs_collection} → {pb_collection}")
    ok = fail = 0
    for doc in docs:
        data = doc.to_dict()
        if transform:
            data = transform(doc.id, data)
        try:
            pb.collection(pb_collection).create(data)
            ok += 1
        except Exception as e:
            print(f"  SKIP {doc.id}: {e}")
            fail += 1
    print(f"  done: {ok} OK, {fail} skipped\n")

def transform_movie(doc_id, data):
    return {
        "title":               data.get("title", ""),
        "description":         data.get("description", ""),
        "category_id":         data.get("category_id", "shortfilms"),
        "source_video_id":     data.get("source_video_id", ""),
        "archive_identifier":  data.get("archive_identifier", ""),
        "stream_url":          data.get("stream_url", ""),
        "embed_url":           data.get("embed_url", ""),
        "thumbnail_url":       data.get("thumbnail_url", ""),
        "thumbnail_small_url": data.get("thumbnail_small_url", ""),
        "duration_seconds":    int(data.get("duration_seconds") or 0),
        "view_count":          int(data.get("view_count") or 0),
        "tags":                json.dumps(data.get("tags") or []),
        "upload_date":         data.get("upload_date", ""),
    }

def transform_ledger(doc_id, data):
    return {
        "video_id": doc_id,
        "status":   data.get("status", "UNKNOWN"),
        "error":    (data.get("error") or "")[:4000],
    }

def transform_failed(doc_id, data):
    return {
        "video_id":    doc_id,
        "title":       data.get("title", ""),
        "source_url":  data.get("source_url", ""),
        "retry_count": int(data.get("retry_count") or 0),
        "error":       (data.get("error") or "")[:4000],
    }

migrate_collection("movies",           "movies",           transform_movie)
migrate_collection("ingestion_ledger", "ingestion_ledger", transform_ledger)
migrate_collection("failed_videos",    "failed_videos",    transform_failed)
# activity_log is ephemeral — skip historical migration, let it fill naturally
print("Migration complete.")
```

---

## 11. Cutover Plan

Perform the migration in this order to minimise downtime:

```
Day 1 — Prepare
  ├─ Install PocketBase on Oracle VM
  ├─ Create all collections via PocketBase admin UI
  ├─ Configure collection API rules
  ├─ Run migration script (Firestore → PocketBase)
  └─ Verify record counts match

Day 2 — Backend first
  ├─ Update orchestrator.py to write to PocketBase
  ├─ Run a pipeline test (dry-run, verify PB writes)
  ├─ Update FastAPI main.py to read from PocketBase
  ├─ Restart zedmora-api: sudo systemctl restart zedmora-api
  └─ Verify /api/stats, /api/videos, /api/errors respond

Day 3 — Dashboard
  ├─ Replace firebase.ts with pocketbase.ts in frontend
  ├─ Update hooks and rebuild: npm run build
  ├─ Reload Nginx: sudo nginx -s reload
  └─ Verify dashboard shows live data

Day 4 — Android app
  ├─ Swap dependencies in build.gradle.kts
  ├─ Replace FirebaseModule with PocketBaseModule
  ├─ Update all repositories
  ├─ Update AuthViewModel
  ├─ Test on emulator (phone + TV)
  └─ Submit to Play Store

Day 5 — Cleanup
  ├─ Keep Firebase project alive for 30 days (safety net)
  ├─ Remove firebase-firestore-ktx and firebase-auth-ktx
  └─ After 30 days: delete Firestore collections to stop any residual reads
```

---

## 12. Feature Comparison

| Feature | Firebase (current) | PocketBase (migration) |
|---|---|---|
| Database | Firestore (NoSQL, document) | SQLite via PocketBase (relational) |
| Real-time | Firestore `onSnapshot` (WebSocket) | SSE subscriptions |
| Auth | Firebase Auth (Google, email) | PocketBase auth (Google OAuth2, email) |
| Security rules | Firestore rules language | PocketBase API rule expressions |
| Quota | 50K reads/day (Spark) | None — local SQLite |
| Cost | $0 to ~$4/month | $0 (Oracle VM already paid) |
| Offline (Android) | Firestore SDK cache | Must implement manually with Room |
| Dashboard | Firebase console + custom | PocketBase admin UI + custom |
| Analytics | Firebase Analytics | Firebase Analytics (unchanged) |
| Crashlytics | Firebase Crashlytics | Firebase Crashlytics (unchanged) |
| Billing | Google Play Billing | Google Play Billing (unchanged) |
| Data location | Google Cloud (US) | Oracle VM (your control) |
| Backup | Firestore export | `pb_data/` directory — rsync/cron |

---

## 13. PocketBase Backup Strategy

```bash
# Cron backup — add to crontab (crontab -e)
# Runs daily at 03:00 UTC, keeps 7 days
0 3 * * * cp -r /srv/apps/pocketbase/pb_data /srv/apps/pocketbase/pb_data_backup_$(date +\%Y\%m\%d) && find /srv/apps/pocketbase -name "pb_data_backup_*" -mtime +7 -exec rm -rf {} +

# Or use PocketBase's built-in backup API (admin only):
curl -H "Authorization: Admin <token>" \
  "http://localhost:8090/api/backups" -X POST
```

---

## 14. Decision Matrix

Migrate to PocketBase when ANY of these are true:
- Daily Firestore reads consistently exceed 40K (80% of free limit)
- Monthly Firebase bill exceeds $5 (indicates >5K DAU or quota misuse)
- Data sovereignty/privacy requirements prohibit storing data on Google Cloud
- Firebase project gets flagged or suspended

Stay on Firebase when ALL of these are true:
- Firestore quota stays below 30K reads/day
- Write discipline (5-min intervals) is maintained
- Android app has Firestore offline persistence enabled
- DAU remains under 1,000

---

Sources:
- [PocketBase Official Docs](https://pocketbase.io/docs/)
- [PocketBase Realtime API](https://pocketbase.io/docs/api-realtime/)
- [PocketBase Python SDK (vaphes)](https://github.com/vaphes/pocketbase)
- [PocketBase Kotlin SDK (agrevster)](https://github.com/agrevster/pocketbase-kotlin)
- [Self-Host PocketBase on Oracle Cloud](https://simolog.com/posts/hosting-on-oracle-vps/)
- [PocketBase API Records Reference](https://pocketbase.io/docs/api-records/)
- [PocketBase API Rules and Filters](https://pocketbase.io/docs/api-rules-and-filters/)
