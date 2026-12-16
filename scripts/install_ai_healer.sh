#!/bin/bash
# install_ai_healer.sh - Installs VickyHome Safe AI Auto-Healer (v3.1) + Telegram /heal
# Preserves all existing secrets & services; runs on a 5-min systemd timer (0 MB idle RAM).
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Run with sudo: sudo bash $0"
    exit 1
fi

SRC="/home/vicky/vickyhome-cinema"

echo "=========================================="
echo "  VickyHome AI Auto-Healer Installer v3.1"
echo "=========================================="

# 1. Compile check & install healer
python3 -m py_compile "${SRC}/vickyhome-ai-healer.py"
install -m 0755 "${SRC}/vickyhome-ai-healer.py" /usr/local/bin/vickyhome-ai-healer.py

# 2. Create config file (only if missing so existing API keys are never overwritten)
if [ ! -f /etc/vickyhome-ai-healer.conf ]; then
    install -m 0600 "${SRC}/vickyhome-ai-healer.conf.example" /etc/vickyhome-ai-healer.conf
    echo "Created /etc/vickyhome-ai-healer.conf (chmod 600)."
else
    echo "Preserved existing /etc/vickyhome-ai-healer.conf."
fi

# 3. Install systemd service & 5-minute timer
install -m 0644 "${SRC}/vickyhome-ai-healer.service" /etc/systemd/system/vickyhome-ai-healer.service
install -m 0644 "${SRC}/vickyhome-ai-healer.timer" /etc/systemd/system/vickyhome-ai-healer.timer

# 4. Logrotate for healer log
cat > /etc/logrotate.d/vickyhome-ai-healer << 'EOF'
/var/log/vickyhome-ai-healer.log {
    weekly
    maxsize 2M
    rotate 2
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF

# 5. Update Telegram Bot to v3.1 (/heal command & AI Health button)
if [ -f "${SRC}/vickyhome-telegram-bot.py" ]; then
    python3 -m py_compile "${SRC}/vickyhome-telegram-bot.py"
    [ -f /usr/local/bin/vickyhome-telegram-bot.py ] && cp -p /usr/local/bin/vickyhome-telegram-bot.py /usr/local/bin/vickyhome-telegram-bot.py.bak_v30
    install -m 0755 "${SRC}/vickyhome-telegram-bot.py" /usr/local/bin/vickyhome-telegram-bot.py
    systemctl restart vickyhome-telegram-bot.service
fi

# 6. Enable & start timer (0 MB idle RAM)
systemctl daemon-reload
systemctl enable --now vickyhome-ai-healer.timer

echo ""
echo "=== Timer Status ==="
systemctl is-active vickyhome-ai-healer.timer
systemctl is-active vickyhome-telegram-bot.service

echo ""
echo "=== Live Health Check ==="
/usr/bin/python3 -B /usr/local/bin/vickyhome-ai-healer.py --check-only || true

echo ""
echo "Done! To enable a Free AI model (optional - local SRE auto-healer works right away):"
echo "  sudo nano /etc/vickyhome-ai-healer.conf"
echo "  (Add a free GEMINI_API_KEY, GROQ_API_KEY, or OPENROUTER_API_KEY)"
