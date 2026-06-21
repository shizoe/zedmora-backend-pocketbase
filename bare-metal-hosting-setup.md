# Bare-Metal Multi-App Hosting Environment: ARM64 Ubuntu

> **Target:** Ubuntu 22.04.5 LTS · aarch64 · User `mabo` · App root `/srv/apps/`
> **Constraint:** No Docker, no containers, no emulation — native processes only.

---

## Status Audit (as of 2026-06-20)

| Component | Status | Notes |
|---|---|---|
| OS: Ubuntu 22.04 LTS aarch64 | ✅ Done | Correct platform |
| Core tools (git, curl, build-essential, htop) | ✅ Done | All installed |
| `/srv/apps` directory (mabo:mabo) | ✅ Done | Exists, correct ownership |
| Nginx | ✅ Active | v1.18.0, 2 sites live |
| Certbot | ⚠️ Partial | v1.21.0 via apt (not snap — functional but older) |
| UFW | ❌ Not configured | Package present, firewall inactive |
| Node.js LTS (arm64) | ✅ Done | v24.17.0 arm64 |
| npm | ✅ Done | v11.13.0 |
| PM2 | ✅ Done | v6.0.8 |
| Python 3 + pip + venv | ✅ Done | Python 3.10.12 |
| PHP + php-fpm | ❌ Not installed | — |
| Java (OpenJDK) | ❌ Not installed | — |
| .NET Runtime | ❌ Not installed | — |
| `/var/log/apps` directory | ❌ Not created | — |
| `systemd app@.service` template | ❌ Not created | — |
| Deploy scripts | ❌ Not created | — |
| Fail2Ban | ❌ Not installed | — |
| Nginx `nginx.conf` optimised | ❌ Not applied | Default Ubuntu config active |
| Nginx worker tuning | ❌ Not applied | — |

---

## 1. System Initialization & Core Services

### 1.1 — Package Updates & Essential Tools

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y \
  git curl wget gnupg2 ca-certificates lsb-release \
  build-essential htop unzip zip rsync \
  software-properties-common apt-transport-https \
  ufw fail2ban logrotate
```

### 1.2 — Application Directory Structure

```bash
sudo mkdir -p /srv/apps
sudo chown mabo:mabo /srv/apps
sudo chmod 755 /srv/apps

sudo mkdir -p /var/log/apps
sudo chown mabo:mabo /var/log/apps
sudo chmod 755 /var/log/apps
```

### 1.3 — Nginx Installation & Initial Configuration

```bash
sudo apt install -y nginx
sudo systemctl enable nginx
sudo systemctl start nginx

# Remove the default site immediately
sudo rm -f /etc/nginx/sites-enabled/default

# Create directory for Let's Encrypt ACME challenges
sudo mkdir -p /var/www/letsencrypt/.well-known/acme-challenge
sudo chown -R www-data:www-data /var/www/letsencrypt
```

### 1.4 — Certbot Installation (SNAP for latest ARM64 build)

```bash
# Remove apt-installed certbot to avoid version conflicts
sudo apt remove -y certbot python3-certbot-nginx 2>/dev/null || true

# Install via snap (official recommended path, ARM64 supported)
sudo snap install core
sudo snap refresh core
sudo snap install --classic certbot
sudo ln -sf /snap/bin/certbot /usr/bin/certbot
sudo snap set certbot trust-plugin-with-root=ok
sudo snap install certbot-nginx
```

### 1.5 — UFW Firewall Configuration

```bash
sudo ufw --force reset
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp comment 'SSH'
sudo ufw allow 80/tcp comment 'HTTP'
sudo ufw allow 443/tcp comment 'HTTPS'
sudo ufw --force enable
sudo ufw status verbose
```

---

## 2. Native Language Runtimes Installation

### 2.1 — Node.js LTS (via NodeSource, ARM64-native)

```bash
curl -fsSL https://deb.nodesource.com/setup_lts.x | sudo -E bash -
sudo apt install -y nodejs

# Verify ARM64 binary
node -p "process.arch"   # must print: arm64
node --version
npm --version
```

### 2.2 — Python 3 + pip + venv

```bash
sudo apt install -y \
  python3 \
  python3-pip \
  python3-venv \
  python3-dev \
  python3-wheel

sudo update-alternatives --install /usr/bin/python python /usr/bin/python3 1

python --version
pip3 --version
```

### 2.3 — PHP + php-fpm

```bash
sudo add-apt-repository -y ppa:ondrej/php
sudo apt update

PHP_VER="8.3"
sudo apt install -y \
  php${PHP_VER} \
  php${PHP_VER}-fpm \
  php${PHP_VER}-cli \
  php${PHP_VER}-common \
  php${PHP_VER}-mbstring \
  php${PHP_VER}-xml \
  php${PHP_VER}-curl \
  php${PHP_VER}-zip \
  php${PHP_VER}-bcmath \
  php${PHP_VER}-intl \
  php${PHP_VER}-gd \
  php${PHP_VER}-mysql \
  php${PHP_VER}-pgsql \
  php${PHP_VER}-redis \
  php${PHP_VER}-opcache

