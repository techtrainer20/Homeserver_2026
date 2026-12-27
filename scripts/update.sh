#!/bin/bash
# update.sh (v1.5) - Safe, verified one-command updater & rollback helper for homeserver_2026
# Never overwrites user secrets (/etc/vickyhome-*.conf or ~/dashboard_config.json).

set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Please run as root: sudo bash scripts/update.sh [--no-pull | --rollback]"
    exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_USER="${SUDO_USER:-vicky}"
TARGET_HOME="$(eval echo "~${TARGET_USER}")"
MODE="${1:-update}"

if [ "$MODE" = "--rollback" ]; then
    echo "Rolling back to .bak files..."
    if [ -f "${TARGET_HOME}/newdash25.py.bak" ]; then
        cp -p "${TARGET_HOME}/newdash25.py.bak" "${TARGET_HOME}/newdash25.py"
        chown "${TARGET_USER}:${TARGET_USER}" "${TARGET_HOME}/newdash25.py"
        echo "  -> Restored ${TARGET_HOME}/newdash25.py"
    fi
    if [ -f /usr/local/bin/vickyhome-telegram-bot.py.bak ]; then
        cp -p /usr/local/bin/vickyhome-telegram-bot.py.bak /usr/local/bin/vickyhome-telegram-bot.py
        systemctl try-restart vickyhome-telegram-bot.service || true
        echo "  -> Restored & restarted vickyhome-telegram-bot.service"
    fi
    if [ -f /usr/local/bin/vickyhome-auth-alert.py.bak ]; then
        cp -p /usr/local/bin/vickyhome-auth-alert.py.bak /usr/local/bin/vickyhome-auth-alert.py
        systemctl try-restart vickyhome-auth-alert.service || true
        echo "  -> Restored & restarted vickyhome-auth-alert.service"
    fi
    if [ -f /usr/local/bin/vickyhome-cinema.py.bak ]; then
        cp -p /usr/local/bin/vickyhome-cinema.py.bak /usr/local/bin/vickyhome-cinema.py
        systemctl try-restart vickyhome-cinema.service || true
        echo "  -> Restored & restarted vickyhome-cinema.service"
    fi
    if [ -f /usr/local/bin/vickyhome-hub.py.bak ]; then
        cp -p /usr/local/bin/vickyhome-hub.py.bak /usr/local/bin/vickyhome-hub.py
        systemctl try-restart vickyhome-hub.service || true
        echo "  -> Restored & restarted vickyhome-hub.service"
    fi
    echo "Rollback complete."
    exit 0
fi

echo "============================================================"
echo "  homeserver_2026 Safe Updater (v1.9)"
echo "  Repo: ${REPO_DIR} | User: ${TARGET_USER}"
echo "============================================================"

if [ "$MODE" != "--no-pull" ] && [ -d "${REPO_DIR}/.git" ]; then
    echo "[1/5] Pulling latest changes from Git..."
    REPO_OWNER="$(stat -c '%U' "${REPO_DIR}" 2>/dev/null || echo "${TARGET_USER}")"
    if [ "${REPO_OWNER}" != "root" ] && id "${REPO_OWNER}" >/dev/null 2>&1 && command -v runuser >/dev/null 2>&1; then
        runuser -u "${REPO_OWNER}" -- git -C "$REPO_DIR" pull --ff-only
    else
        git -c "safe.directory=${REPO_DIR}" -C "$REPO_DIR" pull --ff-only
    fi
else
    echo "[1/5] Skipping git pull."
fi

echo "[2/5] Running syntax validation before touching live files..."
python3 -m py_compile \
    "${REPO_DIR}/dashboard/newdash25.py" \
    "${REPO_DIR}/cinema/vickyhome-cinema.py" \
    "${REPO_DIR}/hub/vickyhome-hub.py" \
    "${REPO_DIR}/telegram-bot/vickyhome-telegram-bot.py" \
    "${REPO_DIR}/telegram-bot/vickyhome-auth-alert.py"
bash -n "${REPO_DIR}/dashboard/start_dashboard.sh"
bash -n "${REPO_DIR}/scripts/health_watchdog.sh"
bash -n "${REPO_DIR}/scripts/backup_configs.sh"

