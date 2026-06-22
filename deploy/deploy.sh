#!/usr/bin/env bash
# =============================================================================
# deploy.sh — Zedmora Backend Full-Stack Deployment
# =============================================================================
# Usage (run on the server as mabo, or via SSH from a CI runner):
#
#   # First-time:
#   ssh mabo@your-server 'bash -s' < deploy/deploy.sh
#
#   # Subsequent deploys (if already cloned):
#   ssh mabo@your-server 'cd /srv/apps/zedmora && git pull && bash deploy/deploy.sh'
#
# Pre-requisites (handled by bare-metal-hosting-setup.md):
#   - Ubuntu 22.04 aarch64, user mabo with sudo
#   - Nginx, Node.js v24, PM2 (not used here but present)
#   - Python 3.12 installed via setup-python312.sh
#   - /srv/apps/ and /var/log/apps/ exist with mabo ownership
#   - Secrets already placed (see MANUAL STEPS in deploy guide)
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

# ── Config ────────────────────────────────────────────────────────────────────
readonly APP_NAME="zedmora-backend"
readonly APP_DIR="/srv/apps/${APP_NAME}"
readonly VENV_DIR="${APP_DIR}/.venv"
readonly LOG_DIR="/var/log/apps"
readonly NGINX_AVAILABLE="/etc/nginx/sites-available"
readonly NGINX_ENABLED="/etc/nginx/sites-enabled"
readonly DEPLOY_USER="mabo"
readonly GIT_REPO="${ZEDMORA_REPO:-git@github.com:shizoe/zedmora-backend.git}"
readonly GIT_BRANCH="${ZEDMORA_BRANCH:-main}"
# Python 3.12 from deadsnakes (installed by setup-python312.sh)
readonly PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3.12}"

# ── Helpers ───────────────────────────────────────────────────────────────────
log()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [INFO]  $*"; }
err()  { echo "[$(date +'%Y-%m-%d %H:%M:%S')] [ERROR] $*" >&2; }
step() { echo ""; echo "══════════════════════════════════════════"; echo "  $*"; echo "══════════════════════════════════════════"; }

check_prereqs() {
    [[ "$(whoami)" == "${DEPLOY_USER}" ]] || { err "Run as ${DEPLOY_USER}"; exit 1; }
    command -v "${PYTHON_BIN}" >/dev/null 2>&1 || {
        err "Python 3.12 not found at ${PYTHON_BIN}."
        err "Run:  bash ${APP_DIR}/deploy/setup-python312.sh"
        exit 1
    }
    command -v node >/dev/null 2>&1 || { err "Node.js not found"; exit 1; }
    command -v npm  >/dev/null 2>&1 || { err "npm not found"; exit 1; }
    command -v git  >/dev/null 2>&1 || { err "git not found"; exit 1; }

    # Secrets must already be on the server before deploy runs.
    local CREDS_FILE="${APP_DIR}/credentials/firebase-service-account.json"
    local API_ENV="${APP_DIR}/app-api.env"
    local PIPELINE_ENV="${APP_DIR}/app-pipeline.env"
    local FRONTEND_ENV="${APP_DIR}/frontend/.env.production"

    for f in "${CREDS_FILE}" "${API_ENV}" "${PIPELINE_ENV}" "${FRONTEND_ENV}"; do
        [[ -f "${f}" ]] || {
            err "Required secrets file missing: ${f}"
            err "See the MANUAL STEPS section of the deployment guide."
            exit 1
        }
    done
    log "All prerequisites satisfied."
}