sudo systemctl enable php${PHP_VER}-fpm
sudo systemctl start php${PHP_VER}-fpm

php --version
```

### 2.4 — OpenJDK (ARM64-native via Ubuntu repos)

```bash
sudo apt install -y openjdk-21-jdk-headless

JAVA_HOME_PATH=$(dirname $(dirname $(readlink -f $(which java))))
echo "JAVA_HOME=${JAVA_HOME_PATH}" | sudo tee /etc/environment.d/10-java.conf
export JAVA_HOME="${JAVA_HOME_PATH}"

java -version
java -XshowSettings:property -version 2>&1 | grep "os.arch"  # must show: aarch64
```

### 2.5 — .NET Runtime (ARM64-native via Microsoft feed)

```bash
wget -q https://packages.microsoft.com/config/ubuntu/$(lsb_release -rs)/packages-microsoft-prod.deb \
  -O /tmp/packages-microsoft-prod.deb
sudo dpkg -i /tmp/packages-microsoft-prod.deb
rm /tmp/packages-microsoft-prod.deb

sudo apt update
sudo apt install -y aspnetcore-runtime-8.0

dotnet --info | grep -E "RID|Architecture"  # must show: linux-arm64
```

---

## 3. Process Management & Nginx Architecture

### 3.1 — PM2 Global Installation

```bash
sudo npm install -g pm2

pm2 startup systemd -u mabo --hp /home/mabo
# Execute the command pm2 prints, then:
pm2 save

pm2 --version
```

### 3.2 — Systemd Template Service (`/etc/systemd/system/app@.service`)

```bash
sudo tee /etc/systemd/system/app@.service > /dev/null << 'EOF'
[Unit]
Description=App Service: %i
After=network.target

[Service]
Type=exec
WorkingDirectory=/srv/apps/%i
EnvironmentFile=/srv/apps/%i/app.env

# APP_CMD is defined in each app's app.env file:
#   Python:  APP_CMD=/srv/apps/myapp/.venv/bin/gunicorn app:application --workers 2 --bind 127.0.0.1:8001
#   Java:    APP_CMD=/usr/bin/java -jar /srv/apps/myapp/app.jar --server.port=8002
#   .NET:    APP_CMD=/usr/bin/dotnet /srv/apps/myapp/MyApp.dll --urls=http://127.0.0.1:8003
ExecStart=/bin/sh -c "${APP_CMD}"

User=${APP_USER}
Group=${APP_USER}

NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=/srv/apps/%i /var/log/apps/%i

StandardOutput=append:/var/log/apps/%i/app.log
StandardError=append:/var/log/apps/%i/app.log

Restart=always
RestartSec=5
StartLimitIntervalSec=60
StartLimitBurst=3
TimeoutStopSec=30
KillMode=mixed
KillSignal=SIGTERM

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
```

**Register an app using the template:**

```bash
# Create /srv/apps/myapi/app.env
cat > /srv/apps/myapi/app.env << 'EOF'
APP_USER=mabo
APP_CMD=/srv/apps/myapi/.venv/bin/gunicorn main:app --workers 2 --worker-class uvicorn.workers.UvicornWorker --bind 127.0.0.1:8001

DATABASE_URL=postgresql://user:pass@localhost/mydb
SECRET_KEY=changeme
EOF

sudo mkdir -p /var/log/apps/myapi
sudo chown mabo:mabo /var/log/apps/myapi

sudo systemctl enable app@myapi
sudo systemctl start app@myapi
sudo systemctl status app@myapi
```

### 3.3 — Optimised Nginx Configuration (`/etc/nginx/nginx.conf`)

```bash
sudo tee /etc/nginx/nginx.conf > /dev/null << 'EOF'
user www-data;
worker_processes auto;
worker_rlimit_nofile 8192;

