#!/bin/bash
# health_watchdog.sh (v1.5) - Lightweight self-healing watchdog & thermal/disk monitor
# Runs periodically via systemd timer (0% idle RAM between runs).

set -u

ALERTS_CONF="/etc/vickyhome-alerts.conf"
STATE_DIR="/var/lib/vickyhome-watchdog"
LOG_FILE="/var/log/vickyhome-watchdog.log"
mkdir -p "$STATE_DIR"

# Thresholds (overridable via environment)
TEMP_WARN_C="${TEMP_WARN_C:-78}"
DISK_WARN_PCT="${DISK_WARN_PCT:-90}"
COOLDOWN_SEC="${COOLDOWN_SEC:-1800}"

NTFY_SERVER="https://ntfy.sh"
NTFY_TOPIC=""
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""

if [ -r "$ALERTS_CONF" ]; then
    while IFS='=' read -r k v; do
        k="$(echo "$k" | tr -d '[:space:]')"
        case "$k" in
            ""|\#*) continue ;;
            NTFY_SERVER) NTFY_SERVER="$v" ;;
            NTFY_TOPIC) NTFY_TOPIC="$v" ;;
            TELEGRAM_BOT_TOKEN) TELEGRAM_BOT_TOKEN="$v" ;;
            TELEGRAM_CHAT_ID) TELEGRAM_CHAT_ID="$v" ;;
        esac
    done < "$ALERTS_CONF"
fi

log_line() {
    local ts
    ts="$(date '+%Y-%m-%d %H:%M:%S')"
    echo "[$ts] $1" >> "$LOG_FILE" 2>/dev/null || true
    # Cap log at 512 KB
    if [ -f "$LOG_FILE" ] && [ "$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)" -gt 524288 ]; then
        tail -c 131072 "$LOG_FILE" > "${LOG_FILE}.tmp" 2>/dev/null && mv "${LOG_FILE}.tmp" "$LOG_FILE" || true
    fi
}

can_notify() {
    local key="$1"
    local f="${STATE_DIR}/${key}.ts"
    local now
    now="$(date +%s)"
    if [ -f "$f" ]; then
        local prev
        prev="$(cat "$f" 2>/dev/null || echo 0)"
        if [ $((now - prev)) -lt "$COOLDOWN_SEC" ]; then
            return 1
        fi
    fi
    echo "$now" > "$f"
    return 0
}

send_notice() {
    local title="$1"
    local body="$2"
    log_line "${title}: ${body}"

    if [ -n "$NTFY_TOPIC" ]; then
        curl -4 -fsS --max-time 8 \
            -H "Title: ${title}" \
            -H "Priority: high" \
            -H "Tags: warning,wrench" \
            -d "$body" \
            "${NTFY_SERVER%/}/${NTFY_TOPIC}" >/dev/null 2>&1 || true
    fi

    if [ -n "$TELEGRAM_BOT_TOKEN" ] && [ -n "$TELEGRAM_CHAT_ID" ]; then
        curl -4 -fsS --max-time 10 \
            -d "chat_id=${TELEGRAM_CHAT_ID}" \
            --data-urlencode "text=${title}
${body}" \
            "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" >/dev/null 2>&1 || true
    fi
}

# 1. Self-heal enabled core services ONLY if they entered a failed state (rate-limited)
CORE_UNITS=(
    "AdGuardHome.service"
    "filebrowser.service"
    "copyparty.service"
    "vickyhome-cinema.service"
    "smbd.service"
    "tailscaled.service"
    "vickyhome-telegram-bot.service"
    "vickyhome-auth-alert.service"
)

for unit in "${CORE_UNITS[@]}"; do
    if systemctl is-enabled --quiet "$unit" 2>/dev/null; then
        state="$(systemctl is-active "$unit" 2>/dev/null || true)"
        if [ "$state" = "failed" ]; then
            key="svc_${unit//[^a-zA-Z0-9]/_}"
            if can_notify "$key"; then
                log_line "Attempting safe recovery restart for failed unit: $unit"
                if systemctl restart "$unit" 2>/dev/null; then
                    send_notice "Watchdog Recovered Service" "Service ${unit} was in 'failed' state and has been safely restarted."
                else
                    send_notice "Watchdog Service Failure" "Service ${unit} failed and automatic restart did not succeed."
                fi
            fi
        fi
    fi
done

# 2. CPU thermal check
if [ -r /sys/class/thermal/thermal_zone0/temp ]; then
    raw_t="$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo 0)"
    temp_c=$((raw_t / 1000))
    if [ "$temp_c" -ge "$TEMP_WARN_C" ]; then
        if can_notify "cpu_temp"; then
            send_notice "High CPU Temperature (${temp_c}C)" "vickyhome thermal_zone0 reached ${temp_c}C (threshold: ${TEMP_WARN_C}C)."
        fi
    fi
fi

# 3. Root disk pressure check
disk_pct="$(df -P / 2>/dev/null | awk 'NR==2 {gsub("%","",$5); print $5}')"
if [ -n "${disk_pct:-}" ] && [ "$disk_pct" -ge "$DISK_WARN_PCT" ] 2>/dev/null; then
    if can_notify "disk_root"; then
        disk_free="$(df -h / 2>/dev/null | awk 'NR==2 {print $4}')"
        send_notice "Low Disk Space (${disk_pct}% used)" "Root filesystem / is ${disk_pct}% full (${disk_free} free)."
    fi
fi