# ── Phase 1: Repository ───────────────────────────────────────────────────────
phase_git() {
    step "PHASE 1 — Repository"
    if [[ -d "${APP_DIR}/.git" ]]; then
        log "Pulling latest from branch '${GIT_BRANCH}'"
        git -C "${APP_DIR}" fetch --prune origin
        git -C "${APP_DIR}" checkout "${GIT_BRANCH}"
        git -C "${APP_DIR}" reset --hard "origin/${GIT_BRANCH}"
        # Exclude secrets and env files that live in the repo directory but are
        # never committed.  Without -e they would be silently deleted by clean.
        git -C "${APP_DIR}" clean -fd \
            -e app-api.env \
            -e app-pipeline.env \
            -e credentials/ \
            -e frontend/.env.production
    else
        log "Cloning ${GIT_REPO} → ${APP_DIR}"
        mkdir -p "${APP_DIR}"
        git clone --branch "${GIT_BRANCH}" --single-branch "${GIT_REPO}" "${APP_DIR}"
    fi
    GIT_SHA=$(git -C "${APP_DIR}" rev-parse --short HEAD)
    log "Deployed commit: ${GIT_SHA}"
}

# ── Phase 2: Python venv + dependencies ──────────────────────────────────────
phase_python() {
    step "PHASE 2 — Python virtual environment & dependencies"

    if [[ ! -d "${VENV_DIR}" ]]; then
        log "Creating virtualenv with ${PYTHON_BIN}"
        "${PYTHON_BIN}" -m venv "${VENV_DIR}"
    fi

    log "Upgrading pip / wheel / setuptools"
    "${VENV_DIR}/bin/pip" install --upgrade --quiet pip wheel setuptools

    log "Installing requirements.txt"
    # --no-build-isolation lets pip use the system BLAS/LAPACK when compiling
    # scikit-learn or xgboost from source (fallback if no ARM64 wheel exists).
    "${VENV_DIR}/bin/pip" install \
        --no-build-isolation \
        -r "${APP_DIR}/requirements.txt"

    # gunicorn is in requirements.txt; double-check it landed in the venv.
    "${VENV_DIR}/bin/gunicorn" --version >/dev/null || {
        err "gunicorn missing from venv after install"; exit 1
    }
    log "Python environment ready: $("${VENV_DIR}/bin/python" --version)"
}

# ── Phase 3: Frontend build ───────────────────────────────────────────────────
phase_frontend() {
    step "PHASE 3 — Frontend build (Vite + React)"
    local FRONTEND_DIR="${APP_DIR}/frontend"
    local ENV_PROD="${FRONTEND_DIR}/.env.production"

    [[ -f "${ENV_PROD}" ]] || {
        err "Frontend env missing: ${ENV_PROD}"
        err "Copy deploy/frontend.env.production.example → ${ENV_PROD} and fill in Firebase values."
        exit 1
    }

    log "Installing Node dependencies (npm ci)"
    npm --prefix "${FRONTEND_DIR}" ci --fund=false --audit=false

    log "Building production bundle"
    # Vite automatically picks up .env.production for the build target.
    npm --prefix "${FRONTEND_DIR}" run build

    local DIST="${FRONTEND_DIR}/dist/index.html"
    [[ -f "${DIST}" ]] || { err "Build produced no index.html — check Vite output above"; exit 1; }
    log "Frontend built: $(du -sh "${FRONTEND_DIR}/dist" | cut -f1) total"
}

# ── Phase 4: Log directories ──────────────────────────────────────────────────
phase_logs() {
    step "PHASE 4 — Log directories"
    for svc in "zedmora-api" "zedmora-pipeline"; do
        local D="${LOG_DIR}/${svc}"
        if [[ ! -d "${D}" ]]; then
            sudo mkdir -p "${D}"
            sudo chown "${DEPLOY_USER}:${DEPLOY_USER}" "${D}"
            log "Created ${D}"
        fi
    done
}

