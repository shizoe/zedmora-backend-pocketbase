# Zedmora — New Server Setup Guide

> A step-by-step, foolproof guide for setting up the Zedmora Video Orchestration Platform  
> from scratch on a brand-new Ubuntu 22.04 server (aarch64 or x86_64).  
> Every step includes a **"Why this is necessary"** explanation.

---

## Prerequisites

You will need the following credentials **before starting**:

| Credential | Where to get it |
|------------|----------------|
| Firebase service-account JSON | Firebase console → Project Settings → Service Accounts → Generate new private key |
| `VITE_FIREBASE_*` values | Firebase console → Project Settings → General → Your Apps → Web app SDK |
| Dailymotion API Key & Secret | https://www.dailymotion.com/settings/developer |
| Dailymotion destination account email + password | The account that will receive uploaded videos |
| SSH access to the server as a non-root user with `sudo` | Your hosting provider |
| The production domain (e.g. `zedmora.mabombebeta.com`) pointed at the server's IP | Your DNS provider |

---

## Step 1 — Provision the Server

### What to do

Start with Ubuntu 22.04 LTS (64-bit, ARM64 or x86_64). At minimum, use a 2 vCPU / 2 GB RAM instance. Ensure an SSH key is in place for your non-root deploy user (in this project: `mabo`).

```bash
# On your local machine — verify you can SSH in
ssh mabo@YOUR_SERVER_IP
```

### Why this is necessary

Ubuntu 22.04 is the OS targeted by the deploy script and systemd unit files. The deploy script (`deploy/deploy.sh`) calls `sudo` for system-level operations (Nginx, systemd), so the deploy user must have `sudo` access. ARM64 is used in the reference deployment; all Python wheels in `requirements.txt` have ARM64 variants.

---

## Step 2 — Install System Packages

```bash
# Update package index and upgrade existing packages
sudo apt-get update && sudo apt-get upgrade -y

# Core utilities
sudo apt-get install -y \
    git curl wget build-essential \
    nginx certbot python3-certbot-nginx \
    ffmpeg

# Node.js v20 LTS via NodeSource
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt-get install -y nodejs

# Verify versions
node --version   # should be v20.x.x
npm --version
ffmpeg -version  # should be 5.x or 6.x
nginx -v
```

### Why this is necessary

- **git**: The deploy script clones the repository from GitHub.
- **nginx**: The production edge proxy that terminates TLS, serves static assets, and proxies `/api/` to the FastAPI service.
- **certbot + python3-certbot-nginx**: Used to issue Let's Encrypt TLS certificates. Nginx must be installed first so certbot can auto-configure SSL.
- **ffmpeg**: Required by `yt-dlp` for the fallback download path. Without it, `yt-dlp` cannot merge video and audio streams after download.
- **nodejs / npm**: Used by the Vite build step to compile the React dashboard into static files. The deploy script runs `npm ci && npm run build`.
- **build-essential**: Required to compile Python extension wheels (scikit-learn, numpy, xgboost) if pre-built ARM64 wheels are unavailable.

---

## Step 3 — Install Python 3.12

Ubuntu 22.04 ships with Python 3.10. The production deployment uses Python 3.12 from the Deadsnakes PPA.

```bash
# The project includes a helper script:
bash /srv/apps/zedmora-backend/deploy/setup-python312.sh

# Or install manually:
sudo add-apt-repository ppa:deadsnakes/ppa -y
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv python3.12-dev

# Verify
python3.12 --version   # should be Python 3.12.x
```

### Why this is necessary

Several Python dependencies (e.g., `xgboost`, `scikit-learn`) rely on typing features and async improvements that exist in Python 3.12 but not 3.10. `requirements.txt` is tested against 3.12. Using an older version may cause silent import errors or broken wheel installs.

---

## Step 4 — Create Directories and Set Permissions

```bash
# Application directory
sudo mkdir -p /srv/apps/zedmora-backend
sudo chown mabo:mabo /srv/apps/zedmora-backend

# Log directories for each service
sudo mkdir -p /var/log/apps/zedmora-api
sudo mkdir -p /var/log/apps/zedmora-pipeline
sudo chown mabo:mabo /var/log/apps/zedmora-api
sudo chown mabo:mabo /var/log/apps/zedmora-pipeline

# Let's Encrypt ACME challenge directory (used by certbot HTTP-01 validation)
sudo mkdir -p /var/www/letsencrypt
sudo chown www-data:www-data /var/www/letsencrypt
```

