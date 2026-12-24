#!/bin/bash
# enable_wifi_bt.sh - Safely enables built-in Broadcom BCM4312 Wi-Fi & Bluetooth on Lenovo S10e
# Keeps wired Ethernet (enp2s0), PulseAudio disabled (RAM savings), and all server services untouched.
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Run with sudo: sudo bash $0"
    exit 1
fi

KVER="$(uname -r)"
echo "=========================================="
echo "  VickyHome Wi-Fi & Bluetooth Enabler"
echo "  Kernel: ${KVER}"
echo "=========================================="

# 1. Unblock & start Bluetooth
echo "[1/4] Unblocking Bluetooth & starting bluetooth.service..."
rfkill unblock bluetooth 2>/dev/null || /usr/sbin/rfkill unblock bluetooth 2>/dev/null || true
systemctl enable --now bluetooth.service 2>/dev/null || true
sleep 2

echo "--- Bluetooth Adapter Check ---"
if hciconfig -a 2>/dev/null | grep -q 'hci'; then
    hciconfig -a | head -n 8
    echo "Bluetooth hardware detected and READY!"
else
    echo "Note: Bluetooth is unblocked & bluetooth.service is running, but no internal hci0 chip responded."
    echo "      (Some S10e units shipped without the optional BT daughterboard; any USB BT dongle will plug-and-play.)"
fi

# 2. Install matching kernel headers so already-installed broadcom-sta-dkms compiles wl.ko
echo ""
echo "[2/4] Installing linux-headers-${KVER} from Debian Buster archive..."
apt-get -o Acquire::Check-Valid-Until=false update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "linux-headers-${KVER}"

# 3. Build & load Broadcom STA (wl) driver for BCM4312 (14e4:4315)
echo ""
echo "[3/4] Compiling & loading Broadcom wl Wi-Fi module..."
dkms autoinstall -k "${KVER}" || dpkg-reconfigure -f noninteractive broadcom-sta-dkms || true
rfkill unblock wifi 2>/dev/null || /usr/sbin/rfkill unblock wifi 2>/dev/null || true
modprobe -r b43 b43legacy bcma ssb 2>/dev/null || true
modprobe wl
echo "wl" > /etc/modules-load.d/broadcom-wl.conf
sleep 2

# 4. Clean apt cache & verify Wi-Fi interface (without touching wired enp2s0)
echo ""
echo "[4/4] Cleaning APT cache & verifying interfaces..."
apt-get clean || true

echo ""
echo "=== Network Interfaces ==="
ip -brief link
echo ""
echo "=== RFKill Status ==="
/usr/sbin/rfkill list all 2>/dev/null || rfkill list all 2>/dev/null || true
echo ""
WIFI_IF="$(ip -o link show | awk -F': ' '{print $2}' | grep -E '^(wl|wlan)' | head -n 1 || true)"
if [ -n "${WIFI_IF}" ]; then
    /sbin/iwconfig "${WIFI_IF}" power off 2>/dev/null || true
    echo "Wi-Fi interface READY: ${WIFI_IF} (Power Management OFF for smooth server latency)"
    echo "To scan nearby Wi-Fi networks: sudo iwlist ${WIFI_IF} scan | grep ESSID"
else
    echo "WARNING: No wl*/wlan* interface appeared yet. Check 'dkms status' and 'dmesg | tail -n 20'."
fi
