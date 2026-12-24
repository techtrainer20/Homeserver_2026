#!/bin/bash
# optimize_hardware.sh - Safe, persistent hardware tuning for Lenovo IdeaPad S10e (v4.1)
# Optimizes: SATA/USB HDD read-ahead & queue depth, USB webcam/drive power stability,
# CPU schedutil governor, zram0 page-cluster=0, LAN buffers, and Cinema/AdGuard QoS.
# Does NOT touch user data, fstab, or disable any core services.
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Run with sudo: sudo bash $0"
    exit 1
fi

echo "=========================================="
echo "  VickyHome Hardware Optimization (v4.1)"
echo "=========================================="
echo "--- BEFORE ---"
echo "  CPU Gov : $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || echo N/A) | Temp: $(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo N/A) mC"
for d in sda sdb; do
    [ -e "/sys/block/$d" ] && echo "  Disk $d : ra_kb=$(cat /sys/block/$d/queue/read_ahead_kb 2>/dev/null) nr_req=$(cat /sys/block/$d/queue/nr_requests 2>/dev/null)"
done
echo "  zram VM : swappiness=$(cat /proc/sys/vm/swappiness 2>/dev/null) page-cluster=$(cat /proc/sys/vm/page-cluster 2>/dev/null)"

# 1. Persistent udev rules for spinning HDDs + USB storage (1024 KB read-ahead, deeper queue)
echo "[1/5] Tuning SATA HDD & External USB Drive I/O (read_ahead_kb=1024, nr_requests=64)..."
cat > /etc/udev/rules.d/60-vickyhome-disk-tuning.rules << 'EOF'
# VickyHome: optimize sequential streaming & file transfers on spinning SATA/USB drives
ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{queue/rotational}=="1", ATTR{queue/read_ahead_kb}="1024", ATTR{queue/nr_requests}="64"
EOF
for d in /sys/block/sd*; do
    [ -e "$d" ] || continue
    if [ "$(cat "$d/queue/rotational" 2>/dev/null || echo 0)" = "1" ]; then
        echo 1024 > "$d/queue/read_ahead_kb" 2>/dev/null || true
        echo 64 > "$d/queue/nr_requests" 2>/dev/null || true
    fi
done

# 2. Persistent udev rule disabling USB autosuspend for external USB webcams & USB storage
echo "[2/5] Disabling USB autosuspend for external webcam & USB storage..."
cat > /etc/udev/rules.d/61-vickyhome-usb-stability.rules << 'EOF'
# Keep external USB webcams & USB mass storage awake (prevents disconnects & /cam wake lag)
ACTION=="add", SUBSYSTEM=="usb", ATTR{bInterfaceClass}=="0e", TEST=="../power/control", ATTR{../power/control}="on"
ACTION=="add", SUBSYSTEM=="usb", ATTR{bInterfaceClass}=="08", TEST=="../power/control", ATTR{../power/control}="on"
EOF
for u in /sys/bus/usb/devices/[0-9]-[0-9]*; do
    [ -f "$u/product" ] || continue
    prod="$(cat "$u/product" 2>/dev/null || true)"
    case "$prod" in
        *camera*|*Camera*|*Webcam*|*Disk*|*Storage*|*Mass*)
            echo on > "$u/power/control" 2>/dev/null || true
            ;;
    esac
done

# 3. CPU schedutil governor + zram0/LAN sysctl tuning (persisted via late boot oneshot so nothing overrides it)
echo "[3/5] Applying zram0 (page-cluster=0, swappiness=60) + LAN + CPU schedutil tuning..."
cat > /etc/sysctl.d/999-vickyhome-hardware.conf << 'EOF'
# VickyHome hardware tuning for 992 MB RAM + 512 MB lz4 zram0 + wired Ethernet LAN
vm.swappiness = 60
vm.page-cluster = 0
vm.vfs_cache_pressure = 120
vm.dirty_background_ratio = 5
vm.dirty_ratio = 15
vm.dirty_writeback_centisecs = 1500
net.core.netdev_max_backlog = 2048
net.core.rmem_max = 4194304
net.core.wmem_max = 4194304
net.ipv4.tcp_rmem = 4096 87380 4194304
net.ipv4.tcp_wmem = 4096 65536 4194304
net.ipv4.tcp_fastopen = 3
net.ipv4.tcp_mtu_probing = 1
EOF
sysctl -p /etc/sysctl.d/999-vickyhome-hardware.conf >/dev/null

