#!/bin/bash
# backup_configs.sh (v1.5) - Automated, private (0600) config backup with 7-archive retention

set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Please run as root: sudo bash scripts/backup_configs.sh [desktop-user]"
    exit 1
fi

TARGET_USER="${1:-${SUDO_USER:-vicky}}"
TARGET_HOME="$(eval echo "~${TARGET_USER}")"
BACKUP_DIR="/var/backups/homeserver_2026"
KEEP_COUNT=7
STAMP="$(date '+%Y%m%d-%H%M%S')"
ARCHIVE="${BACKUP_DIR}/homeserver-configs-${STAMP}.tar.gz"

mkdir -p "$BACKUP_DIR"
chmod 0700 "$BACKUP_DIR"

CANDIDATES=(
    "${TARGET_HOME}/dashboard_config.json"
    "${TARGET_HOME}/dashboard_events.json"
    "${TARGET_HOME}/.config/autostart/dashboard.desktop"
    "/etc/vickyhome-tgbot.conf"
    "/etc/vickyhome-alerts.conf"
    "/etc/vickyhome-cinema.conf"
    "/var/lib/vickyhome-cinema/progress.json"
    "/etc/default/copyparty"
    "/etc/samba/smb.conf"
    "/etc/udev/rules.d/99-auto-usb-mount.rules"
    "/etc/udev/rules.d/99-usb-webcam-power.rules"
)

EXISTING=()
for p in "${CANDIDATES[@]}"; do
    if [ -e "$p" ]; then
        EXISTING+=("$p")
    fi
done

if [ "${#EXISTING[@]}" -eq 0 ]; then
    echo "No homeserver config files found to back up."
    exit 0
fi

umask 0077
tar -czf "$ARCHIVE" "${EXISTING[@]}" 2>/dev/null
chmod 0600 "$ARCHIVE"
echo "Created config backup: ${ARCHIVE} (${#EXISTING[@]} files)"

# Retain only the newest KEEP_COUNT archives
mapfile -t OLD_ARCHIVES < <(ls -1t "${BACKUP_DIR}"/homeserver-configs-*.tar.gz 2>/dev/null | tail -n +"$((KEEP_COUNT + 1))")
for old in "${OLD_ARCHIVES[@]}"; do
    rm -f "$old"
done
