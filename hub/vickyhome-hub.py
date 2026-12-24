#!/usr/bin/env python3
"""vickyhome-hub.py (v4.0) - Unified All-in-One Control Center PWA for VickyHome Server.

Runs on port 80 (or configured PORT) with ~14 MB RAM using pure Python 3.7+ stdlib.
Brings every home server feature into ONE clean mobile + desktop web app:
- Home Overview: Health score, CPU/RAM/Temp/Disk, Active Festival Theme, AdGuard stats, App Launcher
- Wall Display (:8765): Slides, Play/Pause, Brightness, Themes, 2027 Fireworks/Festivals, Banner, Timer
- Projector Cinema (:8096): Now Playing, Play/Pause/Seek, 4K Clarity Mode, Split A/B, Stats HUD, Movie Launcher
- AdGuard Home (:8081): Protection toggle, 1-tap Block/Allow redirect domains, live Query Log actions
- AI Health Guard (v3.1): All 11 services status + safe allowlisted restart, live Free AI Audit, Heal history
- Tools: Tailscale/LAN links, Safe cache/log cleanup, Poster refresh, System summary
"""

HUB_VERSION = "4.1"

import base64
import datetime
import ipaddress
import json
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

CONF_PATH = "/etc/vickyhome-hub.conf"
DASH_CONF_PATH = "/home/vicky/dashboard_config.json"
HEALER_BIN = "/usr/local/bin/vickyhome-ai-healer.py"
HEALER_STATE = "/var/lib/vickyhome-ai-healer/state.json"

ALLOWED_RESTART_SERVICES = (
    "AdGuardHome",
    "tailscaled",
    "filebrowser",
    "copyparty",
    "smbd",
    "cups",
    "vicky-print-agent",
    "vickyhome-cinema",
    "vickyhome-telegram-bot",
    "vickyhome-auth-alert",
)

MONITORED_UNITS = ALLOWED_RESTART_SERVICES + ("vickyhome-ai-healer.timer",)

DEFAULT_CONF = {
    "HOST": "0.0.0.0",
    "PORT": "80",
    "DASH_URL": "http://127.0.0.1:8765",
    "CINEMA_URL": "http://127.0.0.1:8096",
    "ADGUARD_URL": "http://127.0.0.1:8081",
    "LAN_ONLY": "1",
}


def parse_kv_file(path):
    out = {}
    if not path or not os.path.isfile(path):
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                s = raw.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    out[k] = v
    except Exception:
        pass
    return out


def load_conf(conf_path=CONF_PATH):
    cfg = dict(DEFAULT_CONF)
    cfg.update(parse_kv_file(conf_path))
    return cfg


def is_private_client_ip(ip_str):
    if not ip_str:
        return False
    raw = str(ip_str).strip()
    if raw.startswith("::ffff:"):
        raw = raw[7:]
    try:
        addr = ipaddress.ip_address(raw)
        if addr.is_loopback or addr.is_private or addr.is_link_local:
            return True
        # Tailscale CGNAT 100.64.0.0/10
        if isinstance(addr, ipaddress.IPv4Address) and addr in ipaddress.ip_network("100.64.0.0/10"):
            return True
        return False
    except ValueError:
        return False


