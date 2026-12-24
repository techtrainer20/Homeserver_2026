#!/bin/bash
# disable_copyparty.sh - Safely stops & disables Copyparty (:3923) and updates Hub & Telegram Bot
# Keeps /home/shared, FileBrowser (:8080), Samba, Cinema (:8096), and all other services 100% untouched.
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Run with sudo: sudo bash $0"
    exit 1
fi

SRC="/home/vicky/vickyhome-cinema"

echo "=========================================="
echo "  Disabling Copyparty & Updating UIs"
echo "=========================================="

# 1. Stop & disable Copyparty (keeps all files in /home/shared untouched!)
systemctl disable --now copyparty.service 2>/dev/null || true
systemctl stop copyparty.service 2>/dev/null || true

# Optional: pass --purge to also delete the copyparty binary & cache dir
if [ "${1:-}" = "--purge" ]; then
    rm -f /usr/local/bin/copyparty-sfx.py /etc/systemd/system/copyparty.service /etc/default/copyparty
    rm -rf /etc/systemd/system/copyparty.service.d /var/lib/copyparty
    systemctl daemon-reload
    echo "Purged copyparty binary, unit, and cache."
fi

# 2. Install cleaned VickyHome Hub & Telegram Bot (no Copyparty tile or inactive status)
if [ -f "${SRC}/vickyhome-hub.py" ]; then
    python3 -m py_compile "${SRC}/vickyhome-hub.py"
    install -m 0755 "${SRC}/vickyhome-hub.py" /usr/local/bin/vickyhome-hub.py
    systemctl restart vickyhome-hub.service
fi
if [ -f "${SRC}/vickyhome-telegram-bot.py" ]; then
    python3 -m py_compile "${SRC}/vickyhome-telegram-bot.py"
    install -m 0755 "${SRC}/vickyhome-telegram-bot.py" /usr/local/bin/vickyhome-telegram-bot.py
    systemctl restart vickyhome-telegram-bot.service
fi

sleep 2
echo ""
echo "=== Verification ==="
echo "  copyparty.service         : $(systemctl is-active copyparty.service 2>/dev/null || true)"
echo "  filebrowser.service       : $(systemctl is-active filebrowser.service 2>/dev/null || true)"
echo "  vickyhome-hub.service     : $(systemctl is-active vickyhome-hub.service 2>/dev/null || true)"
echo "  vickyhome-telegram-bot    : $(systemctl is-active vickyhome-telegram-bot.service 2>/dev/null || true)"
free -m | head -n 3
echo "Done! Copyparty is disabled & removed from Hub, Wall Dashboard, and Telegram Bot."