pid /run/nginx.pid;
include /etc/nginx/modules-enabled/*.conf;

events {
    worker_connections 1024;
    use epoll;
    multi_accept on;
}

http {
    sendfile           on;
    tcp_nopush         on;
    tcp_nodelay        on;
    keepalive_timeout  65;
    keepalive_requests 1000;
    types_hash_max_size 2048;
    server_tokens      off;

    include /etc/nginx/mime.types;
    default_type application/octet-stream;

    log_format main '$remote_addr - $remote_user [$time_local] '
                    '"$request" $status $body_bytes_sent '
                    '"$http_referer" "$http_user_agent" '
                    'rt=$request_time uct=$upstream_connect_time '
                    'uht=$upstream_header_time urt=$upstream_response_time';

    access_log /var/log/nginx/access.log main buffer=16k flush=5s;
    error_log  /var/log/nginx/error.log warn;

    gzip              on;
    gzip_vary         on;
    gzip_proxied      any;
    gzip_comp_level   5;
    gzip_buffers      16 8k;
    gzip_http_version 1.1;
    gzip_min_length   256;
    gzip_types
        text/plain
        text/css
        text/xml
        text/javascript
        application/javascript
        application/x-javascript
        application/json
        application/xml
        application/xml+rss
        application/atom+xml
        application/rss+xml
        image/svg+xml
        font/truetype
        font/opentype
        application/vnd.ms-fontobject;

    client_max_body_size    50m;
    client_body_buffer_size 128k;
    client_header_timeout   15s;
    client_body_timeout     15s;
    send_timeout            15s;

    proxy_connect_timeout   10s;
    proxy_send_timeout      60s;
    proxy_read_timeout      60s;
    proxy_buffering         on;
    proxy_buffer_size       8k;
    proxy_buffers           8 16k;
    proxy_busy_buffers_size 32k;

    limit_req_zone $binary_remote_addr zone=api:10m rate=30r/s;
    limit_req_zone $binary_remote_addr zone=general:10m rate=60r/s;

    ssl_protocols             TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_cache         shared:SSL:10m;
    ssl_session_timeout       1d;
    ssl_session_tickets       off;
    ssl_stapling              on;
    ssl_stapling_verify       on;
    resolver                  1.1.1.1 8.8.8.8 valid=300s;
    resolver_timeout          5s;

    include /etc/nginx/sites-enabled/*.conf;
    include /etc/nginx/conf.d/*.conf;
}
EOF
```

### 3.4 — Nginx Virtual Host Template (Reverse Proxy + Static SPA)

Save as `/etc/nginx/sites-available/<appname>.conf`:

```nginx
upstream myapp_backend {
    server 127.0.0.1:8001;
    keepalive 32;
}

server {
    listen 80;
    listen [::]:80;
    server_name myapp.example.com;

    location /.well-known/acme-challenge/ {
        root /var/www/letsencrypt;
        try_files $uri =404;
    }

    location / {
        return 301 https://$host$request_uri;
    }
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    http2 on;
    server_name myapp.example.com;

    ssl_certificate     /etc/letsencrypt/live/myapp.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/myapp.example.com/privkey.pem;
    include             /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam         /etc/letsencrypt/ssl-dhparams.pem;

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
    add_header X-Frame-Options           "SAMEORIGIN" always;
    add_header X-Content-Type-Options    "nosniff" always;
    add_header Referrer-Policy           "strict-origin-when-cross-origin" always;
    add_header Permissions-Policy        "camera=(), microphone=(), geolocation=()" always;

    access_log /var/log/nginx/myapp.access.log main;
    error_log  /var/log/nginx/myapp.error.log warn;

    root /srv/apps/myapp/frontend/dist;
    index index.html;

    location ~* \.(js|css|png|jpg|jpeg|gif|ico|svg|woff|woff2|ttf|eot)$ {
        expires 1y;
        add_header Cache-Control "public, immutable";
        try_files $uri =404;
    }

    location /api/ {
        limit_req zone=api burst=50 nodelay;

        proxy_pass         http://myapp_backend;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host  $host;
        proxy_set_header X-Forwarded-Port  $server_port;

        # WebSocket support
        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection "upgrade";
    }

    location / {
        limit_req zone=general burst=100 nodelay;
        try_files $uri $uri/ /index.html;
    }

    location ~ /\. {
        deny all;
        return 404;
    }
}
```

Enable a site:

```bash
sudo ln -sf /etc/nginx/sites-available/myapp.conf /etc/nginx/sites-enabled/myapp.conf
sudo nginx -t && sudo systemctl reload nginx
```

---

## 4. Automated Deployment Blueprints

### 4.1 — `deploy-node.sh`

```bash
#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# Usage: ./deploy-node.sh <app_name> <git_repo_url> [branch]

readonly APPS_ROOT="/srv/apps"
readonly NGINX_AVAILABLE="/etc/nginx/sites-available"
readonly NGINX_ENABLED="/etc/nginx/sites-enabled"
readonly LOG_DIR="/var/log/apps"
readonly DEPLOY_USER="mabo"

if [[ $# -lt 2 ]]; then
    echo "Usage: $0 <app_name> <git_repo_url> [branch]"
    exit 1
fi

APP_NAME="${1}"
GIT_REPO="${2}"
BRANCH="${3:-main}"
APP_DIR="${APPS_ROOT}/${APP_NAME}"

log()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [INFO]  ${*}"; }
err()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [ERROR] ${*}" >&2; }
step() { echo ""; echo "========================================"; echo "  ${*}"; echo "========================================"; }

if [[ "$(whoami)" != "${DEPLOY_USER}" ]]; then
    err "Must run as ${DEPLOY_USER}"; exit 1
fi

if ! command -v node &>/dev/null; then err "Node.js not found"; exit 1; fi
if ! command -v pm2 &>/dev/null; then err "PM2 not found. Run: sudo npm install -g pm2"; exit 1; fi

step "PHASE 1: Repository Setup — ${APP_NAME}"
if [[ -d "${APP_DIR}/.git" ]]; then
    log "Pulling latest from branch '${BRANCH}'"
    git -C "${APP_DIR}" fetch origin
    git -C "${APP_DIR}" checkout "${BRANCH}"
    git -C "${APP_DIR}" reset --hard "origin/${BRANCH}"
    git -C "${APP_DIR}" clean -fd
else
    log "Cloning ${GIT_REPO} (branch: ${BRANCH})"
    mkdir -p "${APP_DIR}"
    git clone --branch "${BRANCH}" --single-branch "${GIT_REPO}" "${APP_DIR}"
fi

cd "${APP_DIR}"
GIT_SHA=$(git rev-parse --short HEAD)
log "Deployed commit: ${GIT_SHA}"

step "PHASE 2: Dependency Installation"
log "Running npm ci"
npm ci --omit=dev

if node -e "require('./package.json').scripts.build" 2>/dev/null; then
    log "Running npm run build"
    npm run build
else
    log "No build script — skipping"
fi

step "PHASE 3: PM2 Ecosystem Configuration"
if [[ ! -f "ecosystem.config.js" ]]; then
    log "Generating default ecosystem.config.js"
    cat > ecosystem.config.js << EOF
module.exports = {
  apps: [
    {
      name: '${APP_NAME}',
      script: './src/server.js',
      instances: 'max',
      exec_mode: 'cluster',
      autorestart: true,
      watch: false,
      max_memory_restart: '300M',
      env: {
        NODE_ENV: 'production',
        PORT: 3000,
      },
      error_file: '/var/log/apps/${APP_NAME}/pm2-error.log',
      out_file: '/var/log/apps/${APP_NAME}/pm2-out.log',
      merge_logs: true,
      log_date_format: 'YYYY-MM-DD HH:mm:ss Z',
    },
  ],
};
EOF
fi

step "PHASE 4: Log Directory"
mkdir -p "${LOG_DIR}/${APP_NAME}"

step "PHASE 5: PM2 Process Management"
if pm2 describe "${APP_NAME}" &>/dev/null; then
    log "Reloading existing PM2 process (zero-downtime)"
    pm2 reload "${APP_DIR}/ecosystem.config.js" --update-env
else
    log "Starting new PM2 process"
    pm2 start "${APP_DIR}/ecosystem.config.js"
fi
pm2 save

step "PHASE 6: Nginx Virtual Host Activation"
NGINX_TEMPLATE="${APP_DIR}/nginx.conf"
NGINX_SITE="${NGINX_AVAILABLE}/${APP_NAME}.conf"
NGINX_LINK="${NGINX_ENABLED}/${APP_NAME}.conf"

if [[ -f "${NGINX_TEMPLATE}" ]]; then
    sudo cp "${NGINX_TEMPLATE}" "${NGINX_SITE}"
    [[ ! -L "${NGINX_LINK}" ]] && sudo ln -sf "${NGINX_SITE}" "${NGINX_LINK}"
    if sudo nginx -t; then
        sudo systemctl reload nginx
        log "Nginx reloaded"
    else
        err "Nginx config test FAILED — not reloading"; exit 1
    fi
else
    log "No nginx.conf in repo — skipping Nginx step"
fi

step "DEPLOYMENT COMPLETE"
log "App: ${APP_NAME} | Commit: ${GIT_SHA} | Branch: ${BRANCH}"
pm2 show "${APP_NAME}" | grep -E "status|uptime|memory|cpu"
```

### 4.2 — `deploy-python.sh`

```bash
#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# Usage: ./deploy-python.sh <app_name> <git_repo_url> [branch] [port]

readonly APPS_ROOT="/srv/apps"
readonly NGINX_AVAILABLE="/etc/nginx/sites-available"
readonly NGINX_ENABLED="/etc/nginx/sites-enabled"
readonly LOG_DIR="/var/log/apps"
readonly DEPLOY_USER="mabo"
readonly PYTHON_BIN="/usr/bin/python3"

if [[ $# -lt 2 ]]; then
    echo "Usage: $0 <app_name> <git_repo_url> [branch] [port]"
    exit 1
fi

APP_NAME="${1}"
GIT_REPO="${2}"
BRANCH="${3:-main}"
APP_PORT="${4:-8001}"
APP_DIR="${APPS_ROOT}/${APP_NAME}"
VENV_DIR="${APP_DIR}/.venv"

log()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [INFO]  ${*}"; }
err()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [ERROR] ${*}" >&2; }
step() { echo ""; echo "========================================"; echo "  ${*}"; echo "========================================"; }

if [[ "$(whoami)" != "${DEPLOY_USER}" ]]; then
    err "Must run as ${DEPLOY_USER}"; exit 1
fi
if ! command -v python3 &>/dev/null; then err "python3 not found"; exit 1; fi

step "PHASE 1: Repository Setup — ${APP_NAME}"
if [[ -d "${APP_DIR}/.git" ]]; then
    log "Pulling latest from branch '${BRANCH}'"
    git -C "${APP_DIR}" fetch origin
    git -C "${APP_DIR}" checkout "${BRANCH}"
    git -C "${APP_DIR}" reset --hard "origin/${BRANCH}"
    git -C "${APP_DIR}" clean -fd
else
    log "Cloning ${GIT_REPO} (branch: ${BRANCH})"
    mkdir -p "${APP_DIR}"
    git clone --branch "${BRANCH}" --single-branch "${GIT_REPO}" "${APP_DIR}"
fi

cd "${APP_DIR}"
GIT_SHA=$(git rev-parse --short HEAD)
log "Deployed commit: ${GIT_SHA}"

step "PHASE 2: Virtual Environment"
if [[ ! -d "${VENV_DIR}" ]]; then
    log "Creating virtualenv at ${VENV_DIR}"
    "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/pip" install --upgrade pip wheel setuptools --quiet

step "PHASE 3: Dependency Installation"
if [[ ! -f "requirements.txt" ]]; then
    err "No requirements.txt found"; exit 1
fi
"${VENV_DIR}/bin/pip" install -r requirements.txt --quiet

WORKERS=2
if "${VENV_DIR}/bin/pip" show uvicorn &>/dev/null; then
    log "uvicorn detected — configuring ASGI"
    if [[ -f "main.py" ]]; then APP_MODULE="main:app"
    elif [[ -f "app.py" ]]; then APP_MODULE="app:app"
    elif [[ -f "asgi.py" ]]; then APP_MODULE="asgi:app"
    else APP_MODULE="main:app"; log "WARNING: defaulting entrypoint to 'main:app' — adjust in app.env if needed"
    fi
    "${VENV_DIR}/bin/pip" install gunicorn "uvicorn[standard]" --quiet
    APP_CMD="${VENV_DIR}/bin/gunicorn ${APP_MODULE} --workers ${WORKERS} --worker-class uvicorn.workers.UvicornWorker --bind 127.0.0.1:${APP_PORT} --access-logfile /var/log/apps/${APP_NAME}/gunicorn-access.log --error-logfile /var/log/apps/${APP_NAME}/gunicorn-error.log --log-level info --timeout 60 --graceful-timeout 30 --keep-alive 5"
elif "${VENV_DIR}/bin/pip" show gunicorn &>/dev/null; then
    log "gunicorn detected — configuring WSGI"
    if [[ -f "wsgi.py" ]]; then APP_MODULE="wsgi:app"
    elif [[ -f "app.py" ]]; then APP_MODULE="app:app"
    else APP_MODULE="wsgi:app"; log "WARNING: defaulting entrypoint to 'wsgi:app' — adjust in app.env if needed"
    fi
    APP_CMD="${VENV_DIR}/bin/gunicorn ${APP_MODULE} --workers ${WORKERS} --bind 127.0.0.1:${APP_PORT} --access-logfile /var/log/apps/${APP_NAME}/gunicorn-access.log --error-logfile /var/log/apps/${APP_NAME}/gunicorn-error.log --log-level info --timeout 60 --graceful-timeout 30 --keep-alive 5"
else
    err "Neither gunicorn nor uvicorn in requirements.txt"; exit 1
fi

step "PHASE 4: Log Directory & Environment File"
mkdir -p "${LOG_DIR}/${APP_NAME}"

ENV_FILE="${APP_DIR}/app.env"
if [[ ! -f "${ENV_FILE}" ]]; then
    log "Creating ${ENV_FILE}"
    cat > "${ENV_FILE}" << EOF
APP_USER=${DEPLOY_USER}
APP_CMD=${APP_CMD}

APP_ENV=production
APP_PORT=${APP_PORT}
# DATABASE_URL=postgresql://user:pass@localhost/mydb
# SECRET_KEY=changeme
EOF
else
    log "Updating APP_CMD in existing ${ENV_FILE}"
    sed -i "s|^APP_CMD=.*|APP_CMD=${APP_CMD}|" "${ENV_FILE}"
fi

step "PHASE 5: Systemd Service Management"
sudo systemctl daemon-reload

if sudo systemctl is-active --quiet "app@${APP_NAME}"; then
    log "Restarting app@${APP_NAME}"
    sudo systemctl restart "app@${APP_NAME}"
else
    log "Enabling and starting app@${APP_NAME}"
    sudo systemctl enable "app@${APP_NAME}"
    sudo systemctl start "app@${APP_NAME}"
fi

sleep 2
if sudo systemctl is-active --quiet "app@${APP_NAME}"; then
    log "Service app@${APP_NAME} is ACTIVE"
else
    err "Service FAILED. Check: sudo journalctl -u app@${APP_NAME} -n 50 --no-pager"
    exit 1
fi

step "PHASE 6: Nginx Virtual Host Activation"
NGINX_TEMPLATE="${APP_DIR}/nginx.conf"
NGINX_SITE="${NGINX_AVAILABLE}/${APP_NAME}.conf"
NGINX_LINK="${NGINX_ENABLED}/${APP_NAME}.conf"

if [[ -f "${NGINX_TEMPLATE}" ]]; then
    sudo cp "${NGINX_TEMPLATE}" "${NGINX_SITE}"
    [[ ! -L "${NGINX_LINK}" ]] && sudo ln -sf "${NGINX_SITE}" "${NGINX_LINK}"
    if sudo nginx -t; then
        sudo systemctl reload nginx
        log "Nginx reloaded"
    else
        err "Nginx config test FAILED — not reloading"; exit 1
    fi
else
    log "No nginx.conf in repo — skipping Nginx step"
    log "Tip: create ${APP_DIR}/nginx.conf pointing upstream to 127.0.0.1:${APP_PORT} and re-run"
fi

step "DEPLOYMENT COMPLETE"
log "App: ${APP_NAME} | Commit: ${GIT_SHA} | Branch: ${BRANCH} | Port: 127.0.0.1:${APP_PORT}"
sudo systemctl status "app@${APP_NAME}" --no-pager -l | head -20
```

### 4.3 — `deploy-php.sh`

```bash
#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# Usage: ./deploy-php.sh <app_name> <git_repo_url> [branch] [php_version]

readonly APPS_ROOT="/srv/apps"
readonly NGINX_AVAILABLE="/etc/nginx/sites-available"
readonly NGINX_ENABLED="/etc/nginx/sites-enabled"
readonly LOG_DIR="/var/log/apps"
readonly DEPLOY_USER="mabo"
readonly COMPOSER_BIN="/usr/local/bin/composer"

if [[ $# -lt 2 ]]; then
    echo "Usage: $0 <app_name> <git_repo_url> [branch] [php_version]"
    exit 1
fi

APP_NAME="${1}"
GIT_REPO="${2}"
BRANCH="${3:-main}"
PHP_VER="${4:-8.3}"
APP_DIR="${APPS_ROOT}/${APP_NAME}"
FPM_POOL_DIR="/etc/php/${PHP_VER}/fpm/pool.d"
FPM_SOCKET="/run/php/php${PHP_VER}-fpm-${APP_NAME}.sock"

log()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [INFO]  ${*}"; }
err()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [ERROR] ${*}" >&2; }
step() { echo ""; echo "========================================"; echo "  ${*}"; echo "========================================"; }

if [[ "$(whoami)" != "${DEPLOY_USER}" ]]; then
    err "Must run as ${DEPLOY_USER}"; exit 1
fi
if ! systemctl list-units --type=service | grep -q "php${PHP_VER}-fpm"; then
    err "php${PHP_VER}-fpm not installed. Run: sudo apt install php${PHP_VER}-fpm"; exit 1
fi

if [[ ! -f "${COMPOSER_BIN}" ]]; then
    log "Installing Composer"
    EXPECTED_CHECKSUM="$(curl -s https://composer.github.io/installer.sig)"
    php -r "copy('https://getcomposer.org/installer', '/tmp/composer-setup.php');"
    ACTUAL_CHECKSUM="$(php -r "echo hash_file('sha384', '/tmp/composer-setup.php');")"
    if [[ "${EXPECTED_CHECKSUM}" != "${ACTUAL_CHECKSUM}" ]]; then
        err "Composer checksum verification FAILED"; rm /tmp/composer-setup.php; exit 1
    fi
    sudo php /tmp/composer-setup.php --install-dir=/usr/local/bin --filename=composer
    rm /tmp/composer-setup.php
fi

step "PHASE 1: Repository Setup — ${APP_NAME}"
if [[ -d "${APP_DIR}/.git" ]]; then
    log "Pulling latest from branch '${BRANCH}'"
    git -C "${APP_DIR}" fetch origin
    git -C "${APP_DIR}" checkout "${BRANCH}"
    git -C "${APP_DIR}" reset --hard "origin/${BRANCH}"
    git -C "${APP_DIR}" clean -fd
else
    log "Cloning ${GIT_REPO} (branch: ${BRANCH})"
    mkdir -p "${APP_DIR}"
    git clone --branch "${BRANCH}" --single-branch "${GIT_REPO}" "${APP_DIR}"
fi

cd "${APP_DIR}"
GIT_SHA=$(git rev-parse --short HEAD)
log "Deployed commit: ${GIT_SHA}"

step "PHASE 2: Composer Install"
if [[ -f "composer.json" ]]; then
    "${COMPOSER_BIN}" install --no-dev --no-interaction --prefer-dist \
        --optimize-autoloader --classmap-authoritative
else
    log "No composer.json — skipping"
fi

step "PHASE 3: File Permissions"
sudo chown -R "${DEPLOY_USER}:www-data" "${APP_DIR}"
sudo chmod -R 750 "${APP_DIR}"

for WRITABLE_DIR in storage bootstrap/cache var/cache var/log public/uploads; do
    if [[ -d "${APP_DIR}/${WRITABLE_DIR}" ]]; then
        sudo chmod -R 775 "${APP_DIR}/${WRITABLE_DIR}"
        log "Set 775 on ${WRITABLE_DIR}"
    fi
done

step "PHASE 4: Log Directory"
sudo mkdir -p "${LOG_DIR}/${APP_NAME}"
sudo chown "${DEPLOY_USER}:www-data" "${LOG_DIR}/${APP_NAME}"
sudo chmod 775 "${LOG_DIR}/${APP_NAME}"

step "PHASE 5: PHP-FPM Pool Configuration"
sudo tee "${FPM_POOL_DIR}/${APP_NAME}.conf" > /dev/null << EOF
[${APP_NAME}]
user = www-data
group = www-data

listen = ${FPM_SOCKET}
listen.owner = www-data
listen.group = www-data
listen.mode = 0660

pm = dynamic
pm.max_children      = 10
pm.start_servers     = 2
pm.min_spare_servers = 1
pm.max_spare_servers = 3
pm.max_requests      = 500

access.log = /var/log/apps/${APP_NAME}/fpm-access.log
slowlog    = /var/log/apps/${APP_NAME}/fpm-slow.log
request_slowlog_timeout = 5s

php_admin_value[error_log]           = /var/log/apps/${APP_NAME}/php-error.log
php_admin_flag[log_errors]           = on
php_admin_value[memory_limit]        = 128M
php_admin_value[upload_max_filesize] = 20M
php_admin_value[post_max_size]       = 20M
php_flag[display_errors]             = off
php_admin_value[open_basedir]        = ${APP_DIR}:/tmp:/var/log/apps/${APP_NAME}
EOF

sudo systemctl reload "php${PHP_VER}-fpm"
sleep 1
if ! sudo systemctl is-active --quiet "php${PHP_VER}-fpm"; then
    err "php${PHP_VER}-fpm FAILED after reload"; exit 1
fi

step "PHASE 6: Nginx Virtual Host (PHP-FPM)"
[[ -d "${APP_DIR}/public" ]] && DOC_ROOT="${APP_DIR}/public" || DOC_ROOT="${APP_DIR}"

NGINX_SITE="${NGINX_AVAILABLE}/${APP_NAME}.conf"
NGINX_LINK="${NGINX_ENABLED}/${APP_NAME}.conf"

if [[ -f "${APP_DIR}/nginx.conf" ]]; then
    sudo cp "${APP_DIR}/nginx.conf" "${NGINX_SITE}"
elif [[ ! -f "${NGINX_SITE}" ]]; then
    sudo tee "${NGINX_SITE}" > /dev/null << EOF
server {
    listen 80;
    listen [::]:80;
    server_name ${APP_NAME}.example.com;

    root  ${DOC_ROOT};
    index index.php index.html;

    access_log /var/log/nginx/${APP_NAME}.access.log main;
    error_log  /var/log/nginx/${APP_NAME}.error.log warn;

    location /.well-known/acme-challenge/ {
        root /var/www/letsencrypt;
        try_files \$uri =404;
    }

    location ~ \.php\$ {
        include snippets/fastcgi-php.conf;
        fastcgi_pass unix:${FPM_SOCKET};
        fastcgi_param SCRIPT_FILENAME \$realpath_root\$fastcgi_script_name;
        include fastcgi_params;
        fastcgi_intercept_errors on;
        fastcgi_read_timeout 60;
        fastcgi_buffer_size 16k;
        fastcgi_buffers 4 16k;
    }

    location / {
        try_files \$uri \$uri/ /index.php?\$query_string;
    }

    location ~* \.(js|css|png|jpg|jpeg|gif|ico|svg|woff|woff2)\$ {
        expires 30d;
        add_header Cache-Control "public, no-transform";
    }

    location ~ /\. { deny all; return 404; }
    location ~ ^/(composer\.json|composer\.lock|\.env|\.git) { deny all; return 404; }
}
EOF
fi

if [[ -f "${NGINX_SITE}" ]]; then
    [[ ! -L "${NGINX_LINK}" ]] && sudo ln -sf "${NGINX_SITE}" "${NGINX_LINK}"
    if sudo nginx -t; then
        sudo systemctl reload nginx
        log "Nginx reloaded"
    else
        err "Nginx config test FAILED — not reloading"; exit 1
    fi
fi

step "DEPLOYMENT COMPLETE"
log "App: ${APP_NAME} | Commit: ${GIT_SHA} | PHP: ${PHP_VER} | Socket: ${FPM_SOCKET}"
```

### 4.4 — Sudoers for Deploy User

```bash
sudo tee /etc/sudoers.d/mabo-deploy > /dev/null << 'EOF'
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl daemon-reload
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl enable app@*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl disable app@*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl start app@*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl stop app@*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart app@*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl reload app@*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl is-active *
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl status app@*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl reload nginx
mabo ALL=(ALL) NOPASSWD: /usr/bin/nginx -t
mabo ALL=(ALL) NOPASSWD: /usr/bin/cp /srv/apps/*/nginx.conf /etc/nginx/sites-available/*
mabo ALL=(ALL) NOPASSWD: /usr/bin/ln -sf /etc/nginx/sites-available/* /etc/nginx/sites-enabled/*
mabo ALL=(ALL) NOPASSWD: /usr/bin/systemctl reload php*-fpm
mabo ALL=(ALL) NOPASSWD: /usr/bin/tee /etc/php/*/fpm/pool.d/*.conf
mabo ALL=(ALL) NOPASSWD: /usr/bin/mkdir -p /var/log/apps/*
mabo ALL=(ALL) NOPASSWD: /usr/bin/chown * /var/log/apps/*
mabo ALL=(ALL) NOPASSWD: /usr/bin/chown -R * /srv/apps/*
mabo ALL=(ALL) NOPASSWD: /usr/bin/chmod -R * /srv/apps/*
EOF

sudo visudo -c -f /etc/sudoers.d/mabo-deploy
```

---

## 5. Hardening & Verification

### 5.1 — Disable Unnecessary Background Daemons

```bash
# Review what is running before disabling anything
systemctl list-unit-files --type=service --state=enabled

sudo systemctl disable --now cups.service cups-browsed.service 2>/dev/null || true
sudo systemctl disable --now bluetooth.service 2>/dev/null || true
sudo systemctl disable --now avahi-daemon.service avahi-daemon.socket 2>/dev/null || true
sudo systemctl disable --now ModemManager.service 2>/dev/null || true
sudo systemctl disable --now iscsid.service open-iscsi.service 2>/dev/null || true

# Disable unattended-upgrades — manage updates manually to avoid mid-deploy restarts
sudo systemctl disable --now unattended-upgrades.service
```

### 5.2 — Fail2Ban Configuration

```bash
sudo apt install -y fail2ban

sudo tee /etc/fail2ban/jail.local > /dev/null << 'EOF'
[DEFAULT]
bantime  = 3600
findtime = 600
maxretry = 5
backend  = systemd

[sshd]
enabled  = true
port     = ssh
logpath  = %(sshd_log)s

[nginx-http-auth]
enabled  = true
port     = http,https
logpath  = /var/log/nginx/error.log

[nginx-limit-req]
enabled  = true
port     = http,https
logpath  = /var/log/nginx/error.log
maxretry = 10
EOF

sudo systemctl enable fail2ban
sudo systemctl restart fail2ban
```

### 5.3 — SSL Certificate Issuance

```bash
# Run after DNS A records point to this server
sudo certbot --nginx -d myapp.example.com \
    --non-interactive --agree-tos \
    --email admin@example.com --redirect

# Verify auto-renewal
sudo systemctl status snap.certbot.renew.timer
sudo certbot renew --dry-run
```

### 5.4 — Verification Commands

```bash
# Firewall
sudo ufw status verbose

# Nginx
sudo nginx -t
sudo systemctl status nginx --no-pager
sudo nginx -T | grep -E "worker_processes|worker_connections|gzip"
curl -I http://localhost

# Port bindings — confirm each app is listening
sudo ss -tlnp | grep -E ':80|:443|:300[0-9]|:800[0-9]'

# Systemd apps
sudo systemctl status "app@myapi" --no-pager -l
sudo journalctl -u "app@myapi" -n 50 --no-pager

# PM2
pm2 list
pm2 monit

# PHP-FPM
sudo systemctl status php8.3-fpm --no-pager
sudo php-fpm8.3 -t

# Runtime architecture sanity checks
node -p "process.arch"
python3 -c "import platform; print(platform.machine())"
java -XshowSettings:property -version 2>&1 | grep os.arch
dotnet --info | grep RID

# Resource snapshot
free -h
df -h /srv/apps
ps aux | grep 'nginx: worker' | awk '{sum+=$6} END {print "Nginx workers RSS: " sum/1024 " MB"}'
```

---

## Quick Reference

| Component | Config Location | Reload Command |
|---|---|---|
| Nginx global | `/etc/nginx/nginx.conf` | `sudo systemctl reload nginx` |
| Nginx vhosts | `/etc/nginx/sites-available/*.conf` | `sudo nginx -t && sudo systemctl reload nginx` |
| PHP-FPM pools | `/etc/php/8.3/fpm/pool.d/*.conf` | `sudo systemctl reload php8.3-fpm` |
| Systemd template | `/etc/systemd/system/app@.service` | `sudo systemctl daemon-reload` |
| App env vars | `/srv/apps/<name>/app.env` | `sudo systemctl restart app@<name>` |
| PM2 (Node.js) | `/srv/apps/<name>/ecosystem.config.js` | `pm2 reload <name>` |
| UFW | — | `sudo ufw reload` |
| Fail2Ban | `/etc/fail2ban/jail.local` | `sudo systemctl restart fail2ban` |