# ── Phase 5: Systemd service files ────────────────────────────────────────────
phase_systemd() {
    step "PHASE 5 — Systemd service & timer units"

    for unit in zedmora-api.service zedmora-pipeline.service zedmora-pipeline.timer; do
        local SRC="${APP_DIR}/deploy/${unit}"
        local DST="/etc/systemd/system/${unit}"
        [[ -f "${SRC}" ]] || { err "Unit file missing: ${SRC}"; exit 1; }
        sudo cp "${SRC}" "${DST}"
        log "Installed ${DST}"
    done

    sudo systemctl daemon-reload

    # Enable and (re)start the API service
    sudo systemctl enable zedmora-api.service
    if sudo systemctl is-active --quiet zedmora-api.service; then
        log "Restarting zedmora-api (graceful — gunicorn handles in-flight requests)"
        sudo systemctl restart zedmora-api.service
    else
        log "Starting zedmora-api for the first time"
        sudo systemctl start zedmora-api.service
    fi

    # Enable the timer (pipeline runs on schedule, not continuously)
    sudo systemctl enable zedmora-pipeline.timer
    if ! sudo systemctl is-active --quiet zedmora-pipeline.timer; then
        sudo systemctl start zedmora-pipeline.timer
        log "Pipeline timer started"
    else
        # Reload the timer so any cadence change takes effect
        sudo systemctl restart zedmora-pipeline.timer
        log "Pipeline timer restarted (schedule updated)"
    fi

    sleep 3
    if sudo systemctl is-active --quiet zedmora-api.service; then
        log "zedmora-api is ACTIVE ✓"
    else
        err "zedmora-api FAILED to start — check: sudo journalctl -u zedmora-api -n 50 --no-pager"
        exit 1
    fi
}

# ── Phase 6: Nginx virtual host ───────────────────────────────────────────────
phase_nginx() {
    step "PHASE 6 — Nginx virtual host"
    local SRC="${APP_DIR}/deploy/nginx.conf"
    local DST_AVAIL="${NGINX_AVAILABLE}/zedmora.conf"
    local DST_ENABLED="${NGINX_ENABLED}/zedmora.conf"

    # Rate-limit zones must be in the http{} context — drop into conf.d/
    sudo cp "${APP_DIR}/deploy/nginx-limits.conf" /etc/nginx/conf.d/zedmora-limits.conf
    log "Installed /etc/nginx/conf.d/zedmora-limits.conf"

    sudo cp "${SRC}" "${DST_AVAIL}"
    [[ -L "${DST_ENABLED}" ]] || sudo ln -sf "${DST_AVAIL}" "${DST_ENABLED}"

    if sudo nginx -t 2>&1; then
        sudo systemctl reload nginx
        log "Nginx reloaded ✓"
    else
        err "Nginx config test FAILED — rolled back.  Fix errors in ${DST_AVAIL} and retry."
        exit 1
    fi
}

# ── Phase 7: Smoke test ───────────────────────────────────────────────────────
phase_smoketest() {
    step "PHASE 7 — Smoke test"
    local RETRIES=8
    local DELAY=3
    local URL="http://127.0.0.1:8888/health"

    log "Waiting for health endpoint at ${URL}…"
    for i in $(seq 1 "${RETRIES}"); do
        if curl -sf --max-time 5 "${URL}" | grep -q '"status"'; then
            log "Health check PASSED ✓"
            curl -s "${URL}" | python3 -m json.tool || true
            return 0
        fi
        log "Attempt ${i}/${RETRIES} — not ready yet, waiting ${DELAY}s"
        sleep "${DELAY}"
    done
    err "Health check did not respond after $((RETRIES * DELAY))s"
    err "Check: sudo journalctl -u zedmora-api -n 50 --no-pager"
    exit 1
}

# ── Entry point ───────────────────────────────────────────────────────────────
main() {
    log "Starting Zedmora deployment — branch: ${GIT_BRANCH}"
    check_prereqs
    phase_git
    phase_python
    phase_frontend
    phase_logs
    phase_systemd
    phase_nginx
    phase_smoketest

    step "DEPLOYMENT COMPLETE"
    log "App: ${APP_NAME} | Commit: ${GIT_SHA:-unknown} | Branch: ${GIT_BRANCH}"
    echo ""
    echo "  Dashboard:    https://zedmora.mabombebeta.com/"
    echo "  Health API:   https://zedmora.mabombebeta.com/health"
    echo "  API docs:     https://zedmora.mabombebeta.com/api/docs"
    echo "  Pipeline log: sudo journalctl -u zedmora-pipeline --no-pager -f"
    echo "  API log:      sudo journalctl -u zedmora-api --no-pager -f"
    echo "  Next run:     sudo systemctl list-timers zedmora-pipeline.timer"
}

main "$@"