### Why this is necessary

- `/srv/apps/zedmora-backend` is the application root. The systemd service files, deploy script, and all env file paths reference this exact location. Using a different path requires updating all three.
- Log directories must be owned by the `mabo` user because the systemd services run as `mabo` and write to these paths. Without this, gunicorn will fail to start with "permission denied" on log open.
- The `letsencrypt` webroot is where certbot writes its HTTP-01 challenge tokens. The Nginx config points Let's Encrypt validation requests to this directory.

---

## Step 5 — Clone the Repository

```bash
git clone git@github.com:shizoe/zedmora-backend.git /srv/apps/zedmora-backend
# OR use HTTPS if SSH deploy keys are not set up:
# git clone https://github.com/shizoe/zedmora-backend.git /srv/apps/zedmora-backend

cd /srv/apps/zedmora-backend
```

### Why this is necessary

All subsequent steps reference files within `/srv/apps/zedmora-backend`. The deploy script also does a `git reset --hard` and `git clean` on subsequent deploys, so the directory must be a proper git repository.

---

## Step 6 — Place Secrets on the Server

These files are **never committed to git**. They must be created manually before any deployment step.

### 6a. Firebase service-account JSON

```bash
mkdir -p /srv/apps/zedmora-backend/credentials
# Copy your Firebase JSON key to the server (from your local machine):
# scp firebase-service-account.json mabo@SERVER:/srv/apps/zedmora-backend/credentials/

chmod 600 /srv/apps/zedmora-backend/credentials/firebase-service-account.json
```

### 6b. API environment file

```bash
cp /srv/apps/zedmora-backend/deploy/app-api.env.example \
   /srv/apps/zedmora-backend/app-api.env

# Edit and fill in the real values:
nano /srv/apps/zedmora-backend/app-api.env
chmod 600 /srv/apps/zedmora-backend/app-api.env
```

Required values in `app-api.env`:

```bash
FIREBASE_CREDENTIALS_PATH=/srv/apps/zedmora-backend/credentials/firebase-service-account.json
GOOGLE_APPLICATION_CREDENTIALS=/srv/apps/zedmora-backend/credentials/firebase-service-account.json
HEALTH_PORT=8888
CORS_ALLOWED_ORIGINS=https://zedmora.mabombebeta.com
LOG_LEVEL=warning
```

### 6c. Pipeline environment file

```bash
cp /srv/apps/zedmora-backend/deploy/app-pipeline.env.example \
   /srv/apps/zedmora-backend/app-pipeline.env

nano /srv/apps/zedmora-backend/app-pipeline.env
chmod 600 /srv/apps/zedmora-backend/app-pipeline.env
```

Required values in `app-pipeline.env`:

```bash
FIREBASE_CREDENTIALS_PATH=/srv/apps/zedmora-backend/credentials/firebase-service-account.json
GOOGLE_APPLICATION_CREDENTIALS=/srv/apps/zedmora-backend/credentials/firebase-service-account.json
DM_API_KEY=your_dailymotion_app_key
DM_API_SECRET=your_dailymotion_app_secret
DM_USERNAME=your_destination_account_email
DM_PASSWORD=your_destination_account_password
SKIP_HEALTH_SERVER=true
LOG_LEVEL=info
```

### 6d. Frontend environment file (baked into the JS bundle at build time)

```bash
cp /srv/apps/zedmora-backend/deploy/frontend.env.production.example \
   /srv/apps/zedmora-backend/frontend/.env.production

nano /srv/apps/zedmora-backend/frontend/.env.production
chmod 600 /srv/apps/zedmora-backend/frontend/.env.production
```

Required values (from Firebase console → Project Settings → General → Your Apps):

```bash
VITE_FIREBASE_API_KEY=AIzaSy...
VITE_FIREBASE_AUTH_DOMAIN=your-project.firebaseapp.com
VITE_FIREBASE_PROJECT_ID=your-project
VITE_FIREBASE_STORAGE_BUCKET=your-project.firebasestorage.app
VITE_FIREBASE_MESSAGING_SENDER_ID=123456789
VITE_FIREBASE_APP_ID=1:123456789:web:abc123
VITE_API_BASE_URL=
```