# Install tiny boot-time hardware tuning service (re-applies schedutil & sysctl after any legacy init scripts)
cat > /etc/systemd/system/vickyhome-hw-tune.service << 'EOF'
[Unit]
Description=VickyHome Hardware Governor & zram/IO Tuning
After=multi-user.target

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do [ -f "$g" ] && echo schedutil > "$g" 2>/dev/null || true; done; sysctl -p /etc/sysctl.d/999-vickyhome-hardware.conf >/dev/null 2>&1 || true; for d in /sys/block/sd*; do [ -e "$d/queue/read_ahead_kb" ] && echo 1024 > "$d/queue/read_ahead_kb" 2>/dev/null || true; done'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    [ -f "$g" ] && echo schedutil > "$g" 2>/dev/null || true
done

# 4. Priority QoS drop-ins so Cinema streaming & AdGuard DNS never stutter
echo "[4/5] Applying CPU/IO priority QoS for Cinema & AdGuardHome (without restarting DNS)..."
mkdir -p /etc/systemd/system/vickyhome-cinema.service.d
cat > /etc/systemd/system/vickyhome-cinema.service.d/qos.conf << 'EOF'
[Service]
Nice=-5
IOSchedulingClass=best-effort
IOSchedulingPriority=1
EOF

mkdir -p /etc/systemd/system/AdGuardHome.service.d
cat > /etc/systemd/system/AdGuardHome.service.d/qos.conf << 'EOF'
[Service]
Nice=-5
EOF

# Apply live renice immediately to running PIDs so zero service restarts are needed
AG_PID="$(pgrep -x AdGuardHome | head -n 1 || true)"
[ -n "${AG_PID}" ] && renice -n -5 -p "${AG_PID}" >/dev/null 2>&1 || true
CIN_PID="$(pgrep -f /usr/local/bin/vickyhome-cinema.py | head -n 1 || true)"
[ -n "${CIN_PID}" ] && renice -n -5 -p "${CIN_PID}" >/dev/null 2>&1 || true
[ -n "${CIN_PID}" ] && ionice -c 2 -n 1 -p "${CIN_PID}" >/dev/null 2>&1 || true
DASH_PID="$(pgrep -f 'python3 /home/vicky/newdash25.py' | head -n 1 || true)"
[ -n "${DASH_PID}" ] && renice -n 5 -p "${DASH_PID}" >/dev/null 2>&1 || true

# 5. Reload systemd & enable persistent hardware tune service
echo "[5/5] Reloading systemd & enabling persistent boot hardware tuning..."
udevadm control --reload-rules 2>/dev/null || true
systemctl daemon-reload
systemctl enable vickyhome-hw-tune.service >/dev/null 2>&1 || true

echo ""
echo "--- AFTER ---"
echo "  CPU Gov : $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || echo N/A) | Temp: $(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo N/A) mC"
for d in sda sdb; do
    [ -e "/sys/block/$d" ] && echo "  Disk $d : ra_kb=$(cat /sys/block/$d/queue/read_ahead_kb 2>/dev/null) nr_req=$(cat /sys/block/$d/queue/nr_requests 2>/dev/null)"
done
echo "  zram VM : swappiness=$(cat /proc/sys/vm/swappiness 2>/dev/null) page-cluster=$(cat /proc/sys/vm/page-cluster 2>/dev/null)"
for u in /sys/bus/usb/devices/[0-9]-[0-9]*; do
    [ -f "$u/product" ] && echo "  USB $(basename $u): $(cat $u/product 2>/dev/null) -> power=$(cat $u/power/control 2>/dev/null)"
done
echo ""
echo "Hardware optimization complete & persisted across reboots!"