def sanitize_domain(raw):
    s = (raw or "").strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = s.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0].strip(".")
    if not s or len(s) > 253 or "." not in s:
        return ""
    if not re.match(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$", s):
        return ""
    return s


def sanitize_mac(raw):
    s = (raw or "").strip().upper()
    return s if re.match(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$", s) else ""


def sanitize_ssid(raw):
    s = (raw or "").strip()
    if not s or len(s) > 64 or any(ord(c) < 32 for c in s):
        return ""
    return s


def run_cmd(cmd, timeout=8):
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


class HubBackend:
    def __init__(self, cfg, dash_conf_path=DASH_CONF_PATH, healer_bin=HEALER_BIN, healer_state=HEALER_STATE):
        self.cfg = dict(cfg)
        self.dash_conf_path = dash_conf_path
        self.healer_bin = healer_bin
        self.healer_state = healer_state
        self.dash_url = self.cfg.get("DASH_URL", "http://127.0.0.1:8765").rstrip("/")
        self.cinema_url = self.cfg.get("CINEMA_URL", "http://127.0.0.1:8096").rstrip("/")
        self.adguard_url = self.cfg.get("ADGUARD_URL", "http://127.0.0.1:8081").rstrip("/")

    def _read_dash_conf(self):
        try:
            with open(self.dash_conf_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _dash_token(self):
        d = self._read_dash_conf()
        return str(d.get("phone_control", {}).get("token", "home8765"))

    def _adguard_base_and_headers(self):
        d = self._read_dash_conf()
        ag = d.get("adguard", {}) if isinstance(d, dict) else {}
        raw_url = str(ag.get("url") or self.adguard_url).rstrip("/")
        p = urllib.parse.urlparse(raw_url)
        base = f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else self.adguard_url
        user = str(ag.get("username", ""))
        pwd = str(ag.get("password", ""))
        hdrs = {"Content-Type": "application/json"}
        if user:
            tok = base64.b64encode((user + ":" + pwd).encode("utf-8")).decode("ascii")
            hdrs["Authorization"] = "Basic " + tok
        return base, hdrs

    def _http_json(self, method, url, payload=None, headers=None, timeout=5):
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace").strip()
                if not raw:
                    return {}, None
                try:
                    return json.loads(raw), None
                except Exception:
                    return {"raw": raw}, None
        except urllib.error.HTTPError as e:
            return None, f"HTTP {e.code}"
        except Exception as e:
            return None, str(e)[:120]

    # ---------- System Metrics ----------
    def get_system_metrics(self):
        mem = {"total_mb": 0, "avail_mb": 0, "used_mb": 0, "swap_total_mb": 0, "swap_used_mb": 0, "swap_pct": 0.0}
        try:
            vals = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2:
                        vals[parts[0].rstrip(":")] = int(parts[1])
            tot = vals.get("MemTotal", 0) // 1024
            av = vals.get("MemAvailable", vals.get("MemFree", 0)) // 1024
            st = vals.get("SwapTotal", 0) // 1024
            sf = vals.get("SwapFree", 0) // 1024
            su = max(0, st - sf)
            mem = {
                "total_mb": tot,
                "avail_mb": av,
                "used_mb": max(0, tot - av),
                "swap_total_mb": st,
                "swap_used_mb": su,
                "swap_pct": round(su * 100.0 / st, 1) if st > 0 else 0.0,
            }
        except Exception:
            pass

        temp_c = None
        try:
            base = "/sys/class/thermal"
            if os.path.isdir(base):
                temps = []
                for e in sorted(os.listdir(base)):
                    if e.startswith("thermal_zone"):
                        try:
                            v = int(open(os.path.join(base, e, "temp")).read().strip())
                            c = v / 1000.0 if v > 200 else float(v)
                            if 5 <= c <= 125:
                                temps.append(round(c, 1))
                        except Exception:
                            pass
                if temps:
                    temp_c = max(temps)
        except Exception:
            pass

        load_5m = 0.0
        try:
            load_5m = round(float(open("/proc/loadavg").read().split()[1]), 2)
        except Exception:
            pass

        uptime_str = "--"
        try:
            secs = int(float(open("/proc/uptime").read().split()[0]))
            d = secs // 86400
            h = (secs % 86400) // 3600
            m = (secs % 3600) // 60
            uptime_str = (f"{d}d " if d else "") + f"{h}h {m}m"
        except Exception:
            pass

        disk = {"total_gb": 0.0, "free_gb": 0.0, "used_pct": 0.0}
        try:
            sv = os.statvfs("/")
            tot = sv.f_blocks * sv.f_frsize
            free = sv.f_bavail * sv.f_frsize
            disk = {
                "total_gb": round(tot / (1024.0 ** 3), 1),
                "free_gb": round(free / (1024.0 ** 3), 1),
                "used_pct": round((tot - free) * 100.0 / tot, 1) if tot > 0 else 0.0,
            }
        except Exception:
            pass

        ts_ip = ""
        rc_ts, out_ts, _ = run_cmd(["tailscale", "ip", "-4"], timeout=3)
        if rc_ts == 0 and out_ts:
            ts_ip = out_ts.splitlines()[0].strip()

        return {
            "hostname": socket.gethostname(),
            "uptime": uptime_str,
            "temp_c": temp_c,
            "load_5m": load_5m,
            "mem": mem,
            "disk": disk,
            "tailscale_ip": ts_ip,
        }

    def get_services_status(self):
        out = []
        for unit in MONITORED_UNITS:
            name = unit if "." in unit else f"{unit}.service"
            rc, st, _ = run_cmd(["systemctl", "is-active", name], timeout=3)
            out.append({
                "name": unit,
                "active": (rc == 0 and st == "active"),
                "state": st or "unknown",
                "can_restart": unit in ALLOWED_RESTART_SERVICES,
            })
        rc_d, out_d, _ = run_cmd(["pgrep", "-f", "python3 /home/vicky/newdash25.py"], timeout=3)
        out.append({
            "name": "Wall Dashboard",
            "active": (rc_d == 0 and bool(out_d)),
            "state": "active" if (rc_d == 0 and out_d) else "stopped",
            "can_restart": False,
        })
        return out

    # ---------- Wall Dashboard Proxy ----------
    def dash_status(self):
        tok = urllib.parse.quote(self._dash_token())
        data, err = self._http_json("GET", f"{self.dash_url}/api/status?token={tok}", timeout=4)
        return data if data is not None else {"error": err or "Offline"}

    def dash_action(self, endpoint, payload=None):
        allowed = {
            "page", "page/next", "page/prev", "rotate/set", "rotate/toggle",
            "photo/skip", "theme", "celebration", "brightness", "night_sleep",
            "message", "message/clear", "timer", "timer/cancel",
        }
        ep = str(endpoint or "").strip().lstrip("/")
        if ep not in allowed:
            return None, "Endpoint not allowed"
        tok = urllib.parse.quote(self._dash_token())
        return self._http_json("POST", f"{self.dash_url}/api/{ep}?token={tok}", payload=payload or {}, timeout=5)

    # ---------- Cinema Proxy ----------
    def cinema_state(self):
        st, err = self._http_json("GET", f"{self.cinema_url}/api/remote/state", timeout=4)
        if st is None:
            return {"connected": False, "error": err or "Offline"}
        return st

    def cinema_library(self):
        data, err = self._http_json("GET", f"{self.cinema_url}/api/library", timeout=5)
        if data is None:
            return {"items": [], "error": err or "Offline"}
        items = [
            {
                "rel": it.get("rel", ""),
                "title": it.get("title", ""),
                "cast": it.get("cast", ""),
                "size_str": it.get("size_str", ""),
                "is_clip": bool(it.get("is_clip")),
                "position": it.get("position", 0),
                "duration": it.get("duration", 0),
                "watched": bool(it.get("watched")),
            }
            for it in (data.get("items") or [])
        ]
        return {"items": items, "cinema_mode": bool(data.get("cinema_mode"))}

    def cinema_cmd(self, action, payload=None):
        if action == "cinema_mode":
            return self._http_json("POST", f"{self.cinema_url}/api/cinema_mode", payload=payload or {}, timeout=4)
        if action == "refresh_posters":
            return self._http_json("POST", f"{self.cinema_url}/api/posters/refresh", payload={}, timeout=6)
        return self._http_json("POST", f"{self.cinema_url}/api/remote/cmd", payload={"action": action, "payload": payload or {}}, timeout=4)

    # ---------- AdGuard Home Proxy ----------
    def adguard_summary(self):
        base, hdrs = self._adguard_base_and_headers()
        st, err = self._http_json("GET", f"{base}/control/status", headers=hdrs, timeout=4)
        if st is None:
            return {"online": False, "error": err or "Offline"}
        stats, _ = self._http_json("GET", f"{base}/control/stats", headers=hdrs, timeout=4)
        filt, _ = self._http_json("GET", f"{base}/control/filtering/status", headers=hdrs, timeout=4)
        qlog, _ = self._http_json("GET", f"{base}/control/querylog?limit=35", headers=hdrs, timeout=4)

        total_q = int((stats or {}).get("num_dns_queries", 0) or 0)
        blocked_q = int((stats or {}).get("num_blocked_filtering", 0) or 0)
        pct = round(blocked_q * 100.0 / total_q, 1) if total_q > 0 else 0.0
        rules_cnt = sum((f.get("rules_count") or 0) for f in ((filt or {}).get("filters") or []) if f.get("enabled"))
        user_rules = (filt or {}).get("user_rules") or []

        recent = []
        seen = set()
        for item in ((qlog or {}).get("data") or []):
            dom = (item.get("question") or {}).get("name", "")
            if not dom or dom in seen:
                continue
            seen.add(dom)
            reason = item.get("reason", "")
            recent.append({
                "domain": dom,
                "blocked": ("Filtered" in reason or reason == "RewriteRule"),
                "reason": reason,
            })
            if len(recent) >= 16:
                break

        return {
            "online": True,
            "protection_enabled": bool(st.get("protection_enabled")),
            "total_queries": total_q,
            "blocked_queries": blocked_q,
            "blocked_pct": pct,
            "rules_count": rules_cnt,
            "user_rules_count": len(user_rules),
            "recent_queries": recent,
        }

    def adguard_toggle_protection(self, enabled):
        base, hdrs = self._adguard_base_and_headers()
        res, err = self._http_json("POST", f"{base}/control/dns_config", payload={"protection_enabled": bool(enabled)}, headers=hdrs, timeout=5)
        if err:
            return None, err
        return {"ok": True, "protection_enabled": bool(enabled), "status": f"AdGuard Protection {'ON' if enabled else 'PAUSED'}"}, None

    def adguard_set_domain_rule(self, domain, mode):
        dom = sanitize_domain(domain)
        if not dom:
            return None, "Enter a valid domain (e.g. adsite.com)"
        base, hdrs = self._adguard_base_and_headers()
        filt, err = self._http_json("GET", f"{base}/control/filtering/status", headers=hdrs, timeout=5)
        if filt is None:
            return None, err or "AdGuard unreachable"
        rules = list(filt.get("user_rules") or [])
        block_rule = f"||{dom}^$important"
        allow_rule = f"@@||{dom}^$important"
        rules = [r for r in rules if r.strip() not in (block_rule, allow_rule, f"||{dom}^", f"@@||{dom}^")]
        if mode == "block":
            rules.append(block_rule)
            msg = f"Blocked {dom} forever ($important)"
        elif mode == "allow":
            rules.append(allow_rule)
            msg = f"Whitelisted {dom} ($important)"
        else:
            return None, "Invalid mode"
        _, err2 = self._http_json("POST", f"{base}/control/filtering/set_rules", payload={"rules": rules}, headers=hdrs, timeout=10)
        if err2:
            return None, err2
        return {"ok": True, "domain": dom, "mode": mode, "status": msg}, None

    # ---------- AI Auto-Healer & Safe Ops ----------
    def healer_summary(self):
        st = {}
        try:
            if os.path.isfile(self.healer_state):
                with open(self.healer_state, "r", encoding="utf-8") as f:
                    st = json.load(f)
        except Exception:
            pass
        ts = st.get("last_check_ts", 0)
        last_when = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "Not yet run"
        return {
            "last_check": last_when,
            "last_status": st.get("last_status", "unknown"),
            "last_provider": st.get("last_provider", "Local SRE Engine"),
            "history": (st.get("history") or [])[-8:][::-1],
        }

    def run_healer_check(self, force_ai=False):
        if not os.path.isfile(self.healer_bin):
            return {"ok": False, "output": "AI Auto-Healer not installed yet."}
        cmd = ["/usr/bin/python3", "-B", self.healer_bin, "--check-only"]
        if force_ai:
            cmd.append("--force-ai")
        rc, out, err = run_cmd(cmd, timeout=28)
        return {"ok": rc == 0, "output": out or err or "No output"}

    def restart_allowlisted_service(self, svc_name):
        s = str(svc_name or "").strip()
        if s not in ALLOWED_RESTART_SERVICES:
            return False, f"Blocked: {s} is not in safe restart allowlist"
        rc, _, err = run_cmd(["systemctl", "restart", f"{s}.service"], timeout=20)
        time.sleep(1.5)
        rc2, st, _ = run_cmd(["systemctl", "is-active", f"{s}.service"], timeout=4)
        ok = (rc == 0 and rc2 == 0 and st == "active")
        return ok, (f"{s} restarted & active" if ok else f"{s} restart issue: {err[:100]}")

    def run_safe_maintenance(self, task):
        t = str(task or "").strip().lower()
        if t == "clear_caches":
            run_cmd(["sync"], timeout=10)
            try:
                with open("/proc/sys/vm/drop_caches", "w", encoding="utf-8") as f:
                    f.write("3\n")
                m = self.get_system_metrics()["mem"]
                return True, f"Kernel caches cleared — {m['avail_mb']} MB RAM available"
            except Exception as e:
                return False, f"Needs root permission: {e}"
        if t == "trim_logs":
            run_cmd(["journalctl", "--vacuum-size=20M"], timeout=15)
            run_cmd(["apt-get", "clean"], timeout=15)
            d = self.get_system_metrics()["disk"]
            return True, f"Logs & APT cache trimmed — {d['free_gb']} GB disk free"
        if t == "refresh_posters":
            res, err = self.cinema_cmd("refresh_posters")
            return (res is not None), (res.get("status", "Posters refreshed") if res else f"Cinema error: {err}")
        return False, "Unknown maintenance task"

    # ---------- Wi-Fi Control (nmcli, never touches wired enp2s0) ----------
    def _find_wifi_dev(self):
        rc, out, _ = run_cmd(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev"], timeout=5)
        if rc == 0 and out:
            for line in out.splitlines():
                parts = line.split(":")
                if len(parts) >= 4 and parts[1] == "wifi":
                    return parts[0], parts[2], ":".join(parts[3:])
        return "", "", ""

    def wifi_status(self):
        dev, state, conn = self._find_wifi_dev()
        _, rad, _ = run_cmd(["nmcli", "radio", "wifi"], timeout=4)
        radio_on = (rad.strip().lower() == "enabled")
        wifi_ip = ""
        if dev:
            rc_ip, out_ip, _ = run_cmd(["ip", "-4", "-o", "addr", "show", "dev", dev], timeout=4)
            if rc_ip == 0 and out_ip:
                m = re.search(r"inet\s+([0-9.]+)", out_ip)
                if m:
                    wifi_ip = m.group(1)
        saved = []
        rc_s, out_s, _ = run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "con", "show"], timeout=5)
        if rc_s == 0 and out_s:
            for line in out_s.splitlines():
                if ":802-11-wireless" in line:
                    saved.append(line.rsplit(":", 1)[0])
        return {
            "available": bool(dev),
            "device": dev,
            "radio_on": radio_on,
            "connected": (state == "connected" and bool(conn)),
            "state": state or ("ready" if dev else "unavailable"),
            "ssid": conn if state == "connected" else "",
            "ip": wifi_ip,
            "saved": saved[:15],
        }

    def wifi_scan(self):
        st = self.wifi_status()
        if not st["available"]:
            return {"ok": False, "networks": [], "error": "No Wi-Fi interface detected yet"}
        if not st["radio_on"]:
            run_cmd(["nmcli", "radio", "wifi", "on"], timeout=5)
        rc, out, err = run_cmd(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"], timeout=16)
        if rc != 0:
            return {"ok": False, "networks": [], "error": err[:120] or "Scan failed"}
        best = {}
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) < 4:
                continue
            in_use = (parts[0].strip() == "*")
            sec = parts[-1].strip()
            sig_s = parts[-2].strip()
            ssid = ":".join(parts[1:-2]).replace("\\:", ":").strip()
            if not ssid:
                continue
            try:
                sig = int(sig_s)
            except ValueError:
                sig = 0
            prev = best.get(ssid)
            if not prev or sig > prev["signal"] or in_use:
                best[ssid] = {"ssid": ssid, "signal": sig, "security": sec or "Open", "in_use": in_use}
        nets = sorted(best.values(), key=lambda x: (not x["in_use"], -x["signal"]))
        return {"ok": True, "networks": nets[:25]}

    def wifi_connect(self, ssid, password=""):
        clean_ssid = sanitize_ssid(ssid)
        if not clean_ssid:
            return False, "Invalid Wi-Fi network name (SSID)"
        pwd = str(password or "")
        if len(pwd) > 128 or any(ord(c) < 32 for c in pwd):
            return False, "Invalid password characters"
        run_cmd(["rfkill", "unblock", "wifi"], timeout=4)
        run_cmd(["nmcli", "radio", "wifi", "on"], timeout=5)
        dev, _, _ = self._find_wifi_dev()
        if not dev:
            return False, "No Wi-Fi adapter found"

        # Rescan so nmcli 1.14 sees the BSSID cleanly
        run_cmd(["nmcli", "dev", "wifi", "rescan", "ifname", dev], timeout=8)

        # If a new password was provided, clear any broken old profile with same SSID
        if pwd:
            st = self.wifi_status()
            if clean_ssid in (st.get("saved") or []):
                run_cmd(["nmcli", "con", "delete", clean_ssid], timeout=6)

        cmd = ["nmcli", "--wait", "20", "dev", "wifi", "connect", clean_ssid, "ifname", dev]
        if pwd:
            cmd.extend(["password", pwd])
        rc, out, err = run_cmd(cmd, timeout=26)

        # Fallback for nmcli 1.14 + Broadcom wl WPA1/WPA2 secrets quirk
        if rc != 0 and pwd:
            run_cmd(["nmcli", "con", "delete", clean_ssid], timeout=5)
            rc_add, out_a, err_a = run_cmd([
                "nmcli", "con", "add", "type", "wifi", "ifname", dev,
                "con-name", clean_ssid, "ssid", clean_ssid,
                "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", pwd,
            ], timeout=10)
            if rc_add == 0:
                rc, out, err = run_cmd(["nmcli", "--wait", "20", "con", "up", clean_ssid], timeout=25)
            else:
                out, err = out_a, err_a

        if rc == 0:
            run_cmd(["/sbin/iwconfig", dev, "power", "off"], timeout=4)
            return True, f"Connected to Wi-Fi: {clean_ssid}"
        return False, (err or out or "Wi-Fi connection failed (check password)")[:160]

    def wifi_disconnect(self):
        dev, _, _ = self._find_wifi_dev()
        if not dev:
            return False, "No Wi-Fi adapter found"
        rc, out, err = run_cmd(["nmcli", "dev", "disconnect", dev], timeout=10)
        return (rc == 0), (f"Disconnected {dev}" if rc == 0 else (err or out or "Disconnect failed")[:120])

    def wifi_toggle(self, enabled):
        if enabled:
            run_cmd(["rfkill", "unblock", "wifi"], timeout=4)
        rc, _, err = run_cmd(["nmcli", "radio", "wifi", "on" if enabled else "off"], timeout=8)
        return (rc == 0), (f"Wi-Fi {'ON' if enabled else 'OFF'}" if rc == 0 else err[:100])

    def wifi_forget(self, name):
        clean = sanitize_ssid(name)
        st = self.wifi_status()
        if not clean or clean not in st.get("saved", []):
            return False, "Saved Wi-Fi profile not found"
        rc, _, err = run_cmd(["nmcli", "con", "delete", clean], timeout=8)
        return (rc == 0), (f"Forgot Wi-Fi: {clean}" if rc == 0 else err[:100])

    # ---------- Bluetooth Control (bluetoothctl + rfkill) ----------
    def bt_status(self):
        rc_sh, out_sh, _ = run_cmd(["bluetoothctl", "show"], timeout=5)
        available = (rc_sh == 0 and "Controller " in out_sh)
        powered = ("Powered: yes" in out_sh)
        adapter_mac = ""
        m = re.search(r"Controller\s+([0-9A-Fa-f:]{17})", out_sh)
        if m:
            adapter_mac = m.group(1).upper()

        devices = []
        if available:
            rc_d, out_d, _ = run_cmd(["bluetoothctl", "devices"], timeout=5)
            if rc_d == 0 and out_d:
                for line in out_d.splitlines():
                    dm = re.match(r"Device\s+([0-9A-Fa-f:]{17})\s+(.*)", line.strip())
                    if not dm:
                        continue
                    mac = dm.group(1).upper()
                    name = dm.group(2).strip() or mac
                    _, info_out, _ = run_cmd(["bluetoothctl", "info", mac], timeout=3)
                    devices.append({
                        "mac": mac,
                        "name": name,
                        "paired": ("Paired: yes" in info_out),
                        "connected": ("Connected: yes" in info_out),
                        "trusted": ("Trusted: yes" in info_out),
                    })
                    if len(devices) >= 20:
                        break
        devices.sort(key=lambda x: (not x["connected"], not x["paired"], x["name"].lower()))
        return {
            "available": available,
            "powered": powered,
            "adapter_mac": adapter_mac,
            "devices": devices,
        }

    def bt_toggle(self, enabled):
        if enabled:
            run_cmd(["rfkill", "unblock", "bluetooth"], timeout=4)
            run_cmd(["systemctl", "start", "bluetooth.service"], timeout=6)
            run_cmd(["hciconfig", "hci0", "up"], timeout=4)
            time.sleep(0.6)
        rc, out, err = run_cmd(["bluetoothctl", "power", "on" if enabled else "off"], timeout=8)
        if enabled:
            run_cmd(["bluetoothctl", "pairable", "on"], timeout=4)
            run_cmd(["bluetoothctl", "discoverable", "on"], timeout=4)
        ok = (rc == 0 and "succeeded" in (out + err).lower()) or rc == 0
        return ok, (f"Bluetooth {'ON' if enabled else 'OFF'}" if ok else (err or out)[:100])

    def bt_scan(self):
        run_cmd(["rfkill", "unblock", "bluetooth"], timeout=4)
        run_cmd(["hciconfig", "hci0", "up"], timeout=4)
        run_cmd(["bluetoothctl", "power", "on"], timeout=5)
        run_cmd(["bluetoothctl", "pairable", "on"], timeout=4)
        run_cmd(["bluetoothctl", "--timeout", "7", "scan", "on"], timeout=12)
        return self.bt_status()

    def bt_action(self, mac, action):
        clean_mac = sanitize_mac(mac)
        act = str(action or "").strip().lower()
        if not clean_mac:
            return False, "Invalid Bluetooth MAC address"
        if act not in ("connect", "disconnect", "remove"):
            return False, "Invalid Bluetooth action"
        if act == "connect":
            run_cmd(["rfkill", "unblock", "bluetooth"], timeout=4)
            run_cmd(["hciconfig", "hci0", "up"], timeout=4)
            run_cmd(["bluetoothctl", "power", "on"], timeout=5)
            run_cmd(["bluetoothctl", "pairable", "on"], timeout=4)
            run_cmd(["bluetoothctl", "trust", clean_mac], timeout=6)
            _, info_out, _ = run_cmd(["bluetoothctl", "info", clean_mac], timeout=4)
            if "Paired: yes" not in info_out:
                # BlueZ 5.50 requires --agent NoInputNoOutput for non-interactive SSP pairing
                run_cmd(["bluetoothctl", "--agent", "NoInputNoOutput", "--timeout", "15", "pair", clean_mac], timeout=18)
                time.sleep(1.0)
            rc, out, err = run_cmd(["bluetoothctl", "--agent", "NoInputNoOutput", "--timeout", "14", "connect", clean_mac], timeout=18)
            _, info_after, _ = run_cmd(["bluetoothctl", "info", clean_mac], timeout=4)
            if "Connected: yes" in info_after:
                return True, f"Connected to {clean_mac}"
            if "Paired: yes" in info_after:
                return True, f"Paired & Trusted {clean_mac} (ready — accept/connect on your device if prompted)"
            detail = (out or err or "Pairing failed — put device in pairing mode").strip()
            detail = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", detail)
            return False, detail[-150:]
        if act == "disconnect":
            rc, out, err = run_cmd(["bluetoothctl", "disconnect", clean_mac], timeout=10)
            return (rc == 0), (f"Disconnected {clean_mac}" if rc == 0 else (err or out)[-120:])
        rc, out, err = run_cmd(["bluetoothctl", "remove", clean_mac], timeout=10)
        return (rc == 0), (f"Removed {clean_mac}" if rc == 0 else (err or out)[-120:])

    def get_overview(self):
        sys_m = self.get_system_metrics()
        dash = self.dash_status()
        cin = self.cinema_state()
        ag = self.adguard_summary()
        heal = self.healer_summary()
        svcs = self.get_services_status()
        active_cnt = sum(1 for s in svcs if s["active"])

        # Compute clean 0-100 health score
        score = 100
        if sys_m["mem"]["avail_mb"] and sys_m["mem"]["avail_mb"] < 120:
            score -= 20
        if sys_m["temp_c"] and sys_m["temp_c"] >= 80:
            score -= 15
        if sys_m["disk"]["used_pct"] >= 85:
            score -= 15
        down_cnt = len(svcs) - active_cnt
        score = max(0, score - down_cnt * 10)

        return {
            "version": HUB_VERSION,
            "score": score,
            "system": sys_m,
            "dashboard": dash,
            "cinema": cin,
            "adguard": ag,
            "healer": heal,
            "services": svcs,
            "services_active": active_cnt,
            "services_total": len(svcs),
        }


MANIFEST_JSON = json.dumps({
    "name": "VickyHome Hub",
    "short_name": "VickyHome",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#060912",
    "theme_color": "#0EA5E9",
    "icons": [
        {
            "src": "/icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
})

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">
<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#0EA5E9"/><stop offset="100%" stop-color="#6366F1"/></linearGradient></defs>
<rect width="192" height="192" rx="44" fill="#070B14"/>
<rect x="14" y="14" width="164" height="164" rx="34" fill="url(#g)" opacity="0.18"/>
<path d="M96 38 L150 82 L150 148 L114 148 L114 108 L78 108 L78 148 L42 148 L42 82 Z" fill="url(#g)"/>
<circle cx="96" cy="78" r="10" fill="#FDE047"/>
</svg>"""


HUB_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#060912">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<title>VickyHome Hub v__VERSION__</title>
<style>
  :root {
    --bg: #060912;
    --surface: #0D1424;
    --surface2: #131D33;
    --border: #1F2D49;
    --text: #F1F5F9;
    --muted: #94A3B8;
    --cyan: #38BDF8;
    --blue: #3B82F6;
    --green: #22C55E;
    --amber: #F59E0B;
    --red: #EF4444;
    --purple: #A855F7;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; -webkit-tap-highlight-color: transparent; }
  body { background: var(--bg); color: var(--text); min-height: 100vh; padding-bottom: 84px; }
  a { color: inherit; text-decoration: none; }

  /* Top App Bar */
  .topbar {
    position: sticky; top: 0; z-index: 50;
    background: rgba(6, 9, 18, 0.92); backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border); padding: 12px 16px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand-icon {
    width: 34px; height: 34px; border-radius: 10px;
    background: linear-gradient(135deg, #0EA5E9, #6366F1);
    display: flex; align-items: center; justify-content: center; font-size: 1.15rem; font-weight: 800;
  }
  .brand h1 { font-size: 1.08rem; font-weight: 800; letter-spacing: -0.01em; }
  .brand small { display: block; font-size: 0.72rem; color: var(--muted); }
  .top-right { display: flex; align-items: center; gap: 8px; }
  .score-pill {
    padding: 5px 11px; border-radius: 999px; font-size: 0.78rem; font-weight: 800;
    background: rgba(34, 197, 94, 0.14); border: 1px solid rgba(34, 197, 94, 0.45); color: #86EFAC;
  }
  .score-pill.warn { background: rgba(245, 158, 11, 0.15); border-color: rgba(245, 158, 11, 0.5); color: #FDE68A; }
  .score-pill.bad { background: rgba(239, 68, 68, 0.16); border-color: rgba(239, 68, 68, 0.5); color: #FCA5A5; }
  .icon-btn {
    background: var(--surface2); border: 1px solid var(--border); color: var(--text);
    border-radius: 10px; padding: 7px 11px; font-size: 0.82rem; font-weight: 700; cursor: pointer;
  }
  .icon-btn:active { transform: scale(0.96); }

  /* Desktop Tabs + Mobile Bottom Nav */
  .nav-tabs {
    position: fixed; bottom: 0; left: 0; right: 0; z-index: 60;
    background: rgba(11, 17, 30, 0.96); backdrop-filter: blur(12px);
    border-top: 1px solid var(--border);
    display: grid; grid-template-columns: repeat(7, 1fr); padding: 6px 2px calc(6px + env(safe-area-inset-bottom));
  }
  .nav-tab {
    background: none; border: none; color: var(--muted); cursor: pointer;
    display: flex; flex-direction: column; align-items: center; gap: 2px;
    padding: 6px 2px; border-radius: 10px; font-size: 0.7rem; font-weight: 700;
  }
  .nav-tab .ic { font-size: 1.15rem; line-height: 1.1; }
  .nav-tab.active { color: var(--cyan); background: rgba(56, 189, 248, 0.12); }

  @media (min-width: 820px) {
    body { padding-bottom: 24px; }
    .nav-tabs {
      position: sticky; top: 59px; bottom: auto; border-top: none; border-bottom: 1px solid var(--border);
      display: flex; justify-content: center; gap: 8px; padding: 8px 16px;
    }
    .nav-tab { flex-direction: row; gap: 7px; padding: 8px 16px; font-size: 0.86rem; }
  }

  /* Main Container */
  .wrap { max-width: 1020px; margin: 0 auto; padding: 14px; }
  .tab-pane { display: none; }
  .tab-pane.active { display: block; animation: fadeIn 0.18s ease; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }

  /* Cards & Grids */
  .card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
    padding: 15px; margin-bottom: 13px;
  }
  .card-hdr { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 11px; flex-wrap: wrap; }
  .card-title { font-size: 0.9rem; font-weight: 800; color: var(--cyan); text-transform: uppercase; letter-spacing: 0.05em; }
  .badge {
    font-size: 0.74rem; font-weight: 700; padding: 3px 9px; border-radius: 999px;
    background: var(--surface2); border: 1px solid var(--border); color: var(--muted);
  }
  .badge.ok { color: #86EFAC; border-color: rgba(34, 197, 94, 0.45); background: rgba(34, 197, 94, 0.12); }
  .badge.amber { color: #FDE68A; border-color: rgba(245, 158, 11, 0.45); background: rgba(245, 158, 11, 0.14); }
  .badge.red { color: #FCA5A5; border-color: rgba(239, 68, 68, 0.45); background: rgba(239, 68, 68, 0.14); }

  .metrics-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }
  @media (min-width: 640px) { .metrics-grid { grid-template-columns: repeat(4, 1fr); } }
  .metric-box {
    background: var(--surface2); border: 1px solid var(--border); border-radius: 12px; padding: 11px 12px;
  }
  .metric-box .k { font-size: 0.73rem; color: var(--muted); font-weight: 700; text-transform: uppercase; }
  .metric-box .v { font-size: 1.3rem; font-weight: 800; margin-top: 3px; }
  .metric-box .s { font-size: 0.74rem; color: var(--muted); margin-top: 2px; }

  /* App Launcher Tiles */
  .apps-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }
  @media (min-width: 640px) { .apps-grid { grid-template-columns: repeat(4, 1fr); } }
  .app-tile {
    background: linear-gradient(160deg, #131D33, #0D1424); border: 1px solid var(--border);
    border-radius: 14px; padding: 13px; display: flex; flex-direction: column; gap: 5px;
    transition: transform 0.12s, border-color 0.12s;
  }
  .app-tile:hover { border-color: var(--cyan); transform: translateY(-2px); }
  .app-tile .ic { font-size: 1.55rem; }
  .app-tile .nm { font-size: 0.92rem; font-weight: 800; }
  .app-tile .ds { font-size: 0.74rem; color: var(--muted); }

  /* Buttons & Inputs */
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; }
  .btn-grid-2 { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }
  .btn-grid-3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  .btn-grid-4 { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
  .btn {
    background: var(--surface2); border: 1px solid var(--border); color: var(--text);
    border-radius: 11px; padding: 10px 12px; font-size: 0.85rem; font-weight: 700;
    cursor: pointer; text-align: center; transition: transform 0.1s, border-color 0.12s;
  }
  .btn:hover { border-color: var(--cyan); }
  .btn:active { transform: scale(0.97); }
  .btn-cyan { background: #0C2A44; border-color: var(--cyan); color: #7DD3FC; }
  .btn-green { background: #0D2F1C; border-color: var(--green); color: #86EFAC; }
  .btn-amber { background: #362208; border-color: var(--amber); color: #FDE68A; }
  .btn-red { background: #3B1014; border-color: var(--red); color: #FCA5A5; }
  .btn-purple { background: #2B1245; border-color: var(--purple); color: #E9D5FF; }

  .in-row { display: flex; gap: 8px; flex-wrap: wrap; }
  input[type="text"], select {
    flex: 1; min-width: 150px; background: #080D18; border: 1px solid var(--border); color: var(--text);
    border-radius: 10px; padding: 10px 12px; font-size: 0.88rem; outline: none;
  }
  input[type="text"]:focus { border-color: var(--cyan); }
  input[type="range"] { width: 100%; accent-color: var(--cyan); height: 24px; cursor: pointer; }

  /* Lists */
  .svc-grid { display: grid; grid-template-columns: 1fr; gap: 8px; }
  @media (min-width: 640px) { .svc-grid { grid-template-columns: repeat(2, 1fr); } }
  .svc-item {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    background: var(--surface2); border: 1px solid var(--border); border-radius: 12px; padding: 10px 12px;
  }
  .svc-left { display: flex; align-items: center; gap: 9px; min-width: 0; }
  .dot { width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; }
  .dot.on { background: var(--green); box-shadow: 0 0 8px rgba(34, 197, 94, 0.7); }
  .dot.off { background: var(--red); box-shadow: 0 0 8px rgba(239, 68, 68, 0.7); }
  .svc-name { font-size: 0.88rem; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .mini-btn {
    background: #0B1220; border: 1px solid var(--border); color: var(--muted);
    border-radius: 8px; padding: 5px 9px; font-size: 0.74rem; font-weight: 700; cursor: pointer;
  }
  .mini-btn:hover { color: var(--cyan); border-color: var(--cyan); }

  /* Movies List */
  .movie-list { display: grid; grid-template-columns: 1fr; gap: 8px; max-height: 400px; overflow-y: auto; margin-top: 10px; }
  @media (min-width: 680px) { .movie-list { grid-template-columns: repeat(2, 1fr); } }
  .m-row {
    display: flex; align-items: center; gap: 10px; background: var(--surface2);
    border: 1px solid var(--border); border-radius: 12px; padding: 8px;
  }
  .m-row img { width: 42px; height: 60px; object-fit: cover; border-radius: 7px; background: #080D18; flex-shrink: 0; }
  .m-info { flex: 1; min-width: 0; }
  .m-t { font-size: 0.88rem; font-weight: 800; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .m-s { font-size: 0.74rem; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 2px; }

  /* Query Log & AI Output */
  .q-list { display: flex; flex-direction: column; gap: 6px; max-height: 320px; overflow-y: auto; }
  .q-item {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    background: var(--surface2); border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
  }
  .q-dom { font-size: 0.8rem; font-family: ui-monospace, Menlo, Consolas, monospace; word-break: break-all; flex: 1; }
  .q-dom.blk { color: #FCA5A5; }
  .q-dom.alw { color: #CBD5E1; }
  pre.ai-box {
    background: #070B14; border: 1px solid var(--border); border-radius: 12px;
    padding: 12px; font-size: 0.8rem; line-height: 1.5; color: #E2E8F0;
    white-space: pre-wrap; word-break: break-word; max-height: 340px; overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }

  /* Toast */
  #toast {
    position: fixed; bottom: 80px; left: 50%; transform: translateX(-50%); z-index: 99;
    background: #0F172A; border: 1.5px solid var(--cyan); color: #7DD3FC;
    padding: 9px 18px; border-radius: 999px; font-size: 0.86rem; font-weight: 700;
    opacity: 0; pointer-events: none; transition: opacity 0.2s; max-width: 92vw; text-align: center;
  }
  #toast.show { opacity: 1; }
</style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <div class="brand-icon">VH</div>
      <div>
        <h1>VickyHome Hub</h1>
        <small id="subHost">Connecting...</small>
      </div>
    </div>
    <div class="top-right">
      <span class="score-pill" id="scorePill">Health --</span>
      <button class="icon-btn" onclick="refreshAll(true)">Refresh</button>
    </div>
  </header>

  <nav class="nav-tabs" id="navTabs">
    <button class="nav-tab active" data-tab="home" onclick="switchTab('home')"><span class="ic">&#127968;</span><span>Home</span></button>
    <button class="nav-tab" data-tab="wall" onclick="switchTab('wall')"><span class="ic">&#128421;</span><span>Wall</span></button>
    <button class="nav-tab" data-tab="cinema" onclick="switchTab('cinema')"><span class="ic">&#127916;</span><span>Cinema</span></button>
    <button class="nav-tab" data-tab="connect" onclick="switchTab('connect')"><span class="ic">&#128225;</span><span>Wi-Fi/BT</span></button>
    <button class="nav-tab" data-tab="adguard" onclick="switchTab('adguard')"><span class="ic">&#128737;</span><span>AdGuard</span></button>
    <button class="nav-tab" data-tab="health" onclick="switchTab('health')"><span class="ic">&#129658;</span><span>AI Guard</span></button>
    <button class="nav-tab" data-tab="tools" onclick="switchTab('tools')"><span class="ic">&#9881;</span><span>Tools</span></button>
  </nav>

  <main class="wrap">
    <!-- ==================== 1. HOME TAB ==================== -->
    <section id="tab-home" class="tab-pane active">
      <div class="card">
        <div class="card-hdr">
          <div class="card-title">Live Server Snapshot</div>
          <span class="badge ok" id="celBadge">Theme: Auto</span>
        </div>
        <div class="metrics-grid">
          <div class="metric-box"><div class="k">RAM Free</div><div class="v" id="mRam">--</div><div class="s" id="mSwap">Swap --</div></div>
          <div class="metric-box"><div class="k">CPU Temp</div><div class="v" id="mTemp">--</div><div class="s" id="mLoad">Load --</div></div>
          <div class="metric-box"><div class="k">Disk Free</div><div class="v" id="mDisk">--</div><div class="s" id="mDiskPct">--</div></div>
          <div class="metric-box"><div class="k">Ads Blocked</div><div class="v" id="mAds">--</div><div class="s" id="mAdsPct">--</div></div>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">1-Tap Quick Actions</div><span class="badge" id="svcSummary">-- services</span></div>
        <div class="btn-grid-2">
          <button class="btn btn-cyan" id="qaCinema" onclick="cinCmd('cinema_mode')">Cinema Mode</button>
          <button class="btn btn-amber" onclick="dashAct('celebration',{mode:'newyear'})">&#127878; 2027 Fireworks</button>
          <button class="btn btn-green" onclick="dashAct('rotate/set',{paused:false})">&#9654; Play Wall</button>
          <button class="btn" onclick="dashAct('rotate/set',{paused:true})">&#9208; Pause Wall</button>
          <button class="btn btn-purple" onclick="dashAct('night_sleep',{})">&#127769; Night Clock</button>
          <button class="btn btn-cyan" onclick="switchTab('health'); runHealer(true);">&#129302; Free AI Audit</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">All Server Apps</div><span class="badge">Direct Open</span></div>
        <div class="apps-grid">
          <a class="app-tile" id="appCinema" target="_blank"><span class="ic">&#127916;</span><span class="nm">Projector Cinema</span><span class="ds">4K Clarity Player (:8096)</span></a>
          <a class="app-tile" id="appRemote" target="_blank"><span class="ic">&#128241;</span><span class="nm">Cinema Remote</span><span class="ds">Phone Controller</span></a>
          <a class="app-tile" id="appFiles" target="_blank"><span class="ic">&#128193;</span><span class="nm">FileBrowser</span><span class="ds">Browse &amp; Upload (:8080)</span></a>
          <a class="app-tile" id="appCopy" target="_blank"><span class="ic">&#128228;</span><span class="nm">CopyParty</span><span class="ds">Fast File Drop (:3923)</span></a>
          <a class="app-tile" id="appAdg" target="_blank"><span class="ic">&#128737;</span><span class="nm">AdGuard Home</span><span class="ds">Strict DNS Blocker (:8081)</span></a>
          <a class="app-tile" id="appWall" target="_blank"><span class="ic">&#128421;</span><span class="nm">Wall Remote</span><span class="ds">Notes &amp; Upload (:8765)</span></a>
          <a class="app-tile" id="appCockpit" target="_blank"><span class="ic">&#9881;</span><span class="nm">Cockpit Linux</span><span class="ds">Full Admin (:9090)</span></a>
          <a class="app-tile" href="#connect" onclick="event.preventDefault();switchTab('connect');"><span class="ic">&#128225;</span><span class="nm">Wi-Fi &amp; Bluetooth</span><span class="ds">1-Tap Wireless Connect</span></a>
          <a class="app-tile" href="#health" onclick="event.preventDefault();switchTab('health');"><span class="ic">&#129658;</span><span class="nm">AI Auto-Healer</span><span class="ds">Gemini &amp; Groq Guard</span></a>
        </div>
      </div>
    </section>

    <!-- ==================== 2. WALL DISPLAY TAB ==================== -->
    <section id="tab-wall" class="tab-pane">
      <div class="card">
        <div class="card-hdr"><div class="card-title">Wall Slideshow &amp; Pages</div><span class="badge" id="wallStatusBadge">--</span></div>
        <div class="btn-grid-4" style="margin-bottom:8px;">
          <button class="btn" onclick="dashAct('page/prev')">&#9664; Prev</button>
          <button class="btn btn-green" onclick="dashAct('rotate/set',{paused:false})">&#9654; Play</button>
          <button class="btn btn-amber" onclick="dashAct('rotate/set',{paused:true})">&#9208; Pause</button>
          <button class="btn" onclick="dashAct('page/next')">Next &#9654;</button>
        </div>
        <div class="btn-grid-4">
          <button class="btn" onclick="dashAct('page',{page:0})">Main</button>
          <button class="btn" onclick="dashAct('page',{page:1})">Weather</button>
          <button class="btn" onclick="dashAct('page',{page:2})">System</button>
          <button class="btn" onclick="dashAct('page',{page:6})">Photos</button>
          <button class="btn" onclick="dashAct('page',{page:4})">Sky</button>
          <button class="btn" onclick="dashAct('page',{page:5})">Radar</button>
          <button class="btn btn-cyan" onclick="dashAct('photo/skip')">Next Photo</button>
          <button class="btn btn-purple" onclick="dashAct('night_sleep',{})">Night Clock</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">Festival Theme &amp; 2027 Fireworks</div><span class="badge amber" id="wallCelState">Auto</span></div>
        <div class="btn-grid-3">
          <button class="btn btn-cyan" onclick="dashAct('celebration',{mode:'auto'})">&#10024; Auto Event</button>
          <button class="btn btn-amber" onclick="dashAct('celebration',{mode:'newyear'})">&#127878; 2027 Fireworks</button>
          <button class="btn btn-green" onclick="dashAct('celebration',{mode:'christmas'})">&#127876; Christmas</button>
          <button class="btn" onclick="dashAct('celebration',{mode:'diwali'})">&#129684; Diwali</button>
          <button class="btn" onclick="dashAct('celebration',{mode:'pongal'})">&#127806; Pongal</button>
          <button class="btn" onclick="dashAct('celebration',{mode:'tricolor'})">&#127470;&#127475; Tricolor</button>
          <button class="btn" onclick="dashAct('celebration',{mode:'eid'})">&#127769; Eid</button>
          <button class="btn" onclick="dashAct('celebration',{mode:'birthday'})">&#127874; Birthday</button>
          <button class="btn btn-red" onclick="dashAct('celebration',{mode:'off'})">Off</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">Brightness &amp; Color Theme</div><span class="badge" id="brVal">100%</span></div>
        <input type="range" id="brSlider" min="20" max="100" value="100" oninput="document.getElementById('brVal').textContent=this.value+'%'" onchange="dashAct('brightness',{level:Number(this.value)/100})" />
        <div class="btn-row" style="margin-top:10px;">
          <button class="btn" onclick="dashAct('theme',{theme:'auto'})">Auto</button>
          <button class="btn" onclick="dashAct('theme',{theme:'day'})">Day</button>
          <button class="btn" onclick="dashAct('theme',{theme:'evening'})">Evening</button>
          <button class="btn" onclick="dashAct('theme',{theme:'night'})">Night</button>
          <button class="btn" onclick="dashAct('theme',{theme:'oled'})">OLED</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">Wall Announcement &amp; Timer</div></div>
        <div class="in-row" style="margin-bottom:8px;">
          <input type="text" id="bannerTxt" placeholder="Show message on wall screen..." />
          <select id="bannerPrio" style="max-width:120px;">
            <option value="info">Blue</option>
            <option value="warn">Amber</option>
            <option value="urgent">Red</option>
          </select>
        </div>
        <div class="btn-row" style="margin-bottom:12px;">
          <button class="btn btn-cyan" onclick="sendBanner()">Send Banner</button>
          <button class="btn" onclick="dashAct('message/clear',{})">Clear Banner</button>
        </div>
        <div class="btn-row">
          <button class="btn" onclick="dashAct('timer',{seconds:300})">Timer 5m</button>
          <button class="btn" onclick="dashAct('timer',{seconds:600})">Timer 10m</button>
          <button class="btn" onclick="dashAct('timer',{seconds:900})">Timer 15m</button>
          <button class="btn" onclick="dashAct('timer',{seconds:1800})">Timer 30m</button>
          <button class="btn btn-red" onclick="dashAct('timer/cancel',{})">Cancel Timer</button>
        </div>
      </div>
    </section>

    <!-- ==================== 3. CINEMA TAB ==================== -->
    <section id="tab-cinema" class="tab-pane">
      <div class="card">
        <div class="card-hdr">
          <div class="card-title">Projector Now Playing</div>
          <span class="badge" id="cinConn">Standby</span>
        </div>
        <div style="font-size:1.05rem;font-weight:800;" id="cinTitle">Idle — launch a movie below</div>
        <div style="font-size:0.84rem;color:var(--cyan);margin-top:3px;" id="cinMeta">Open :8096 on your projector browser</div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">Playback &amp; 4K Clarity Remote</div></div>
        <div class="btn-grid-3" style="margin-bottom:8px;">
          <button class="btn btn-green" onclick="cinCmd('play')">&#9654; Play</button>
          <button class="btn btn-amber" onclick="cinCmd('pause')">&#9208; Pause</button>
          <button class="btn btn-red" onclick="cinCmd('stop')">&#9209; Stop</button>
        </div>
        <div class="btn-grid-4" style="margin-bottom:8px;">
          <button class="btn" onclick="cinCmd('seek',{delta:-30})">-30s</button>
          <button class="btn" onclick="cinCmd('seek',{delta:-15})">-15s</button>
          <button class="btn" onclick="cinCmd('seek',{delta:15})">+15s</button>
          <button class="btn" onclick="cinCmd('seek',{delta:60})">+1m</button>
          <button class="btn" onclick="cinCmd('volume',{delta:-0.1})">Vol -</button>
          <button class="btn" onclick="cinCmd('mute')">Mute</button>
          <button class="btn" onclick="cinCmd('volume',{delta:0.1})">Vol +</button>
          <button class="btn btn-cyan" onclick="cinCmd('audio_boost')">Boost</button>
        </div>
        <div class="btn-grid-3" style="margin-bottom:8px;">
          <button class="btn btn-cyan" onclick="cinCmd('pic_cycle')">&#10024; 4K Clarity</button>
          <button class="btn btn-purple" onclick="cinCmd('split_compare')">&#127763; Split A/B</button>
          <button class="btn" onclick="cinCmd('stats_hud')">&#128202; Stats HUD</button>
        </div>
        <div class="btn-grid-4">
          <button class="btn" onclick="cinCmd('sub_cycle')">Subtitles</button>
          <button class="btn" onclick="cinCmd('sub_size')">Sub Size</button>
          <button class="btn" onclick="cinCmd('sleep',{minutes:30})">Sleep 30m</button>
          <button class="btn" onclick="cinCmd('surprise')">Surprise</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr">
          <div class="card-title">Launch Movie on Projector</div>
          <a class="mini-btn" id="openCinFull" target="_blank">Open Full Theater</a>
        </div>
        <input type="text" id="movSearch" placeholder="Search your movies..." oninput="renderMovies()" style="width:100%;" />
        <div class="movie-list" id="movList"></div>
      </div>
    </section>

    <!-- ==================== 3B. WI-FI & BLUETOOTH CONNECT TAB ==================== -->
    <section id="tab-connect" class="tab-pane">
      <div class="card">
        <div class="card-hdr">
          <div class="card-title">Wi-Fi Manager (Wired Ethernet Stays Safe)</div>
          <span class="badge ok" id="wifiBadge">Checking...</span>
        </div>
        <div style="font-size:0.84rem;color:var(--muted);margin-bottom:10px;" id="wifiMeta">Detecting wireless card...</div>
        <div class="btn-grid-4" style="margin-bottom:10px;">
          <button class="btn btn-cyan" id="btnWifiScan" onclick="scanWifi()">Scan Wi-Fi</button>
          <button class="btn btn-green" onclick="toggleWifi(true)">Wi-Fi ON</button>
          <button class="btn" onclick="toggleWifi(false)">Wi-Fi OFF</button>
          <button class="btn btn-amber" onclick="disconnectWifi()">Disconnect</button>
        </div>

        <div id="wifiConnectBox" style="display:none;background:#080D18;border:1px solid var(--cyan);border-radius:12px;padding:11px;margin-bottom:10px;">
          <div style="font-size:0.86rem;font-weight:800;color:var(--cyan);margin-bottom:8px;" id="wifiTargetLbl">Connect to Wi-Fi</div>
          <div class="in-row">
            <input type="text" id="wifiSsidIn" placeholder="Network Name (SSID)" />
            <input type="password" id="wifiPassIn" placeholder="Wi-Fi Password (blank if open/saved)" style="flex:1;min-width:150px;background:#0D1424;border:1px solid var(--border);color:var(--text);border-radius:10px;padding:10px 12px;font-size:0.88rem;" />
            <button class="btn btn-green" onclick="submitWifiConnect()">Connect</button>
            <button class="btn" onclick="document.getElementById('wifiConnectBox').style.display='none'">Cancel</button>
          </div>
        </div>

        <div class="q-list" id="wifiNetList"><div style="font-size:0.82rem;color:var(--muted);">Tap "Scan Wi-Fi" to see nearby wireless networks.</div></div>
        <div style="margin-top:10px;" id="wifiSavedBox"></div>
      </div>

      <div class="card">
        <div class="card-hdr">
          <div class="card-title">Bluetooth Manager</div>
          <span class="badge ok" id="btBadge">Checking...</span>
        </div>
        <div style="font-size:0.84rem;color:var(--muted);margin-bottom:10px;" id="btMeta">Detecting Bluetooth adapter...</div>
        <div class="btn-grid-3" style="margin-bottom:10px;">
          <button class="btn btn-cyan" id="btnBtScan" onclick="scanBt()">Scan Devices (7s)</button>
          <button class="btn btn-green" onclick="toggleBt(true)">Bluetooth ON</button>
          <button class="btn" onclick="toggleBt(false)">Bluetooth OFF</button>
        </div>
        <div class="q-list" id="btDevList"><div style="font-size:0.82rem;color:var(--muted);">Tap "Scan Devices (7s)" while your Bluetooth device is in pairing mode.</div></div>
      </div>
    </section>

    <!-- ==================== 4. ADGUARD TAB ==================== -->
    <section id="tab-adguard" class="tab-pane">
      <div class="card">
        <div class="card-hdr">
          <div class="card-title">Strict Ad &amp; Redirect Blocker</div>
          <span class="badge ok" id="agState">--</span>
        </div>
        <div class="metrics-grid" style="margin-bottom:12px;">
          <div class="metric-box"><div class="k">Queries</div><div class="v" id="agTotal">--</div></div>
          <div class="metric-box"><div class="k">Blocked</div><div class="v" id="agBlocked">--</div></div>
          <div class="metric-box"><div class="k">Block Rate</div><div class="v" id="agPct">--</div></div>
          <div class="metric-box"><div class="k">Active Rules</div><div class="v" id="agRules">--</div></div>
        </div>
        <div class="btn-row">
          <button class="btn btn-green" onclick="agToggle(true)">Protection ON</button>
          <button class="btn btn-amber" onclick="agToggle(false)">Pause Protection</button>
          <a class="btn" id="openAgAdmin" target="_blank">Full AdGuard Admin</a>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">1-Tap Block or Allow Domain</div></div>
        <div class="in-row">
          <input type="text" id="agDomainIn" placeholder="Paste ad-redirect domain (e.g. spamredir.xyz)..." />
          <button class="btn btn-red" onclick="agDomainRule('block')">Block Forever</button>
          <button class="btn btn-green" onclick="agDomainRule('allow')">Allow Site</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">Recent Network DNS Queries</div><span class="badge">Live</span></div>
        <div class="q-list" id="agQueryList"></div>
      </div>
    </section>

    <!-- ==================== 5. AI GUARD TAB ==================== -->
    <section id="tab-health" class="tab-pane">
      <div class="card">
        <div class="card-hdr">
          <div class="card-title">Safe AI Auto-Healer (v3.1)</div>
          <span class="badge ok" id="healStatus">--</span>
        </div>
        <div style="font-size:0.84rem;color:var(--muted);margin-bottom:10px;" id="healMeta">Last Check: --</div>
        <div class="btn-row" style="margin-bottom:10px;">
          <button class="btn btn-cyan" onclick="runHealer(false)">Run Quick Check</button>
          <button class="btn btn-purple" onclick="runHealer(true)">&#129302; Run Free AI Audit (Gemini / Groq)</button>
        </div>
        <pre class="ai-box" id="aiOutputBox">Tap "Run Quick Check" or "Run Free AI Audit" to inspect your live server health right here.</pre>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">All Server Services</div><span class="badge">Safe Allowlist</span></div>
        <div class="svc-grid" id="svcGrid"></div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">Recent Auto-Heal History</div></div>
        <div id="healHistory" style="font-size:0.84rem;color:var(--muted);">No abnormalities recorded.</div>
      </div>
    </section>

    <!-- ==================== 6. TOOLS TAB ==================== -->
    <section id="tab-tools" class="tab-pane">
      <div class="card">
        <div class="card-hdr"><div class="card-title">Safe 1-Tap Maintenance</div></div>
        <div class="btn-grid-3">
          <button class="btn btn-cyan" onclick="runMaint('clear_caches')">Clear RAM Caches</button>
          <button class="btn btn-amber" onclick="runMaint('trim_logs')">Trim Logs &amp; APT</button>
          <button class="btn btn-purple" onclick="runMaint('refresh_posters')">Refresh Movie Posters</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">Access Addresses &amp; Install PWA</div></div>
        <div class="svc-grid">
          <div class="svc-item"><div class="svc-left"><span class="svc-name">Home LAN Hub</span></div><span class="badge ok" id="lanAddr">--</span></div>
          <div class="svc-item"><div class="svc-left"><span class="svc-name">Tailscale VPN IP</span></div><span class="badge ok" id="tsAddr">--</span></div>
          <div class="svc-item"><div class="svc-left"><span class="svc-name">Server Uptime</span></div><span class="badge" id="upAddr">--</span></div>
          <div class="svc-item"><div class="svc-left"><span class="svc-name">Hub Version</span></div><span class="badge">v__VERSION__</span></div>
        </div>
        <p style="font-size:0.82rem;color:var(--muted);margin-top:12px;line-height:1.5;">
          <b>Tip — Install as Phone App:</b> Open this page in Chrome on your phone &rarr; tap <b>&#8942; Menu</b> &rarr; <b>Add to Home screen</b> for a 1-tap <b>VickyHome</b> app icon!
        </p>
      </div>
    </section>
  </main>

  <div id="toast"></div>

<script>
  const host = window.location.hostname || "192.168.1.47";
  const proto = window.location.protocol || "http:";
  let toastT = null;
  let allMovies = [];
  let filteredMovies = [];
  let latestOverview = null;
  let wifiNetsCache = [];
  let wifiSavedCache = [];
  let btDevsCache = [];
  let agQueriesCache = [];
  let svcListCache = [];

  function setLinks() {
    document.getElementById("appCinema").href = proto + "//" + host + ":8096/";
    document.getElementById("openCinFull").href = proto + "//" + host + ":8096/";
    document.getElementById("appRemote").href = proto + "//" + host + ":8096/remote";
    document.getElementById("appFiles").href = proto + "//" + host + ":8080/";
    document.getElementById("appCopy").href = proto + "//" + host + ":3923/";
    document.getElementById("appAdg").href = proto + "//" + host + ":8081/";
    document.getElementById("openAgAdmin").href = proto + "//" + host + ":8081/";
    document.getElementById("appWall").href = proto + "//" + host + ":8765/";
    document.getElementById("appCockpit").href = "https://" + host + ":9090/";
    document.getElementById("lanAddr").textContent = window.location.origin;
  }
  setLinks();

  function esc(s) { return String(s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
  function fmtSec(sec) { sec = Math.max(0, Math.floor(sec || 0)); const m = Math.floor(sec/60), s = sec%60; return String(m).padStart(2,"0") + ":" + String(s).padStart(2,"0"); }
  function showToast(msg) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastT);
    toastT = setTimeout(() => el.classList.remove("show"), 2600);
  }

  function switchTab(name) {
    document.querySelectorAll(".tab-pane").forEach(p => p.classList.remove("active"));
    document.querySelectorAll(".nav-tab").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
    const pane = document.getElementById("tab-" + name);
    if (pane) pane.classList.add("active");
    if (name === "cinema" && !allMovies.length) loadMovies();
    if (name === "connect") { loadWifiStatus(); loadBtStatus(); }
  }

  // ---------- Wi-Fi & Bluetooth UI Helpers ----------
  async function loadWifiStatus() {
    try {
      const r = await fetch("/api/wifi/status");
      const w = await r.json();
      const b = document.getElementById("wifiBadge");
      if (!w.available) {
        b.textContent = "No Wi-Fi Card"; b.className = "badge red";
        document.getElementById("wifiMeta").textContent = "No wl*/wlan* interface found yet.";
      } else if (w.connected) {
        b.textContent = "Connected"; b.className = "badge ok";
        document.getElementById("wifiMeta").textContent = "SSID: " + w.ssid + " • Device: " + w.device + (w.ip ? (" • IP: " + w.ip) : "");
      } else {
        b.textContent = w.radio_on ? "Ready" : "OFF"; b.className = "badge " + (w.radio_on ? "amber" : "");
        document.getElementById("wifiMeta").textContent = "Device: " + w.device + " (" + w.state + ") • Wired Ethernet remains active";
      }
      const saved = w.saved || [];
      wifiSavedCache = saved;
      document.getElementById("wifiSavedBox").innerHTML = saved.length
        ? ('<div style="font-size:0.76rem;color:var(--muted);margin-bottom:5px;font-weight:700;">SAVED WI-FI NETWORKS</div><div class="btn-row">' +
          saved.map((s, i) => '<button class="mini-btn" onclick="quickConnectWifiIdx(' + i + ')">&#128246; ' + esc(s) + '</button>' +
            '<button class="mini-btn" style="color:#FCA5A5;" onclick="forgetWifiIdx(' + i + ')">&times;</button>').join("") + '</div>')
        : "";
    } catch (e) {}
  }

  function openWifiIdx(i) {
    const n = wifiNetsCache[i];
    if (n) openWifiPrompt(n.ssid, n.security);
  }
  function quickConnectWifiIdx(i) { if (wifiSavedCache[i]) quickConnectWifi(wifiSavedCache[i]); }
  function forgetWifiIdx(i) { if (wifiSavedCache[i]) forgetWifi(wifiSavedCache[i]); }

  async function scanWifi() {
    const btn = document.getElementById("btnWifiScan");
    btn.textContent = "Scanning...";
    try {
      const res = await apiPost("/api/wifi/scan", {});
      if (!res.ok) { showToast(res.error || "Wi-Fi scan failed"); return; }
      const nets = res.networks || [];
      wifiNetsCache = nets;
      document.getElementById("wifiNetList").innerHTML = nets.map((n, i) =>
        '<div class="q-item"><div class="q-dom ' + (n.in_use ? "" : "alw") + '">' +
        (n.in_use ? "&#9989; " : "&#128246; ") + '<b>' + esc(n.ssid) + '</b> <span style="color:var(--muted);font-size:0.74rem;">(' + n.signal + '% • ' + esc(n.security) + ')</span></div>' +
        (n.in_use
          ? '<span class="badge ok">Connected</span>'
          : '<button class="btn btn-cyan" style="padding:5px 10px;font-size:0.78rem;" onclick="openWifiIdx(' + i + ')">Connect</button>') +
        '</div>'
      ).join("") || '<div style="font-size:0.82rem;color:var(--muted);">No Wi-Fi networks found.</div>';
      loadWifiStatus();
      showToast("Found " + nets.length + " Wi-Fi networks");
    } catch (e) { showToast("Scan error"); }
    finally { btn.textContent = "Scan Wi-Fi"; }
  }

  function openWifiPrompt(ssid, sec) {
    document.getElementById("wifiTargetLbl").textContent = "Connect to: " + ssid + " (" + sec + ")";
    document.getElementById("wifiSsidIn").value = ssid;
    document.getElementById("wifiPassIn").value = "";
    document.getElementById("wifiConnectBox").style.display = "block";
    document.getElementById("wifiPassIn").focus();
  }

  async function quickConnectWifi(ssid) {
    showToast("Connecting to " + ssid + "...");
    const res = await apiPost("/api/wifi/connect", { ssid: ssid, password: "" });
    showToast(res.status || res.error || "Done");
    loadWifiStatus();
  }

  async function submitWifiConnect() {
    const ssid = (document.getElementById("wifiSsidIn").value || "").trim();
    const pwd = document.getElementById("wifiPassIn").value || "";
    if (!ssid) { showToast("Enter SSID"); return; }
    showToast("Connecting to " + ssid + "...");
    const res = await apiPost("/api/wifi/connect", { ssid: ssid, password: pwd });
    showToast(res.status || res.error || "Done");
    if (res.ok) document.getElementById("wifiConnectBox").style.display = "none";
    loadWifiStatus();
  }

  async function disconnectWifi() {
    const res = await apiPost("/api/wifi/disconnect", {});
    showToast(res.status || res.error || "Disconnected");
    loadWifiStatus();
  }

  async function toggleWifi(on) {
    const res = await apiPost("/api/wifi/toggle", { enabled: on });
    showToast(res.status || res.error || "Updated");
    setTimeout(loadWifiStatus, 700);
  }

  async function forgetWifi(name) {
    if (!confirm("Forget saved Wi-Fi '" + name + "'?")) return;
    const res = await apiPost("/api/wifi/forget", { name: name });
    showToast(res.status || res.error || "Done");
    loadWifiStatus();
  }

  function renderBtList(bt) {
    const b = document.getElementById("btBadge");
    if (!bt.available) {
      b.textContent = "Unavailable"; b.className = "badge red";
      document.getElementById("btMeta").textContent = "No Bluetooth adapter found.";
    } else {
      b.textContent = bt.powered ? "Powered ON" : "Powered OFF";
      b.className = "badge " + (bt.powered ? "ok" : "amber");
      document.getElementById("btMeta").textContent = "Adapter: " + (bt.adapter_mac || "hci0") + " • " + (bt.devices || []).length + " device(s)";
    }
    const devs = bt.devices || [];
    btDevsCache = devs;
    document.getElementById("btDevList").innerHTML = devs.map((d, i) =>
      '<div class="q-item"><div class="q-dom alw"><b>' + esc(d.name) + '</b> <span style="color:var(--muted);font-size:0.72rem;">' + esc(d.mac) +
      (d.connected ? ' • <span style="color:#86EFAC;">Connected</span>' : (d.paired ? ' • Paired' : '')) + '</span></div>' +
      '<div style="display:flex;gap:5px;">' +
      (d.connected
        ? '<button class="mini-btn" onclick="btActIdx(' + i + ',\'disconnect\')">Disconnect</button>'
        : '<button class="btn btn-green" style="padding:5px 10px;font-size:0.76rem;" onclick="btActIdx(' + i + ',\'connect\')">Connect</button>') +
      '<button class="mini-btn" style="color:#FCA5A5;" onclick="btActIdx(' + i + ',\'remove\')">Forget</button></div></div>'
    ).join("") || '<div style="font-size:0.82rem;color:var(--muted);">No Bluetooth devices discovered yet. Put your device in pairing mode & tap Scan.</div>';
  }
  function btActIdx(i, action) {
    const d = btDevsCache[i];
    if (d) btAct(d.mac, action);
  }

  async function loadBtStatus() {
    try {
      const r = await fetch("/api/bt/status");
      renderBtList(await r.json());
    } catch (e) {}
  }

  async function scanBt() {
    const btn = document.getElementById("btnBtScan");
    btn.textContent = "Scanning (7s)...";
    showToast("Scanning nearby Bluetooth devices for 7 seconds...");
    try {
      const bt = await apiPost("/api/bt/scan", {});
      renderBtList(bt);
      showToast("Found " + (bt.devices || []).length + " Bluetooth devices");
    } catch (e) { showToast("Bluetooth scan failed"); }
    finally { btn.textContent = "Scan Devices (7s)"; }
  }

  async function toggleBt(on) {
    const res = await apiPost("/api/bt/toggle", { enabled: on });
    showToast(res.status || res.error || "Updated");
    setTimeout(loadBtStatus, 800);
  }

  async function btAct(mac, action) {
    showToast(action.toUpperCase() + " " + mac + "...");
    const res = await apiPost("/api/bt/action", { mac: mac, action: action });
    showToast(res.status || res.error || "Done");
    setTimeout(loadBtStatus, 900);
  }

  async function apiPost(path, body) {
    const r = await fetch(path, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body || {})
    });
    return await r.json();
  }

  async function dashAct(endpoint, payload) {
    try {
      const res = await apiPost("/api/dash/action", { endpoint: endpoint, payload: payload || {} });
      showToast(res.status || res.error || "Wall updated");
      setTimeout(() => refreshAll(false), 600);
    } catch (e) { showToast("Wall Dashboard unreachable"); }
  }

  function sendBanner() {
    const txt = (document.getElementById("bannerTxt").value || "").trim();
    const prio = document.getElementById("bannerPrio").value;
    if (!txt) { showToast("Type a banner message first"); return; }
    dashAct("message", { text: txt, duration: 180, priority: prio });
    document.getElementById("bannerTxt").value = "";
  }

  async function cinCmd(action, payload) {
    try {
      const res = await apiPost("/api/cinema/cmd", { action: action, payload: payload || {} });
      showToast(res.status || res.error || ("Cinema: " + action));
      setTimeout(() => refreshAll(false), 600);
    } catch (e) { showToast("Cinema unreachable"); }
  }

  async function loadMovies() {
    try {
      const r = await fetch("/api/cinema/library");
      const d = await r.json();
      allMovies = (d.items || []).filter(m => !m.is_clip);
      renderMovies();
    } catch (e) {}
  }

  function renderMovies() {
    const q = (document.getElementById("movSearch").value || "").trim().toLowerCase();
    const list = allMovies.filter(m => !q || m.title.toLowerCase().includes(q));
    filteredMovies = list;
    const cinBase = proto + "//" + host + ":8096";
    document.getElementById("movList").innerHTML = list.map((m, i) =>
      '<div class="m-row"><img src="' + cinBase + '/thumb?path=' + encodeURIComponent(m.rel) + '" loading="lazy" />' +
      '<div class="m-info"><div class="m-t">' + esc(m.title) + '</div><div class="m-s">' + esc(m.cast || m.size_str) + '</div></div>' +
      '<button class="btn btn-green" style="padding:7px 11px;" onclick="launchMovieIdx(' + i + ')">&#9654;</button></div>'
    ).join("") || '<div class="m-s" style="padding:8px;">No movies found.</div>';
  }
  function launchMovieIdx(i) { const m = filteredMovies[i]; if (m) cinCmd("play_movie", { rel: m.rel }); }
  function agRuleIdx(i, mode) { const q = agQueriesCache[i]; if (q) agDomainRule(mode, q.domain); }
  function restartSvcIdx(i) { const s = svcListCache[i]; if (s) restartService(s.name); }

  async function agToggle(enabled) {
    try {
      const res = await apiPost("/api/adguard/protection", { enabled: enabled });
      showToast(res.status || res.error || "AdGuard updated");
      setTimeout(() => refreshAll(false), 600);
    } catch (e) { showToast("AdGuard error"); }
  }

  async function agDomainRule(mode, explicitDom) {
    const inp = document.getElementById("agDomainIn");
    const dom = explicitDom || (inp.value || "").trim();
    if (!dom) { showToast("Enter a domain first"); return; }
    try {
      const res = await apiPost("/api/adguard/rule", { domain: dom, mode: mode });
      showToast(res.status || res.error || "Rule updated");
      if (!explicitDom) inp.value = "";
      setTimeout(() => refreshAll(false), 1200);
    } catch (e) { showToast("Could not update AdGuard rule"); }
  }

  async function runHealer(forceAi) {
    const box = document.getElementById("aiOutputBox");
    box.textContent = forceAi ? "Contacting Free AI (Gemini / Groq) for live server diagnosis..." : "Running health check...";
    try {
      const res = await apiPost("/api/health/check", { force_ai: !!forceAi });
      box.textContent = res.output || res.error || "Done";
      showToast(forceAi ? "Free AI Audit complete" : "Health check complete");
      refreshAll(false);
    } catch (e) { box.textContent = "Health check failed."; }
  }

  async function restartService(name) {
    if (!confirm("Restart " + name + "?")) return;
    showToast("Restarting " + name + "...");
    try {
      const res = await apiPost("/api/service/restart", { service: name });
      showToast(res.status || res.error || "Done");
      setTimeout(() => refreshAll(false), 1200);
    } catch (e) { showToast("Restart failed"); }
  }

  async function runMaint(task) {
    showToast("Running " + task + "...");
    try {
      const res = await apiPost("/api/maintenance", { task: task });
      showToast(res.status || res.error || "Done");
      setTimeout(() => refreshAll(false), 800);
    } catch (e) { showToast("Maintenance failed"); }
  }

  function renderOverview(d) {
    latestOverview = d;
    const sys = d.system || {}, mem = sys.mem || {}, disk = sys.disk || {};
    const dash = d.dashboard || {}, cin = d.cinema || {}, ag = d.adguard || {}, heal = d.healer || {};

    document.getElementById("subHost").textContent = (sys.hostname || "vickyhome") + " • Up " + (sys.uptime || "--");
    const sp = document.getElementById("scorePill");
    sp.textContent = "Health " + d.score + "/100";
    sp.className = "score-pill" + (d.score < 70 ? " bad" : (d.score < 90 ? " warn" : ""));

    document.getElementById("mRam").textContent = (mem.avail_mb || 0) + " MB";
    document.getElementById("mSwap").textContent = "of " + (mem.total_mb || 0) + " MB • Swap " + (mem.swap_pct || 0) + "%";
    document.getElementById("mTemp").textContent = sys.temp_c != null ? (sys.temp_c + "°C") : "--";
    document.getElementById("mLoad").textContent = "5m Load " + (sys.load_5m != null ? sys.load_5m : "--");
    document.getElementById("mDisk").textContent = (disk.free_gb || 0) + " GB";
    document.getElementById("mDiskPct").textContent = (disk.used_pct || 0) + "% used";

    if (ag.online) {
      document.getElementById("mAds").textContent = Number(ag.blocked_queries || 0).toLocaleString();
      document.getElementById("mAdsPct").textContent = (ag.blocked_pct || 0) + "% blocked";
      document.getElementById("agTotal").textContent = Number(ag.total_queries || 0).toLocaleString();
      document.getElementById("agBlocked").textContent = Number(ag.blocked_queries || 0).toLocaleString();
      document.getElementById("agPct").textContent = (ag.blocked_pct || 0) + "%";
      document.getElementById("agRules").textContent = Number(ag.rules_count || 0).toLocaleString();
      const as = document.getElementById("agState");
      as.textContent = ag.protection_enabled ? "Strict ON" : "PAUSED";
      as.className = "badge " + (ag.protection_enabled ? "ok" : "amber");
      agQueriesCache = ag.recent_queries || [];
      document.getElementById("agQueryList").innerHTML = agQueriesCache.map((q, i) =>
        '<div class="q-item"><div class="q-dom ' + (q.blocked ? "blk" : "alw") + '">' +
        (q.blocked ? "&#128683; " : "&#9989; ") + esc(q.domain) + '</div>' +
        (q.blocked
          ? '<button class="mini-btn" onclick="agRuleIdx(' + i + ',\'allow\')">Allow</button>'
          : '<button class="mini-btn" onclick="agRuleIdx(' + i + ',\'block\')">Block</button>') +
        '</div>'
      ).join("") || '<div style="font-size:0.82rem;color:var(--muted);">No recent queries yet.</div>';
    } else {
      document.getElementById("mAds").textContent = "Offline";
      document.getElementById("agState").textContent = "Offline";
    }

    const activeCel = dash.active_celebration;
    const celTxt = activeCel ? ("Event: " + activeCel.toUpperCase()) : ("Theme: " + String(dash.theme || "auto").toUpperCase());
    document.getElementById("celBadge").textContent = celTxt;
    document.getElementById("wallCelState").textContent = "Mode: " + String(dash.celebration_mode || "auto").toUpperCase() + (activeCel ? (" (" + activeCel + ")") : "");
    document.getElementById("wallStatusBadge").textContent = dash.error ? "Offline" : (dash.paused ? "Paused" : "Playing");

    document.getElementById("svcSummary").textContent = d.services_active + "/" + d.services_total + " active";
    document.getElementById("qaCinema").textContent = cin.cinema_mode ? "Cinema Mode: ON" : "Cinema Mode: OFF";
    document.getElementById("cinConn").textContent = cin.connected ? "Projector Live" : "Standby";
    document.getElementById("cinConn").className = "badge " + (cin.connected ? "ok" : "");
    if (cin.title) {
      document.getElementById("cinTitle").textContent = cin.title + (cin.paused ? " [PAUSED]" : " [PLAYING]");
      document.getElementById("cinMeta").textContent = fmtSec(cin.position) + " / " + fmtSec(cin.duration) + " • Vol " + (cin.volume || 100) + "% • " + (cin.picture || "4K: Ultra");
    } else {
      document.getElementById("cinTitle").textContent = "Idle — launch a movie below";
      document.getElementById("cinMeta").textContent = cin.connected ? "Projector screen is ready" : "Open :8096 on your projector browser";
    }

    // AI Guard & Services
    document.getElementById("healStatus").textContent = String(heal.last_status || "unknown").toUpperCase();
    document.getElementById("healMeta").textContent = "Last Check: " + (heal.last_check || "--") + " • Brain: " + (heal.last_provider || "Local SRE");
    svcListCache = d.services || [];
    document.getElementById("svcGrid").innerHTML = svcListCache.map((s, i) =>
      '<div class="svc-item"><div class="svc-left"><span class="dot ' + (s.active ? "on" : "off") + '"></span>' +
      '<span class="svc-name">' + esc(s.name) + '</span></div>' +
      (s.can_restart ? '<button class="mini-btn" onclick="restartSvcIdx(' + i + ')">Restart</button>' : '<span class="badge ' + (s.active ? "ok" : "red") + '">' + esc(s.state) + '</span>') +
      '</div>'
    ).join("");
    const hist = heal.history || [];
    document.getElementById("healHistory").innerHTML = hist.length
      ? hist.map(h => '<div style="padding:6px 0;border-bottom:1px solid var(--border);"><b>' + esc(h.ts) + '</b> [' + esc(h.severity) + '] ' + esc(h.summary) + ' <span style="color:var(--cyan);">(' + esc(h.provider) + ')</span></div>').join("")
      : "No abnormalities recorded — server has stayed healthy!";

    document.getElementById("tsAddr").textContent = sys.tailscale_ip || "Not connected";
    document.getElementById("upAddr").textContent = sys.uptime || "--";
  }

  async function refreshAll(notify) {
    try {
      const r = await fetch("/api/overview");
      const d = await r.json();
      renderOverview(d);
      if (notify) showToast("Refreshed");
    } catch (e) {
      if (notify) showToast("Connection error");
    }
  }

  refreshAll(false);
  setInterval(() => refreshAll(false), 8000);
</script>
</body>
</html>
"""


class _ThreadingHubServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_hub_handler(backend):
    lan_only = str(backend.cfg.get("LAN_ONLY", "1")) == "1"

    class HubHandler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(45.0)
            super().setup()

        def log_message(self, format, *args):
            pass

        def _check_access(self):
            if not lan_only:
                return True
            ip = self.client_address[0] if self.client_address else ""
            if is_private_client_ip(ip):
                return True
            self._send_json({"error": "Access restricted to Home LAN & Tailscale"}, status=403)
            return False

        def _send_bytes(self, raw, ctype, status=200, cache="no-store"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, obj, status=200):
            self._send_bytes(json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", status=status)

        def do_GET(self):
            if not self._check_access():
                return
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                html = HUB_HTML.replace("__VERSION__", HUB_VERSION).encode("utf-8")
                self._send_bytes(html, "text/html; charset=utf-8")
                return
            if path == "/manifest.json":
                self._send_bytes(MANIFEST_JSON.encode("utf-8"), "application/manifest+json; charset=utf-8", cache="public, max-age=3600")
                return
            if path == "/icon.svg":
                self._send_bytes(ICON_SVG.encode("utf-8"), "image/svg+xml", cache="public, max-age=86400")
                return
            if path == "/api/health":
                self._send_json({"service": "vickyhome-hub", "version": HUB_VERSION, "ok": True})
                return
            if path == "/api/overview":
                self._send_json(backend.get_overview())
                return
            if path == "/api/cinema/library":
                self._send_json(backend.cinema_library())
                return
            if path == "/api/wifi/status":
                self._send_json(backend.wifi_status())
                return
            if path == "/api/bt/status":
                self._send_json(backend.bt_status())
                return
            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self):
            if not self._check_access():
                return
            path = urllib.parse.urlparse(self.path).path
            clen = min(65536, max(0, int(self.headers.get("Content-Length", 0))))
            raw = self.rfile.read(clen) if clen else b""
            data = {}
            if raw:
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    data = {}

            if path == "/api/dash/action":
                res, err = backend.dash_action(data.get("endpoint", ""), data.get("payload") or {})
                self._send_json(res if res is not None else {"error": err}, status=200 if res is not None else 502)
                return
            if path == "/api/cinema/cmd":
                res, err = backend.cinema_cmd(data.get("action", ""), data.get("payload") or {})
                self._send_json(res if res is not None else {"error": err}, status=200 if res is not None else 502)
                return
            if path == "/api/adguard/protection":
                res, err = backend.adguard_toggle_protection(bool(data.get("enabled", True)))
                self._send_json(res if res is not None else {"error": err}, status=200 if res is not None else 502)
                return
            if path == "/api/adguard/rule":
                res, err = backend.adguard_set_domain_rule(data.get("domain", ""), data.get("mode", "block"))
                self._send_json(res if res is not None else {"error": err}, status=200 if res is not None else 400)
                return
            if path == "/api/health/check":
                self._send_json(backend.run_healer_check(force_ai=bool(data.get("force_ai", False))))
                return
            if path == "/api/service/restart":
                ok, msg = backend.restart_allowlisted_service(data.get("service", ""))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 403)
                return
            if path == "/api/maintenance":
                ok, msg = backend.run_safe_maintenance(data.get("task", ""))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/wifi/scan":
                self._send_json(backend.wifi_scan())
                return
            if path == "/api/wifi/connect":
                ok, msg = backend.wifi_connect(data.get("ssid", ""), data.get("password", ""))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/wifi/disconnect":
                ok, msg = backend.wifi_disconnect()
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/wifi/toggle":
                ok, msg = backend.wifi_toggle(bool(data.get("enabled", True)))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/wifi/forget":
                ok, msg = backend.wifi_forget(data.get("name", ""))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/bt/toggle":
                ok, msg = backend.bt_toggle(bool(data.get("enabled", True)))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/bt/scan":
                self._send_json(backend.bt_scan())
                return
            if path == "/api/bt/action":
                ok, msg = backend.bt_action(data.get("mac", ""), data.get("action", ""))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            self._send_json({"error": "Not found"}, status=404)

    return HubHandler


def main():
    cfg = load_conf()
    host = cfg.get("HOST", "0.0.0.0")
    port = int(cfg.get("PORT", "80"))
    backend = HubBackend(cfg)
    handler_cls = make_hub_handler(backend)
    try:
        server = _ThreadingHubServer((host, port), handler_cls)
    except OSError:
        port = 8888
        server = _ThreadingHubServer((host, port), handler_cls)

    def _shutdown(_sig, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sn in ("SIGTERM", "SIGINT"):
        sv = getattr(signal, sn, None)
        if sv is not None:
            try:
                signal.signal(sv, _shutdown)
            except Exception:
                pass

    print(f"VickyHome Hub v{HUB_VERSION} listening on http://{host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