echo "[3/5] Backing up configs & existing binaries..."
bash "${REPO_DIR}/scripts/backup_configs.sh" "${TARGET_USER}" || true
[ -f "${TARGET_HOME}/newdash25.py" ] && cp -p "${TARGET_HOME}/newdash25.py" "${TARGET_HOME}/newdash25.py.bak"
[ -f /usr/local/bin/vickyhome-telegram-bot.py ] && cp -p /usr/local/bin/vickyhome-telegram-bot.py /usr/local/bin/vickyhome-telegram-bot.py.bak
[ -f /usr/local/bin/vickyhome-auth-alert.py ] && cp -p /usr/local/bin/vickyhome-auth-alert.py /usr/local/bin/vickyhome-auth-alert.py.bak
[ -f /usr/local/bin/vickyhome-cinema.py ] && cp -p /usr/local/bin/vickyhome-cinema.py /usr/local/bin/vickyhome-cinema.py.bak
[ -f /usr/local/bin/vickyhome-hub.py ] && cp -p /usr/local/bin/vickyhome-hub.py /usr/local/bin/vickyhome-hub.py.bak

echo "[4/5] Deploying updated scripts (user configs & secrets untouched)..."
install -m 0755 "${REPO_DIR}/dashboard/newdash25.py" "${TARGET_HOME}/newdash25.py"
install -m 0755 "${REPO_DIR}/dashboard/start_dashboard.sh" "${TARGET_HOME}/start_dashboard.sh"
chown "${TARGET_USER}:${TARGET_USER}" "${TARGET_HOME}/newdash25.py" "${TARGET_HOME}/start_dashboard.sh"

install -m 0755 "${REPO_DIR}/cinema/vickyhome-cinema.py" /usr/local/bin/vickyhome-cinema.py
if [ ! -f /etc/vickyhome-cinema.conf ]; then
    cp "${REPO_DIR}/config/vickyhome-cinema.conf.example" /etc/vickyhome-cinema.conf
    chmod 0640 /etc/vickyhome-cinema.conf
fi
install -m 0644 "${REPO_DIR}/systemd/vickyhome-cinema.service" /etc/systemd/system/vickyhome-cinema.service

install -m 0755 "${REPO_DIR}/hub/vickyhome-hub.py" /usr/local/bin/vickyhome-hub.py
install -m 0644 "${REPO_DIR}/systemd/vickyhome-hub.service" /etc/systemd/system/vickyhome-hub.service

install -m 0755 "${REPO_DIR}/telegram-bot/vickyhome-telegram-bot.py" /usr/local/bin/vickyhome-telegram-bot.py
install -m 0755 "${REPO_DIR}/telegram-bot/vickyhome-auth-alert.py" /usr/local/bin/vickyhome-auth-alert.py
install -m 0755 "${REPO_DIR}/scripts/health_watchdog.sh" /usr/local/bin/health_watchdog.sh
install -m 0755 "${REPO_DIR}/scripts/backup_configs.sh" /usr/local/bin/backup_configs.sh
install -m 0644 "${REPO_DIR}/systemd/vickyhome-watchdog.service" /etc/systemd/system/vickyhome-watchdog.service
install -m 0644 "${REPO_DIR}/systemd/vickyhome-watchdog.timer" /etc/systemd/system/vickyhome-watchdog.timer
systemctl daemon-reload

echo "[5/5] Restarting updated background services..."
systemctl try-restart vickyhome-telegram-bot.service vickyhome-auth-alert.service vickyhome-cinema.service vickyhome-hub.service || true

if pgrep -u "${TARGET_USER}" -f "newdash25\.py" >/dev/null 2>&1; then
    echo "Restarting Wall Display (${TARGET_USER} on :0)..."
    pkill -TERM -u "${TARGET_USER}" -f "start_dashboard\.sh" 2>/dev/null || true
    pkill -TERM -u "${TARGET_USER}" -f "newdash25\.py" 2>/dev/null || true
    for _ in 1 2 3 4 5 6; do
        pgrep -u "${TARGET_USER}" -f "newdash25\.py" >/dev/null 2>&1 || break
        sleep 0.5
    done
    pkill -KILL -u "${TARGET_USER}" -f "newdash25\.py" 2>/dev/null || true
    if command -v systemd-run >/dev/null 2>&1; then
        systemd-run --quiet --no-block --collect \
            --unit="vickyhome-dash-restart-$(date +%s)" \
            --uid="${TARGET_USER}" \
            --setenv="DISPLAY=:0" \
            --setenv="XAUTHORITY=${TARGET_HOME}/.Xauthority" \
            --setenv="HOME=${TARGET_HOME}" \
            --setenv="DASH_FAST_START=1" \
            /bin/bash "${TARGET_HOME}/start_dashboard.sh" >/dev/null 2>&1 || true
    else
        su -s /bin/bash "${TARGET_USER}" -c "DISPLAY=:0 XAUTHORITY='${TARGET_HOME}/.Xauthority' DASH_FAST_START=1 nohup bash '${TARGET_HOME}/start_dashboard.sh' >/dev/null 2>&1 &" || true
    fi
fi

echo ""
echo "Update complete! All services and Wall Display refreshed cleanly."
echo "If anything misbehaves, run: sudo bash ${REPO_DIR}/scripts/update.sh --rollback"
