#!/bin/bash
# start_dashboard.sh (v1.5) - Single-instance dashboard launcher with auto-restart and safe mode fallback

export DISPLAY=:0
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"

# Single instance lock using flock
exec 200>/tmp/start_dashboard.lock
flock -n 200 || exit 0

# Wait ~15s for desktop, X11, and network (skip when restarted live by update.sh)
if [ "${DASH_FAST_START:-0}" != "1" ]; then
    sleep 15
fi

# Disable screen blanking & DPMS
xset s off 2>/dev/null || true
xset s noblank 2>/dev/null || true
xset -dpms 2>/dev/null || true

CRASH_FILE="$HOME/.cache/dashboard/crash_count"
LOG_FILE="$HOME/dash.log"
mkdir -p "$HOME/.cache/dashboard"

# Truncate dash.log if it exceeds 1 MB before starting
if [ -f "$LOG_FILE" ] && [ "$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    tail -c 204800 "$LOG_FILE" > "${LOG_FILE}.tmp" 2>/dev/null && mv "${LOG_FILE}.tmp" "$LOG_FILE" || true
fi

SCRIPT_TO_RUN="$HOME/newdash25.py"

while true; do
    CRASHES=0
    if [ -f "$CRASH_FILE" ]; then
        CRASHES=$(cat "$CRASH_FILE" 2>/dev/null || echo 0)
    fi

    # Safe mode check: if 3 consecutive crashes, fallback to .bak if present
    if [ "$CRASHES" -ge 3 ] && [ -f "$HOME/newdash25.py.bak" ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] SAFE MODE ACTIVATED: 3 startup crashes. Falling back to $HOME/newdash25.py.bak" >> "$LOG_FILE"
        SCRIPT_TO_RUN="$HOME/newdash25.py.bak"
    fi

    START_TIME=$(date +%s)

    python3 "$SCRIPT_TO_RUN"
    EXIT_CODE=$?

    END_TIME=$(date +%s)
    RUNTIME=$((END_TIME - START_TIME))

    # Clean exit (Esc key or SIGTERM exits with code 0) -> Stay closed as requested
    if [ "$EXIT_CODE" -eq 0 ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Dashboard closed cleanly (exit code 0). Staying closed." >> "$LOG_FILE"
        echo 0 > "$CRASH_FILE"
        break
    fi

    # Non-zero exit: App crashed!
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Dashboard crashed (exit code $EXIT_CODE) after ${RUNTIME}s" >> "$LOG_FILE"

    # If crashed quickly at startup (<60s), increment counter
    if [ "$RUNTIME" -lt 60 ]; then
        CRASHES=$((CRASHES + 1))
        echo "$CRASHES" > "$CRASH_FILE"
    else
        echo 0 > "$CRASH_FILE"
    fi

    sleep 5
done