> **Leave `VITE_API_BASE_URL` blank.** The dashboard and API share the same Nginx hostname, so relative paths (`/api/...`) work correctly without a base URL.

### Why this is necessary

The deploy script (`deploy.sh`) checks for all four of these files and aborts if any are missing. Environment files are the only secure way to pass secrets into a systemd service — using `EnvironmentFile=` means the values never appear in process listings (`ps aux`). `VITE_*` variables are baked into the JavaScript bundle at build time by Vite; the `.env.production` file must exist before running `npm run build`.

---

## Step 7 — Configure Source Channels

Open `src/orchestrator/orchestrator.py` and locate the `SOURCE_CHANNELS` constant near the top. Add the Dailymotion channel URLs you want to ingest from:

```python
SOURCE_CHANNELS: list[str] = [
    "https://www.dailymotion.com/your-source-channel-1",
    "https://www.dailymotion.com/your-source-channel-2",
]
```

### Why this is necessary

`SOURCE_CHANNELS` is currently a code-level constant (not an environment variable). If it is empty, the pipeline's `run()` function returns immediately with a warning and does nothing. You must populate it and commit or directly edit it on the server before the pipeline will discover any videos.

---

## Step 8 — Create the Python Virtual Environment and Install Dependencies

```bash
cd /srv/apps/zedmora-backend

python3.12 -m venv .venv
.venv/bin/pip install --upgrade pip wheel setuptools
.venv/bin/pip install --no-build-isolation -r requirements.txt

# Verify gunicorn is available
.venv/bin/gunicorn --version
```

### Why this is necessary

Isolating Python dependencies in a virtualenv (`.venv`) prevents version conflicts with system Python packages and ensures exactly the pinned versions from `requirements.txt` are used. `--no-build-isolation` allows pip to use system BLAS/LAPACK headers when compiling `scikit-learn` or `numpy` from source on ARM64, where pre-built wheels may be unavailable.

---

## Step 9 — Build the Frontend

```bash
cd /srv/apps/zedmora-backend/frontend

npm ci          # installs exact versions from package-lock.json
npm run build   # produces frontend/dist/

# Verify the output
ls dist/
# Expected: assets/ index.html
ls dist/assets/
# Expected: index-<hash>.js, index-<hash>.css
```

### Why this is necessary

The React dashboard is compiled by Vite into a static bundle in `frontend/dist/`. This step is required because:
1. The TypeScript source is not executable directly; it must be transpiled and bundled.
2. Vite reads `frontend/.env.production` during build and bakes the `VITE_FIREBASE_*` values into the JavaScript bundle. These values cannot be changed after the build without rebuilding.
3. Nginx serves files from `frontend/dist/` — if this directory is empty or missing `index.html`, the dashboard will be blank.

> **Important:** The Vite config sets `base: '/dashboard/'`. This means every asset in `dist/index.html` is referenced as `/dashboard/assets/...`. Nginx must be configured with an `alias` directive (see Step 11) to map these URLs to the `dist/assets/` directory. If you change `base` in `vite.config.ts`, you must also update the Nginx config.

---

## Step 10 — Set Up Nginx (Base Config Before TLS)

Create a temporary HTTP-only Nginx config so certbot can perform the ACME challenge:

```bash
sudo tee /etc/nginx/sites-available/zedmora-temp.conf > /dev/null <<'EOF'
server {
    listen 80;
    server_name zedmora.mabombebeta.com;

    location /.well-known/acme-challenge/ {
        root /var/www/letsencrypt;
        try_files $uri =404;
    }

    location / {
        return 200 "Zedmora — TLS setup in progress";
        add_header Content-Type text/plain;
    }
}
EOF

sudo ln -sf /etc/nginx/sites-available/zedmora-temp.conf \
            /etc/nginx/sites-enabled/zedmora-temp.conf

sudo nginx -t && sudo systemctl reload nginx
```

### Why this is necessary

Let's Encrypt's ACME HTTP-01 challenge requires port 80 to be reachable and serve a specific token file from `/.well-known/acme-challenge/`. Nginx must be running before certbot can validate ownership of the domain. Do not configure TLS or the full site config until the certificate is issued.

