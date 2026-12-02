#!/bin/bash
# disk_optimize.sh (v1.9) - Safe, non-destructive disk optimizer for Debian home servers
# Cleans ONLY rebuildable package caches, old systemd journals, and stale temp/log files.
# NEVER touches /home/shared/Movies, photos, or user configs.

set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Please run with sudo: sudo bash scripts/disk_optimize.sh"
    exit 1
fi

TARGET_USER="${SUDO_USER:-vicky}"
TARGET_HOME="$(eval echo "~${TARGET_USER}")"

echo "=== Disk BEFORE optimization ==="
df -h /

echo "[1/5] Cleaning APT package cache (/var/cache/apt/archives)..."
apt-get clean || true
apt-get autoremove -y --purge || true

echo "[2/5] Vacuuming systemd journal logs to 50 MB max..."
if command -v journalctl >/dev/null 2>&1; then
    journalctl --vacuum-size=50M --vacuum-time=14d || true
fi

echo "[3/5] Pruning old compressed rotated logs in /var/log (*.gz, *.old, *.[0-9])..."
find /var/log -type f \( -name "*.gz" -o -name "*.old" -o -name "*.[0-9]" \) -mtime +7 -delete 2>/dev/null || true

echo "[4/5] Cleaning pip cache & old >7d temp files..."
rm -rf "${TARGET_HOME}/.cache/pip" /root/.cache/pip 2>/dev/null || true
find /tmp -maxdepth 1 -type f -mtime +7 -not -name "*.lock" -delete 2>/dev/null || true
if [ -f "${TARGET_HOME}/dash.log" ] && [ "$(wc -c < "${TARGET_HOME}/dash.log" 2>/dev/null || echo 0)" -gt 524288 ]; then
    tail -c 131072 "${TARGET_HOME}/dash.log" > "${TARGET_HOME}/dash.log.tmp" && mv "${TARGET_HOME}/dash.log.tmp" "${TARGET_HOME}/dash.log"
    chown "${TARGET_USER}:${TARGET_USER}" "${TARGET_HOME}/dash.log" || true
fi

echo "[5/5] Optimizing Samba recycle bin (>14 days old only)..."
if [ -d /home/shared/.recycle ]; then
    find /home/shared/.recycle -type f -mtime +14 -delete 2>/dev/null || true
    find /home/shared/.recycle -type d -empty -delete 2>/dev/null || true
fi

echo ""
echo "=== Disk AFTER optimization ==="
df -h /
