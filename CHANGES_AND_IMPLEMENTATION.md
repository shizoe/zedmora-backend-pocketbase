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

## 6. Summary of Changes vs. What Was Expected

| Expectation (APPLICATION_DOCUMENTATION.md) | Previous State | Fixed State |
|--------------------------------------------|----------------|-------------|
| Dashboard served at `/dashboard/` | `index.html` served at `/`, JS bundle 404 | `/dashboard/` serves SPA correctly via alias |
| Assets loaded from `/dashboard/assets/` | 404 — alias was missing | 200 — alias strips prefix, maps to `dist/assets/` |
| Bare `/` redirects to `/dashboard/` | `/` served broken `index.html` with missing JS | `/` → `302 /dashboard/` |
| Service files reference correct app directory | Template pointed to `/srv/apps/zedmora` (wrong) | Template updated to `/srv/apps/zedmora-backend` |