---

## Step 11 — Issue TLS Certificate with Certbot

```bash
sudo certbot certonly --webroot \
    --webroot-path /var/www/letsencrypt \
    -d zedmora.mabombebeta.com \
    --email mabombebeta@gmail.com \
    --agree-tos \
    --no-eff-email

# Verify the certificate was issued:
sudo ls /etc/letsencrypt/live/zedmora.mabombebeta.com/
# Expected: cert.pem  chain.pem  fullchain.pem  privkey.pem
```

### Why this is necessary

Without TLS, browsers block Firestore WebSocket connections (used for real-time activity log updates) and the `Strict-Transport-Security` header cannot be sent. All production traffic must use HTTPS. Certbot's `--webroot` method writes the challenge token to disk and lets Nginx serve it over HTTP, which is why the temporary Nginx config was needed first.

---

## Step 12 — Install the Production Nginx Config

Remove the temporary config and install the full production config from the repository:

```bash
# Remove temporary config
sudo rm -f /etc/nginx/sites-enabled/zedmora-temp.conf \
           /etc/nginx/sites-available/zedmora-temp.conf

# Install rate-limit zones (must be in http{} context)
sudo cp /srv/apps/zedmora-backend/deploy/nginx-limits.conf \
        /etc/nginx/conf.d/zedmora-limits.conf

# Install the main site config
sudo cp /srv/apps/zedmora-backend/deploy/nginx.conf \
        /etc/nginx/sites-available/zedmora.conf

# Enable the site
sudo ln -sf /etc/nginx/sites-available/zedmora.conf \
            /etc/nginx/sites-enabled/zedmora.conf

# Test and reload
sudo nginx -t
sudo systemctl reload nginx
```

### Why this is necessary

The production Nginx config (`deploy/nginx.conf`) does several critical things that the temporary config does not:

1. **TLS termination**: References the Let's Encrypt certificates issued in Step 11.
2. **`location ^~ /dashboard/assets/` with `alias`**: Maps `/dashboard/assets/` to `frontend/dist/assets/`. This is the fix for the blank-page bug — without `alias`, Nginx would look for the JS bundle at `frontend/dist/dashboard/assets/...` (a path that doesn't exist), return 404, and React would never mount.
3. **`location ^~ /dashboard` with `alias` and SPA fallback**: Serves `frontend/dist/index.html` for all `/dashboard/*` paths so React Router can handle client-side routing.
4. **Root redirect**: Redirects `https://domain.com/` to `/dashboard/` so users don't land on a blank page.
5. **`/api/` proxy block**: Forwards API requests to the FastAPI/gunicorn process on `127.0.0.1:8888`.
6. **Security headers**: HSTS, X-Frame-Options, nosniff, etc.
7. **Rate limiting**: Uses the zones defined in `zedmora-limits.conf` to protect against abuse.

> **Critical Nginx detail — `alias` vs `root`:**
> 
> - `root /path` **appends** the full URI: `root /dist` + request `/dashboard/assets/app.js` → looks for `/dist/dashboard/assets/app.js`
> - `alias /path/` **replaces** the matched location prefix: `location /dashboard/assets/` + `alias /dist/assets/` + request `/dashboard/assets/app.js` → looks for `/dist/assets/app.js`
> 
> Since Vite writes assets to `dist/assets/` but `index.html` references them as `/dashboard/assets/...`, only `alias` produces the correct physical path.

> **Critical Nginx detail — `^~` modifier:**
>
> Without `^~`, Nginx tests regex `location` blocks (like `~* \.js$`) after finding a prefix match. A regex match overrides a prefix match and would use the wrong file path. The `^~` on `location ^~ /dashboard` and `location ^~ /dashboard/assets/` tells Nginx: "this prefix won the match — skip all regex evaluation."

---

## Step 13 — Install and Start Systemd Services

```bash
# Copy service and timer units
sudo cp /srv/apps/zedmora-backend/deploy/zedmora-api.service \
        /etc/systemd/system/zedmora-api.service

sudo cp /srv/apps/zedmora-backend/deploy/zedmora-pipeline.service \
        /etc/systemd/system/zedmora-pipeline.service

sudo cp /srv/apps/zedmora-backend/deploy/zedmora-pipeline.timer \
        /etc/systemd/system/zedmora-pipeline.timer

# Reload systemd to discover the new units
sudo systemctl daemon-reload

# Enable the API service (starts automatically on boot)
sudo systemctl enable --now zedmora-api.service

# Enable the pipeline timer (not the service directly — the timer activates it)
sudo systemctl enable --now zedmora-pipeline.timer

# Check that both are running
sudo systemctl status zedmora-api.service
sudo systemctl list-timers zedmora-pipeline.timer
```

### Why this is necessary

- **`zedmora-api.service`**: Runs `gunicorn` with 2 uvicorn workers bound to `127.0.0.1:8888`. This is the FastAPI backend that serves `/api/*` and `/health`. It must be running continuously for the dashboard to load data.
- **`zedmora-pipeline.service`**: Executes one complete ingestion pass (discover → deduplicate → upload → catalog). It is a `oneshot` service — not continuously running.
- **`zedmora-pipeline.timer`**: Activates `zedmora-pipeline.service` four times per day at 02:00, 08:00, 14:00, and 20:00 UTC. You enable the **timer** (not the service directly) to use scheduled execution.
- **`daemon-reload`**: Required after adding or modifying systemd unit files. Without it, systemd operates on stale cached unit definitions.
- **Hardening options** (`NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=strict`): These prevent the service process from escalating privileges, accessing other users' tmp files, or writing outside designated directories.

---

## Step 14 — Verify the Health Endpoint

```bash
# Check API is responding (should return JSON, even if status is degraded)
curl -s http://127.0.0.1:8888/health | python3 -m json.tool

# Expected (minimum viable — degraded is acceptable until credentials are wired up):
# {
#   "status": "unhealthy",
#   "connectivity": {"firestore": "...", "dailymotion_api": "..."}
# }

# From outside the server (through Nginx + TLS):
curl -s https://zedmora.mabombebeta.com/health | python3 -m json.tool
```

### Why this is necessary

The health endpoint proves that gunicorn and uvicorn are running and that Nginx is correctly proxying `/health` to port 8888. A `status: "unhealthy"` response means the API is up but cannot reach Firebase or Dailymotion (check credentials). A connection refused or 502 means gunicorn is not running — check `sudo journalctl -u zedmora-api -n 50`.

---

## Step 15 — Verify the Dashboard Loads

```bash
# Smoke test: check that /dashboard/ returns 200
curl -s -o /dev/null -w "%{http_code}\n" https://zedmora.mabombebeta.com/dashboard/
# Expected: 200

# Check that the JS bundle is reachable (replace the hash with the actual filename)
JS_FILE=$(grep -o 'index-[A-Za-z0-9]*.js' \
    /srv/apps/zedmora-backend/frontend/dist/index.html | head -1)
curl -s -o /dev/null -w "%{http_code}\n" \
    "https://zedmora.mabombebeta.com/dashboard/assets/${JS_FILE}"
# Expected: 200  (was 404 before the alias fix)

# Bare root should redirect to /dashboard/
curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" \
    https://zedmora.mabombebeta.com/
# Expected: 302 https://zedmora.mabombebeta.com/dashboard/
```

Open a browser and visit `https://zedmora.mabombebeta.com/`. You should be redirected to `/dashboard/` and see the full Zedmora dashboard UI.

### Why this is necessary

The blank-page symptom (only "Skip to main content" visible) is caused by a 404 on the JavaScript bundle. React cannot mount without its bundle. These `curl` checks confirm that Nginx is correctly serving the bundle and that the `alias` directive is working. If you see a 404 on the JS file, verify:
1. The `frontend/dist/assets/` directory contains the JS file.
2. The Nginx config uses `alias` (not `root`) for the `/dashboard/assets/` location.
3. Nginx was reloaded after the config change (`sudo systemctl reload nginx`).

---

## Step 16 — Run the First Pipeline Pass (Optional)

To ingest videos immediately without waiting for the timer:

```bash
sudo systemctl start zedmora-pipeline.service

# Follow the logs in real time
sudo journalctl -u zedmora-pipeline -f
```

### Why this is necessary

The pipeline timer first fires at the next scheduled UTC time (02:00 / 08:00 / 14:00 / 20:00). If you want to test ingestion immediately after setup, you can trigger the one-shot service manually. This is the equivalent of running `python -m src.orchestrator.orchestrator` but with all the correct environment variables and working directory from the systemd unit.

---

## Step 17 — Set Up Automatic TLS Renewal

Certbot installs a systemd timer that auto-renews certificates 30 days before expiry. Verify it is active:

```bash
sudo systemctl status certbot.timer
# or
sudo systemctl list-timers certbot.timer
```

If not active:

```bash
sudo systemctl enable --now certbot.timer
```

Test renewal without actually renewing:

```bash
sudo certbot renew --dry-run
```

### Why this is necessary

Let's Encrypt certificates expire every 90 days. Without automatic renewal, the certificate will expire, browsers will show a security warning, and all HTTPS traffic will fail. The certbot timer renews the certificate automatically; Nginx must be reloaded after renewal to pick up the new certificate (certbot's nginx plugin handles this automatically when installed via `python3-certbot-nginx`).

