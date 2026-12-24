#!/usr/bin/env bash
set -euo pipefail

# subs-bot one-command deploy
# Usage:  ./deploy.sh
# Prereq: Python 3.11+, systemd, git

INSTALL_DIR="${INSTALL_DIR:-/opt/subs-bot}"
VENV_DIR="${INSTALL_DIR}/.venv"

echo "=== subs-bot deploy ==="
echo "  install dir: ${INSTALL_DIR}"

if [ -d "${INSTALL_DIR}/.git" ]; then
    echo ">>> git pull..."
    cd "${INSTALL_DIR}" && git pull --ff-only
else
    REPO_URL="${REPO_URL:-$(git config --get remote.origin.url || echo '')}"
    if [ -z "${REPO_URL}" ]; then
        echo "ERROR: clone this repo first or set REPO_URL env var"
        exit 1
    fi
    echo ">>> git clone ${REPO_URL} -> ${INSTALL_DIR}"
    git clone "${REPO_URL}" "${INSTALL_DIR}"
fi

cd "${INSTALL_DIR}"
INSTALL_DIR="$(pwd -P)"
VENV_DIR="${INSTALL_DIR}/.venv"

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "ERROR: Python 3.11+ is required (found $(python3 --version 2>&1))"
    exit 1
fi

echo ">>> creating venv..."
python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/pip" install --upgrade pip -q
"${VENV_DIR}/bin/pip" install -r requirements.txt -q

if [ ! -f "${INSTALL_DIR}/.env" ]; then
    echo ">>> copying .env.example -> .env"
    cp .env.example .env
    chmod 600 .env
    echo "  !! Edit .env: set BOT_TOKEN and check PUBLIC_BASE_URL"
    echo "  !! Optional: empty ALLOWED_USER_IDS allows public use; empty ADMIN_USER_IDS disables /auth"
    echo "  !! Then re-run: ./deploy.sh"
    exit 0
fi

chmod 640 "${INSTALL_DIR}/.env" || true


_env_get() {
    # shellcheck disable=SC1091
    (
        set -a
        # shellcheck disable=SC1090
        . "${INSTALL_DIR}/.env"
        set +a
        eval "printf '%s' \"\${$1-}\""
    )
}
if ! id -u subs-bot >/dev/null 2>&1; then
    useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin subs-bot
fi
DATA_DIR_VALUE="$(_env_get DATA_DIR 2>/dev/null || true)"
DATA_DIR_VALUE="${DATA_DIR_VALUE:-${INSTALL_DIR}/data}"
DB_PATH_VALUE="$(_env_get DB_PATH 2>/dev/null || true)"
DB_PATH_VALUE="${DB_PATH_VALUE:-${DATA_DIR_VALUE}/subs.db}"
DATA_DIR_VALUE="$(realpath -m -- "${DATA_DIR_VALUE}")"
DB_PATH_VALUE="$(realpath -m -- "${DB_PATH_VALUE}")"
DB_PARENT_VALUE="$(dirname -- "${DB_PATH_VALUE}")"
case "${DATA_DIR_VALUE}" in
    "${INSTALL_DIR}/data"|"${INSTALL_DIR}/data/"*) ;;
    *)
        echo "ERROR: DATA_DIR must be the dedicated ${INSTALL_DIR}/data directory or a child"
        exit 1
        ;;
esac
if [ "${DB_PATH_VALUE}" = / ] || [ "${DB_PARENT_VALUE}" = / ] || [ -d "${DB_PATH_VALUE}" ]; then
    echo "ERROR: DB_PATH must name a database file below the filesystem root"
    exit 1
fi
case "${DB_PATH_VALUE}" in
    /home/*|/root/*|/tmp/*|/var/tmp/*|/run/*)
        echo "ERROR: DB_PATH must be persistent and visible to the systemd service"
        exit 1
        ;;
esac
install -d -m 700 -o subs-bot -g subs-bot "${DATA_DIR_VALUE}"
# Never recursively chown configurable paths. Only take ownership of the configured DB file
# when it is inside the dedicated service data directory.
chown root:subs-bot "${INSTALL_DIR}/.env"
case "${DB_PATH_VALUE}" in
    "${DATA_DIR_VALUE}/"*)
        if [ -e "${DB_PATH_VALUE}" ]; then
            chown subs-bot:subs-bot "${DB_PATH_VALUE}"
            chmod 600 "${DB_PATH_VALUE}"
        fi
        install -d -m 700 -o subs-bot -g subs-bot "${DB_PARENT_VALUE}"
        ;;
    *)
        # An external DB directory must already be provisioned for this account;
        # never chown or chmod a path supplied through .env.
        if [ ! -d "${DB_PARENT_VALUE}" ] || ! runuser -u subs-bot -- test -w "${DB_PARENT_VALUE}"; then
            echo "ERROR: external DB_PATH parent must exist and be writable by subs-bot: ${DB_PARENT_VALUE}"
            exit 1
        fi
        if [ -e "${DB_PATH_VALUE}" ] && ! runuser -u subs-bot -- test -w "${DB_PATH_VALUE}"; then
            echo "ERROR: existing external DB_PATH must be writable by subs-bot: ${DB_PATH_VALUE}"
            exit 1
        fi
        ;;
esac

BOT_TOKEN_VALUE="$(_env_get BOT_TOKEN)"
if [ -z "${BOT_TOKEN_VALUE}" ]; then
    echo "ERROR: BOT_TOKEN is empty in ${INSTALL_DIR}/.env"
    exit 1
fi

echo ">>> installing systemd service..."
install -m 644 "${INSTALL_DIR}/subs-bot.service" /etc/systemd/system/subs-bot.service
sed -i \
    -e "s#WorkingDirectory=.*#WorkingDirectory=${INSTALL_DIR}#" \
    -e "s#EnvironmentFile=.*#EnvironmentFile=${INSTALL_DIR}/.env#" \
    -e "s#ExecStart=.*#ExecStart=${VENV_DIR}/bin/python ${INSTALL_DIR}/bot.py#" \
    -e "s#ReadWritePaths=.*#ReadWritePaths=${DATA_DIR_VALUE} ${DB_PARENT_VALUE}#" \
    /etc/systemd/system/subs-bot.service

systemctl daemon-reload
systemctl enable subs-bot
systemctl restart subs-bot

echo ">>> waiting for health..."
# 健康检查端口跟随 .env 的 HTTP_PORT，避免改了端口后部署脚本误判失败
HTTP_PORT_VALUE="$(_env_get HTTP_PORT 2>/dev/null || true)"
HTTP_PORT_VALUE="${HTTP_PORT_VALUE:-8787}"
ok=0
for _ in $(seq 1 15); do
    if curl -sf -m 3 "http://127.0.0.1:${HTTP_PORT_VALUE}/health" >/dev/null; then
        ok=1
        break
    fi
    sleep 1
done
if [ "$ok" -ne 1 ]; then
    echo "ERROR: health check failed"
    systemctl --no-pager --full status subs-bot || true
    journalctl -u subs-bot -n 40 --no-pager || true
    exit 1
fi

echo ">>> status:"
systemctl is-active subs-bot
echo "=== done ==="
echo "  service:  systemctl status subs-bot"
echo "  logs:     journalctl -u subs-bot -f"
echo "  health:   curl http://localhost:${HTTP_PORT_VALUE}/health"