---

## Quick Maintenance Reference

```bash
# View API service logs
sudo journalctl -u zedmora-api -f

# View pipeline run logs
sudo journalctl -u zedmora-pipeline --no-pager -n 100

# Restart the API (e.g., after a code change)
sudo systemctl restart zedmora-api

# Check when the next pipeline run is scheduled
sudo systemctl list-timers zedmora-pipeline.timer

# Trigger a pipeline run immediately
sudo systemctl start zedmora-pipeline.service

# Redeploy from git (full deploy.sh workflow)
cd /srv/apps/zedmora-backend && bash deploy/deploy.sh

# Reload Nginx after config changes
sudo nginx -t && sudo systemctl reload nginx

# Check API health
curl -s http://127.0.0.1:8888/health | python3 -m json.tool
```

---

## Troubleshooting

### Dashboard shows "Skip to main content" only (blank page)

The JavaScript bundle is returning 404. This means the Nginx `alias` directive for `/dashboard/assets/` is missing or incorrect.

```bash
# Identify the JS bundle filename from the built index.html
grep -o 'index-[A-Za-z0-9]*.js' /srv/apps/zedmora-backend/frontend/dist/index.html

# Test if Nginx can serve it
curl -s -o /dev/null -w "%{http_code}\n" \
  https://zedmora.mabombebeta.com/dashboard/assets/<filename>.js
# 200 = working; 404 = alias is wrong or nginx not reloaded

# Verify the nginx alias is present
grep -A3 'dashboard/assets' /etc/nginx/sites-available/zedmora.conf
# Must show: alias /srv/apps/zedmora-backend/frontend/dist/assets/;

# Reload nginx
sudo nginx -t && sudo systemctl reload nginx
```

### API returns 502 Bad Gateway

The gunicorn process is not running.

```bash
sudo systemctl status zedmora-api
sudo journalctl -u zedmora-api -n 50 --no-pager
# Common causes: missing env file, wrong Python path, port conflict
```

### Health reports `firestore: FAIL`

The Firebase Admin SDK cannot authenticate.

```bash
# Verify the credentials file exists and has the right permissions
ls -la /srv/apps/zedmora-backend/credentials/firebase-service-account.json
# Must be readable by user mabo (chmod 600 with mabo ownership)

# Verify the env file references the correct path
grep FIREBASE /srv/apps/zedmora-backend/app-api.env
```

### Frontend Firebase errors in the browser console

The `VITE_FIREBASE_*` values were baked incorrectly. You must rebuild:

```bash
# Edit the production env file with correct values
nano /srv/apps/zedmora-backend/frontend/.env.production

# Rebuild the frontend
npm --prefix /srv/apps/zedmora-backend/frontend ci
npm --prefix /srv/apps/zedmora-backend/frontend run build

# No nginx reload needed — Nginx reads the files from disk on each request
```

### Pipeline runs but uploads nothing

Check that `SOURCE_CHANNELS` is populated in `src/orchestrator/orchestrator.py` and that the Dailymotion credentials in `app-pipeline.env` are correct.

```bash
# Trigger a run and watch logs
sudo systemctl start zedmora-pipeline.service
sudo journalctl -u zedmora-pipeline -f
```
