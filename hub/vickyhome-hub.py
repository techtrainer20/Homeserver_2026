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

HUB_VERSION = "5.0"

import base64
import datetime
import ipaddress
import json
import os
import pwd
import re
import shlex
import shutil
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
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer

# Prefer IPv4 for outbound HTTPS (tailscale0 advertises IPv6 even when ISP IPv6 is unreachable)
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_first_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    res = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
    v4 = [r for r in res if r[0] == socket.AF_INET]
    return v4 if v4 else res


socket.getaddrinfo = _ipv4_first_getaddrinfo

CONF_PATH = "/etc/vickyhome-hub.conf"
DASH_CONF_PATH = "/home/vicky/dashboard_config.json"
EVENTS_PATH = "/home/vicky/dashboard_events.json"
HEALER_CONF_PATH = "/etc/vickyhome-ai-healer.conf"
TGBOT_CONF_PATH = "/etc/vickyhome-tgbot.conf"
PRESENCE_PATH = "/etc/vickyhome-presence.json"
PRESENCE_SETTINGS_PATH = "/etc/vickyhome-presence-settings.json"
HEALER_BIN = "/usr/local/bin/vickyhome-ai-healer.py"
HEALER_STATE = "/var/lib/vickyhome-ai-healer/state.json"
UPDATE_LOG_PATH = "/var/log/vickyhome-update.log"
UPDATE_STATE_PATH = "/var/log/vickyhome-update.state.json"

ALLOWED_RESTART_SERVICES = (
    "AdGuardHome",
    "tailscaled",
    "filebrowser",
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
    "SEC_API_URL": "http://127.0.0.1:8766",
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


def sanitize_ip(raw):
    s = (raw or "").strip()
    try:
        ipaddress.IPv4Address(s)
        return s
    except ValueError:
        return ""


def read_arp_table(arp_path="/proc/net/arp"):
    """Instant kernel ARP reader (<0.1ms, zero subprocess) returning active LAN devices."""
    devices = []
    try:
        with open(arp_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[1:]
        for line in lines:
            parts = line.split()
            if len(parts) < 6:
                continue
            ip, flags, mac, dev = parts[0], parts[2], parts[3].upper(), parts[5]
            if mac in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF") or not sanitize_mac(mac):
                continue
            reachable = (flags != "0x0")
            devices.append({"ip": ip, "mac": mac, "dev": dev, "reachable": reachable})
    except Exception:
        pass
    return devices


def read_ip_neigh_states():
    """Read Linux neighbor states (REACHABLE/STALE/DELAY/PROBE/FAILED/INCOMPLETE)."""
    by_ip = {}
    rc, out, _ = run_cmd(["ip", "-4", "neigh", "show"], timeout=3)
    if rc != 0 or not out:
        return by_ip
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        ip = sanitize_ip(parts[0])
        if not ip:
            continue
        dev = ""
        mac = ""
        if "dev" in parts:
            idx = parts.index("dev")
            if idx + 1 < len(parts):
                dev = parts[idx + 1]
        if "lladdr" in parts:
            idx = parts.index("lladdr")
            if idx + 1 < len(parts):
                mac = sanitize_mac(parts[idx + 1])
        state = parts[-1].upper()
        by_ip[ip] = {"ip": ip, "mac": mac, "dev": dev, "state": state}
    return by_ip


def run_cmd(cmd, timeout=8):
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


class HubBackend:
    def __init__(
        self,
        cfg,
        dash_conf_path=DASH_CONF_PATH,
        healer_bin=HEALER_BIN,
        healer_state=HEALER_STATE,
        presence_path=PRESENCE_PATH,
        presence_settings_path=PRESENCE_SETTINGS_PATH,
        events_path=EVENTS_PATH,
        healer_conf_path=HEALER_CONF_PATH,
        tgbot_conf_path=TGBOT_CONF_PATH,
        repo_dir=None,
        update_log_path=UPDATE_LOG_PATH,
        update_state_path=UPDATE_STATE_PATH,
    ):
        self.cfg = dict(cfg)
        self.dash_conf_path = dash_conf_path
        self.healer_bin = healer_bin
        self.healer_state = healer_state
        self.presence_path = presence_path
        self.presence_settings_path = presence_settings_path
        self.events_path = events_path
        self.healer_conf_path = healer_conf_path
        self.tgbot_conf_path = tgbot_conf_path
        self.repo_dir_override = repo_dir
        self.update_log_path = update_log_path
        self.update_state_path = update_state_path
        self._update_lock = threading.Lock()
        self.dash_url = self.cfg.get("DASH_URL", "http://127.0.0.1:8765").rstrip("/")
        self.cinema_url = self.cfg.get("CINEMA_URL", "http://127.0.0.1:8096").rstrip("/")
        self.adguard_url = self.cfg.get("ADGUARD_URL", "http://127.0.0.1:8081").rstrip("/")
        self.sec_api_url = self.cfg.get("SEC_API_URL", "http://127.0.0.1:8766").rstrip("/")
        self._anchor_lock = threading.Lock()
        self._anchor_cache = None
        self._presence_lock = threading.Lock()
        self._presence_runtime = {}  # id -> {home, last_seen, arrived_at, away_since, confirmed_away, ip}
        self._presence_events = []
        self._presence_stop = threading.Event()
        self._presence_all_away = None
        self._pending_sec_action = None
        self._sec_last_auto_msg = ""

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

    # ---------- Safe 1-Click Server Update (preserves /etc secrets & ~/dashboard_config.json) ----------
    def find_repo_dir(self):
        cands = []
        for raw in (
            self.repo_dir_override,
            self.cfg.get("REPO_DIR"),
            "/home/vicky/Homeserver_2026",
            "/home/vicky/homeserver_2026",
            "/home/vicky/vickyhome-cinema",
            "/opt/Homeserver_2026",
            "/opt/homeserver_2026",
            "/root/Homeserver_2026",
            "/root/homeserver_2026",
        ):
            p = str(raw or "").strip()
            if p and p not in cands:
                cands.append(p)
        for p in cands:
            if os.path.isdir(os.path.join(p, ".git")) and os.path.isfile(os.path.join(p, "scripts", "update.sh")):
                return p
        return ""

    def _is_update_running(self):
        rc, st, _ = run_cmd(["systemctl", "is-active", "vickyhome-web-update.service"], timeout=2)
        if rc == 0 and st in ("active", "activating"):
            return True
        rc_p, out_p, _ = run_cmd(["pgrep", "-fa", "scripts/update.sh"], timeout=2)
        if rc_p == 0 and out_p:
            for line in out_p.splitlines():
                if "test_v30" in line or "bash -n" in line or "pgrep" in line:
                    continue
                if line.strip():
                    return True
        return False

    def _read_update_log(self, max_lines=45):
        try:
            if self.update_log_path and os.path.isfile(self.update_log_path):
                with open(self.update_log_path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
                return "\n".join(lines[-max_lines:])
        except Exception:
            pass
        return ""

    def _git_base_cmd(self, repo):
        try:
            st = os.stat(repo)
            if os.geteuid() == 0 and st.st_uid != 0 and shutil.which("runuser"):
                owner = pwd.getpwuid(st.st_uid).pw_name
                if owner and owner != "root":
                    return ["runuser", "-u", owner, "--", "git", "-C", repo]
        except Exception:
            pass
        return ["git", "-c", f"safe.directory={repo}", "-C", repo]

    def _run_git(self, repo, args, timeout=6):
        cmd = self._git_base_cmd(repo) + list(args)
        rc, out, err = run_cmd(cmd, timeout=timeout)
        if rc != 0 and "dubious ownership" in (err or "").lower():
            run_cmd(["git", "config", "--global", "--add", "safe.directory", repo], timeout=4)
            rc, out, err = run_cmd(["git", "-C", repo] + list(args), timeout=timeout)
        return rc, out, err

    def _load_update_state(self):
        try:
            if self.update_state_path and os.path.isfile(self.update_state_path):
                with open(self.update_state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save_update_state(self, state):
        try:
            if not self.update_state_path:
                return False
            parent = os.path.dirname(self.update_state_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self.update_state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp, self.update_state_path)
            return True
        except Exception:
            return False

    def ack_update_notice(self):
        st = self._load_update_state()
        st["pending_ack"] = False
        self._save_update_state(st)
        return True

    def _parse_update_progress(self, log_tail, running):
        txt = log_tail or ""
        if "Update complete!" in txt:
            return {"pct": 100, "step": 5, "label": "Update complete! All services running.", "error": ""}
        if "[5/5]" in txt:
            prog = {"pct": 90, "step": 5, "label": "Restarting VickyHome services...", "error": ""}
        elif "[4/5]" in txt:
            prog = {"pct": 76, "step": 4, "label": "Installing updated services...", "error": ""}
        elif "[3/5]" in txt:
            prog = {"pct": 58, "step": 3, "label": "Backing up settings & old version...", "error": ""}
        elif "[2/5]" in txt:
            prog = {"pct": 38, "step": 2, "label": "Checking code syntax & safety...", "error": ""}
        elif "[1/5]" in txt or "Starting safe update" in txt:
            prog = {"pct": 18, "step": 1, "label": "Downloading latest update from GitHub...", "error": ""}
        else:
            prog = {"pct": 10 if running else 0, "step": 0, "label": "Preparing update..." if running else "", "error": ""}

        if not running and txt and "Update complete!" not in txt:
            for line in reversed(txt.splitlines()):
                low = line.lower()
                if any(k in low for k in ("fatal:", "error:", "syntaxerror", "failed", "aborted")):
                    prog["error"] = line.strip()[:140]
                    break
        return prog

    def _read_feature_list(self, repo, rev_spec, limit=6):
        rc, out, _ = self._run_git(
            repo, ["log", "--no-merges", f"-n{int(limit)}", "--format=%s", rev_spec], timeout=4
        )
        if rc != 0 or not out:
            rc, out, _ = self._run_git(
                repo, ["log", f"-n{int(limit)}", "--format=%s", rev_spec], timeout=4
            )
        feats = []
        if rc == 0 and out:
            for line in out.splitlines():
                s = line.strip()
                if not s:
                    continue
                if s.lower().startswith("merge pull request"):
                    continue
                if s not in feats:
                    feats.append(s)
        return feats[:limit]

    def get_update_status(self, fetch=False):
        repo = self.find_repo_dir()
        running = self._is_update_running()
        log_tail = self._read_update_log()
        progress = self._parse_update_progress(log_tail, running)
        if not repo:
            return {
                "ok": False,
                "repo_found": False,
                "running": running,
                "update_available": False,
                "behind": 0,
                "progress": progress,
                "pending_features": [],
                "installed_features": [],
                "recent_features": [],
                "just_updated": False,
                "log_tail": log_tail,
                "error": "Cloned repo not found (expected ~/Homeserver_2026 or REPO_DIR in /etc/vickyhome-hub.conf)",
            }

        fetch_err = ""
        if fetch:
            rc_f, _, err_f = self._run_git(repo, ["fetch", "origin", "--quiet"], timeout=18)
            if rc_f != 0:
                fetch_err = err_f or "Could not reach GitHub"

        _, branch, _ = self._run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=4)
        branch = branch or "main"
        _, local_sha, _ = self._run_git(repo, ["rev-parse", "--short", "HEAD"], timeout=4)
        _, local_msg, _ = self._run_git(repo, ["log", "-1", "--format=%s"], timeout=4)

        rc_u, upstream, _ = self._run_git(repo, ["rev-parse", "--abbrev-ref", "@{u}"], timeout=4)
        if rc_u != 0 or not upstream:
            upstream = f"origin/{branch}"

        behind = 0
        rc_c, cnt_out, _ = self._run_git(repo, ["rev-list", "--count", f"HEAD..{upstream}"], timeout=4)
        if rc_c == 0 and cnt_out.isdigit():
            behind = int(cnt_out)

        _, remote_sha, _ = self._run_git(repo, ["rev-parse", "--short", upstream], timeout=4)
        _, remote_msg, _ = self._run_git(repo, ["log", "-1", "--format=%s", upstream], timeout=4)

        pending_features = self._read_feature_list(repo, f"HEAD..{upstream}", limit=6) if behind > 0 else []
        recent_features = self._read_feature_list(repo, "HEAD", limit=5)

        st = self._load_update_state()
        just_updated = False
        installed_features = []
        if st.get("pending_ack") and not running and progress.get("pct") == 100:
            just_updated = True
            pre_sha = str(st.get("pre_sha") or "").strip()
            if pre_sha and local_sha and pre_sha != local_sha:
                installed_features = self._read_feature_list(repo, f"{pre_sha}..HEAD", limit=6)
            if not installed_features:
                installed_features = recent_features[:4]

        return {
            "ok": not bool(fetch_err),
            "repo_found": True,
            "repo_dir": repo,
            "branch": branch,
            "local_sha": local_sha or "--",
            "local_msg": local_msg or "",
            "remote_sha": remote_sha or local_sha or "--",
            "remote_msg": remote_msg or local_msg or "",
            "behind": behind,
            "update_available": behind > 0,
            "running": running,
            "progress": progress,
            "pending_features": pending_features,
            "installed_features": installed_features,
            "recent_features": recent_features,
            "just_updated": just_updated,
            "fetch_error": fetch_err,
            "log_tail": log_tail,
        }

    def start_server_update(self):
        with self._update_lock:
            repo = self.find_repo_dir()
            if not repo:
                return False, "Cloned repo not found (set REPO_DIR in /etc/vickyhome-hub.conf)"
            if self._is_update_running():
                return False, "Update already running in background"

            upd_script = os.path.join(repo, "scripts", "update.sh")
            rc_chk, _, err_chk = run_cmd(["bash", "-n", upd_script], timeout=5)
            if rc_chk != 0:
                return False, f"Update script syntax check failed: {err_chk}"

            _, pre_sha, _ = self._run_git(repo, ["rev-parse", "--short", "HEAD"], timeout=4)
            self._save_update_state({
                "pre_sha": pre_sha or "",
                "pending_ack": True,
                "started_at": int(time.time()),
            })

            try:
                log_dir = os.path.dirname(self.update_log_path)
                if log_dir:
                    os.makedirs(log_dir, exist_ok=True)
                with open(self.update_log_path, "w", encoding="utf-8") as lf:
                    lf.write(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Starting safe update from {repo}...\n")
            except Exception:
                pass

            shell_cmd = f"bash {shlex.quote(upd_script)} >> {shlex.quote(self.update_log_path)} 2>&1"
            if shutil.which("systemd-run"):
                rc, _, err = run_cmd(
                    [
                        "systemd-run",
                        "--unit=vickyhome-web-update",
                        "--collect",
                        "--property=Type=oneshot",
                        "/bin/bash",
                        "-c",
                        shell_cmd,
                    ],
                    timeout=8,
                )
                if rc == 0:
                    return True, "Safe update started! Configs backed up, syntax checked & services restarting..."
                return False, f"Failed to launch updater: {err}"

            try:
                subprocess.Popen(
                    ["/bin/bash", "-c", shell_cmd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True, "Safe update started in background!"
            except Exception as e:
                return False, f"Failed to launch updater: {e}"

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

    # ---------- AI Morning Anchor (v5.0 - Free Groq/Gemini + Offline Fallback) ----------
    def _load_ai_keys(self):
        keys = {}
        for p in (self.tgbot_conf_path, self.healer_conf_path):
            kv = parse_kv_file(p)
            for k in ("GEMINI_API_KEY", "GEMINI_MODEL", "GROQ_API_KEY", "GROQ_MODEL", "OPENROUTER_API_KEY", "OPENROUTER_MODEL"):
                if kv.get(k):
                    keys[k] = kv[k]
        return keys

    def _fetch_top_headlines(self, limit=4):
        feeds = [
            ("World", "https://feeds.bbci.co.uk/news/world/rss.xml"),
            ("India", "https://timesofindia.indiatimes.com/rssfeedstopstories.cms"),
        ]
        out = []
        seen = set()
        for src, url in feeds:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": f"VickyHome-Hub/{HUB_VERSION}"})
                with urllib.request.urlopen(req, timeout=4) as r:
                    raw = r.read(160000)
                root = ET.fromstring(raw)
                for item in root.findall(".//item")[:4]:
                    t = (item.findtext("title") or "").strip()
                    if t and t.lower() not in seen:
                        seen.add(t.lower())
                        out.append(f"[{src}] {t[:115]}")
                        if len(out) >= limit:
                            return out
            except Exception:
                pass
        return out

    def _upcoming_events(self, limit=3):
        today = datetime.date.today()
        found = []
        try:
            if os.path.isfile(self.events_path):
                with open(self.events_path, "r", encoding="utf-8") as ef:
                    data = json.load(ef)
                evs = data.get("events", data) if isinstance(data, dict) else data
                for ev in (evs or []):
                    d_str = str(ev.get("date", "")).strip()
                    title = str(ev.get("title", "")).strip()
                    if not d_str or not title:
                        continue
                    try:
                        dt = datetime.datetime.strptime(d_str[:10], "%Y-%m-%d").date()
                        diff = (dt - today).days
                        if 0 <= diff <= 30:
                            when = "TODAY" if diff == 0 else ("Tomorrow" if diff == 1 else f"in {diff} days")
                            found.append((diff, f"{title} ({when})"))
                    except Exception:
                        pass
        except Exception:
            pass
        found.sort(key=lambda x: x[0])
        return [x[1] for x in found[:limit]]

    def _fetch_anchor_weather(self, dash_data):
        w = dash_data.get("weather") if isinstance(dash_data, dict) else None
        if isinstance(w, dict) and w.get("temp"):
            return f"{w.get('temp')} ({w.get('cond', w.get('condition', 'Clear'))})"
        try:
            url = "https://api.open-meteo.com/v1/forecast?latitude=10.9601&longitude=78.0766&current=temperature_2m,relative_humidity_2m&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&timezone=Asia%2FKolkata&forecast_days=1"
            with urllib.request.urlopen(url, timeout=4) as r:
                d = json.loads(r.read().decode("utf-8"))
            cur = d.get("current", {})
            day = d.get("daily", {})
            t = cur.get("temperature_2m", "--")
            hi = (day.get("temperature_2m_max") or ["--"])[0]
            lo = (day.get("temperature_2m_min") or ["--"])[0]
            rain = (day.get("precipitation_probability_max") or [0])[0]
            return f"{t}°C (High {hi}°C / Low {lo}°C, Rain chance {rain}%)"
        except Exception:
            return "Weather unavailable offline"

    def _call_anchor_ai(self, prompt, keys):
        # 1. Try Groq Free first (ultra-fast for interactive voice briefing)
        if keys.get("GROQ_API_KEY"):
            g_models = [keys.get("GROQ_MODEL", "openai/gpt-oss-20b")]
            for fb in ("openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"):
                if fb not in g_models:
                    g_models.append(fb)
            for mdl in g_models:
                try:
                    payload = {
                        "model": mdl,
                        "temperature": 0.5,
                        "max_tokens": 260,
                        "messages": [
                            {"role": "system", "content": "You are a warm, crisp home-server news & weather anchor. Write plain spoken English with no markdown symbols, hashtags, or emojis."},
                            {"role": "user", "content": prompt},
                        ],
                    }
                    req = urllib.request.Request(
                        "https://api.groq.com/openai/v1/chat/completions",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": "Bearer " + keys["GROQ_API_KEY"],
                            "User-Agent": f"VickyHome-Hub/{HUB_VERSION}",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=14) as r:
                        data = json.loads(r.read().decode("utf-8", "replace"))
                    txt = (data["choices"][0]["message"]["content"] or "").strip()
                    if len(txt) >= 30:
                        return txt, f"Groq Free ({mdl})"
                except Exception:
                    pass

        # 2. Try Google Gemini Free
        if keys.get("GEMINI_API_KEY"):
            for mdl in (keys.get("GEMINI_MODEL", "gemini-2.5-flash"), "gemini-flash-lite-latest", "gemini-2.0-flash"):
                try:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(mdl)}:generateContent?key={urllib.parse.quote(keys['GEMINI_API_KEY'])}"
                    payload = {
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.5, "maxOutputTokens": 260},
                    }
                    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
                    with urllib.request.urlopen(req, timeout=14) as r:
                        data = json.loads(r.read().decode("utf-8", "replace"))
                    txt = (data["candidates"][0]["content"]["parts"][0]["text"] or "").strip()
                    if len(txt) >= 30:
                        return txt, f"Gemini Free ({mdl})"
                except Exception:
                    pass

        # 3. Try OpenRouter Free
        if keys.get("OPENROUTER_API_KEY"):
            try:
                mdl = keys.get("OPENROUTER_MODEL", "openrouter/free")
                payload = {
                    "model": mdl,
                    "temperature": 0.5,
                    "max_tokens": 260,
                    "messages": [{"role": "user", "content": prompt}],
                }
                req = urllib.request.Request(
                    "https://openrouter.ai/api/v1/chat/completions",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer " + keys["OPENROUTER_API_KEY"]},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=14) as r:
                    data = json.loads(r.read().decode("utf-8", "replace"))
                txt = (data["choices"][0]["message"]["content"] or "").strip()
                if len(txt) >= 30:
                    return txt, f"OpenRouter ({mdl})"
            except Exception:
                pass
        return None, ""

    def generate_morning_briefing(self, force=False):
        with self._anchor_lock:
            if not force and self._anchor_cache and (time.time() - self._anchor_cache.get("ts", 0)) < 1800:
                return self._anchor_cache

        now = datetime.datetime.now()
        hr = now.hour
        greet = "Good morning" if hr < 12 else ("Good afternoon" if hr < 17 else "Good evening")
        dash = self.dash_status()
        sys_m = self.get_system_metrics()
        ag = self.adguard_summary()
        weather = self._fetch_anchor_weather(dash)
        events = self._upcoming_events(3)
        headlines = self._fetch_top_headlines(4)

        ev_str = ", ".join(events) if events else "No special calendar events today"
        hd_str = " | ".join(headlines[:3]) if headlines else "Headlines unavailable offline"
        ads_str = f"{ag.get('blocked_queries', 0)} ads blocked ({ag.get('blocked_pct', 0)}%)" if ag.get("online") else "AdGuard running"
        srv_str = f"{sys_m['mem']['avail_mb']} MB RAM free, CPU {sys_m['temp_c']}°C, {sys_m['disk']['free_gb']} GB disk free"

        prompt = (
            f"Write a friendly, natural 45-second spoken home briefing (90 to 120 words, plain text, no bullet points or markdown) "
            f"starting with '{greet}, Vicky!'. Today is {now.strftime('%A, %d %B %Y')}.\n"
            f"- Local Thalavapalayam weather: {weather}\n"
            f"- Upcoming events: {ev_str}\n"
            f"- Top headlines: {hd_str}\n"
            f"- Home server status: {srv_str}, {ads_str}.\n"
            f"End with one short upbeat sign-off line."
        )

        keys = self._load_ai_keys()
        speech, provider = self._call_anchor_ai(prompt, keys)
        if not speech:
            provider = "Local Anchor Fallback"
            speech = (
                f"{greet}, Vicky! Today is {now.strftime('%A, %d %B %Y')}. "
                f"In Thalavapalayam, current weather is {weather}. "
                f"Coming up on your calendar: {ev_str}. "
                f"Top news highlights: {hd_str}. "
                f"Your home server is running smoothly with {srv_str} and {ads_str}. "
                f"Have a wonderful day ahead!"
            )
        speech = re.sub(r"[*_#`]+", "", speech).strip()

        res = {
            "ok": True,
            "ts": int(time.time()),
            "generated_at": now.strftime("%I:%M %p, %d %b"),
            "greeting": f"{greet}, Vicky!",
            "provider": provider,
            "speech_text": speech,
            "weather": weather,
            "events": events,
            "headlines": headlines,
            "server": f"{srv_str} • {ads_str}",
        }
        with self._anchor_lock:
            self._anchor_cache = res
        return res

    # ---------- "Who's Home" Smart Arrival Board & Auto-Security (v5.0) ----------
    def _load_presence_roster(self):
        try:
            if os.path.isfile(self.presence_path):
                with open(self.presence_path, "r", encoding="utf-8") as pf:
                    data = json.load(pf)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
        return []

    def _save_presence_roster(self, roster):
        try:
            parent = os.path.dirname(self.presence_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self.presence_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(roster, f, indent=2)
            os.replace(tmp, self.presence_path)
            return True
        except Exception:
            return False

    def _load_presence_settings(self):
        sett = {
            "auto_arm_away": True,
            "auto_disarm_home": True,
            "away_grace_sec": 180,
        }
        try:
            if self.presence_settings_path and os.path.isfile(self.presence_settings_path):
                with open(self.presence_settings_path, "r", encoding="utf-8") as sf:
                    raw = json.load(sf)
                if isinstance(raw, dict):
                    if "auto_arm_away" in raw:
                        sett["auto_arm_away"] = bool(raw["auto_arm_away"])
                    if "auto_disarm_home" in raw:
                        sett["auto_disarm_home"] = bool(raw["auto_disarm_home"])
                    if "away_grace_sec" in raw:
                        sett["away_grace_sec"] = max(30, min(1800, int(raw["away_grace_sec"] or 180)))
        except Exception:
            pass
        return sett

    def _save_presence_settings(self, sett):
        try:
            if not self.presence_settings_path:
                return False
            parent = os.path.dirname(self.presence_settings_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self.presence_settings_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(sett, f, indent=2)
            os.replace(tmp, self.presence_settings_path)
            return True
        except Exception:
            return False

    def _sec_api_token(self):
        kv = parse_kv_file(self.tgbot_conf_path)
        tok = (kv.get("SEC_API_TOKEN") or kv.get("DASH_TOKEN") or "").strip()
        if tok:
            return tok
        return self._dash_token()

    def _sec_api_call(self, method, path, payload=None, timeout=6):
        url = f"{self.sec_api_url}{path}"
        hdrs = {"Content-Type": "application/json", "Connection": "close"}
        tok = self._sec_api_token()
        if tok:
            hdrs["X-Sec-Token"] = tok
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace").strip()
                return (json.loads(raw) if raw else {"ok": True}), 200, None
        except urllib.error.HTTPError as e:
            raw = ""
            try:
                raw = e.read().decode("utf-8", "replace").strip()
            except Exception:
                pass
            if raw:
                try:
                    data = json.loads(raw)
                    return data, e.code, data.get("status") or data.get("error") or f"HTTP {e.code}"
                except Exception:
                    pass
            return None, e.code, f"HTTP {e.code}"
        except Exception as e:
            return None, 0, str(e)[:120]

    def security_status(self):
        data, code, err = self._sec_api_call("GET", "/api/security/status", timeout=2)
        if data is not None and code == 200:
            data["reachable"] = True
            return data
        return {
            "ok": False,
            "armed": False,
            "connected": False,
            "reachable": False,
            "error": err or "Telegram Security API offline",
        }

    def security_arm(self, reason="hub", who=""):
        data, code, err = self._sec_api_call(
            "POST", "/api/security/arm", payload={"reason": reason, "who": who}, timeout=10
        )
        if data is not None and data.get("ok"):
            return True, data.get("status") or "Security Mode ENABLED", False
        msg = (data or {}).get("status") or (data or {}).get("error") or err or "Could not arm security"
        retryable = (code == 0 or code >= 500)
        return False, msg, retryable

    def security_disarm(self, reason="hub", who=""):
        data, code, err = self._sec_api_call(
            "POST", "/api/security/disarm", payload={"reason": reason, "who": who}, timeout=10
        )
        if data is not None and data.get("ok"):
            return True, data.get("status") or "Security Mode DISABLED", False
        msg = (data or {}).get("status") or (data or {}).get("error") or err or "Could not disarm security"
        retryable = (code == 0 or code >= 500)
        return False, msg, retryable

    def _sec_api_raw(self, path, timeout=10):
        url = f"{self.sec_api_url}{path}"
        hdrs = {"Connection": "close"}
        tok = self._sec_api_token()
        if tok:
            hdrs["X-Sec-Token"] = tok
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), 200, None
        except urllib.error.HTTPError as e:
            return None, e.code, f"HTTP {e.code}"
        except Exception as e:
            return None, 502, str(e)[:120]

    def security_snapshot_capture(self):
        data, code, err = self._sec_api_call("POST", "/api/security/snapshot", payload={}, timeout=15)
        if data is not None and data.get("ok"):
            return True, data, 200
        msg = (data or {}).get("error") or (data or {}).get("status") or err or "Could not capture snapshot"
        status = code if (code and 400 <= code < 600) else 502
        return False, {"ok": False, "error": msg}, status

    def security_snapshot_image(self, filename):
        fname = str(filename or "").strip()
        if not fname or ".." in fname or "/" in fname or "\\" in fname or not re.match(r"^[A-Za-z0-9_.-]+\.jpg$", fname):
            return None, 400, "Invalid snapshot filename"
        return self._sec_api_raw(f"/api/security/snap/{urllib.parse.quote(fname, safe='')}", timeout=10)

    def update_presence_settings(self, data):
        prev = self._load_presence_settings()
        sett = dict(prev)
        if isinstance(data, dict):
            if "auto_arm_away" in data:
                sett["auto_arm_away"] = bool(data["auto_arm_away"])
            if "auto_disarm_home" in data:
                sett["auto_disarm_home"] = bool(data["auto_disarm_home"])
            if "away_grace_sec" in data:
                try:
                    sett["away_grace_sec"] = max(30, min(1800, int(data["away_grace_sec"])))
                except Exception:
                    pass
        if not self._save_presence_settings(sett):
            return False, "Could not save presence settings", prev

        with self._presence_lock:
            if sett["auto_arm_away"] and not prev["auto_arm_away"]:
                # Allow immediate re-evaluation on next poll if everyone is already confirmed away
                self._presence_all_away = None
            elif not sett["auto_arm_away"]:
                if self._pending_sec_action and self._pending_sec_action.get("action") == "arm":
                    self._pending_sec_action = None
            if not sett["auto_disarm_home"]:
                if self._pending_sec_action and self._pending_sec_action.get("action") == "disarm":
                    self._pending_sec_action = None
        state_lbl = "ENABLED" if sett["auto_arm_away"] else "DISABLED"
        return True, f"Auto-Security on Leave/Arrive {state_lbl}", sett

    def poll_presence_once(self, arp_path="/proc/net/arp", ping_members=True):
        roster = self._load_presence_roster()
        sett = self._load_presence_settings()
        grace_sec = max(30, min(1800, int(sett.get("away_grace_sec", 180) or 180)))

        arp_pre = read_arp_table(arp_path)
        arp_ip_by_mac = {d["mac"]: d["ip"] for d in arp_pre if d.get("mac") and d.get("ip")}

        ping_ok_ips = set()
        probed_ips = set()
        neigh_states = {}
        if ping_members and roster:
            ping_ips = []
            with self._presence_lock:
                for m in roster:
                    mid = str(m.get("id") or m.get("mac") or m.get("ip"))
                    mac = sanitize_mac(m.get("mac", ""))
                    rt_ip = sanitize_ip((self._presence_runtime.get(mid) or {}).get("ip", ""))
                    cfg_ip = sanitize_ip(m.get("ip", ""))
                    arp_ip = sanitize_ip(arp_ip_by_mac.get(mac, ""))
                    for cand_ip in (rt_ip, arp_ip, cfg_ip):
                        if cand_ip and cand_ip not in ping_ips:
                            ping_ips.append(cand_ip)
            for ip in ping_ips:
                probed_ips.add(ip)
                rc, _, _ = run_cmd(["ping", "-c", "1", "-W", "1", ip], timeout=2)
                if rc == 0:
                    ping_ok_ips.add(ip)

            if arp_path == "/proc/net/arp":
                neigh_pre = read_ip_neigh_states()
                reprobe_ips = []
                for ip in ping_ips:
                    if ip in ping_ok_ips:
                        continue
                    ne = neigh_pre.get(ip)
                    if ne and ne.get("state") in ("STALE", "DELAY") and ne.get("dev"):
                        if os.geteuid() == 0:
                            run_cmd(["ip", "neigh", "del", ip, "dev", ne["dev"]], timeout=2)
                        reprobe_ips.append(ip)
                for ip in reprobe_ips:
                    rc2, _, _ = run_cmd(["ping", "-c", "1", "-W", "1", ip], timeout=2)
                    if rc2 == 0:
                        ping_ok_ips.add(ip)
                neigh_states = read_ip_neigh_states()

        arp = read_arp_table(arp_path)
        if arp_path == "/proc/net/arp" and ping_members and neigh_states:
            for d in arp:
                dip = d["ip"]
                if dip in ping_ok_ips:
                    d["reachable"] = True
                elif dip in neigh_states:
                    nst = neigh_states[dip]["state"]
                    if nst in ("FAILED", "INCOMPLETE"):
                        d["reachable"] = False
                    elif dip in probed_ips and nst != "REACHABLE":
                        d["reachable"] = False

        by_mac = {d["mac"]: d for d in arp}
        by_ip = {d["ip"]: d for d in arp}
        now_ts = time.time()
        now_str = datetime.datetime.now().strftime("%I:%M %p")
        arrivals = []
        departures = []
        sec_trigger = None

        with self._presence_lock:
            for m in roster:
                mid = str(m.get("id") or m.get("mac") or m.get("ip"))
                mac = sanitize_mac(m.get("mac", ""))
                ip = sanitize_ip(m.get("ip", ""))
                rt_prev_ip = sanitize_ip((self._presence_runtime.get(mid) or {}).get("ip", ""))
                hit = None
                if mac and mac in by_mac and by_mac[mac]["reachable"]:
                    hit = by_mac[mac]
                elif ip and ip in by_ip and by_ip[ip]["reachable"]:
                    hit = by_ip[ip]
                elif rt_prev_ip and rt_prev_ip in by_ip and by_ip[rt_prev_ip]["reachable"]:
                    hit = by_ip[rt_prev_ip]
                elif ip and ip in ping_ok_ips:
                    hit = {"ip": ip, "mac": mac, "reachable": True}
                elif rt_prev_ip and rt_prev_ip in ping_ok_ips:
                    hit = {"ip": rt_prev_ip, "mac": mac, "reachable": True}

                rt = self._presence_runtime.get(mid)
                if rt is None:
                    # First observation after boot: initialize cleanly without false welcome spam
                    rt = {
                        "home": bool(hit),
                        "last_seen": now_ts if hit else 0.0,
                        "arrived_at": now_str if hit else "",
                        "away_since": 0.0 if hit else now_ts,
                        "confirmed_away": False,
                        "ip": hit["ip"] if hit else ip,
                    }
                    self._presence_runtime[mid] = rt
                    continue

                if hit:
                    was_away_long = (not rt["home"]) and rt.get("away_since", 0) > 0 and ((now_ts - rt["away_since"]) >= grace_sec)
                    rt["last_seen"] = now_ts
                    rt["ip"] = hit["ip"]
                    rt["confirmed_away"] = False
                    if not rt["home"]:
                        rt["home"] = True
                        rt["arrived_at"] = now_str
                        rt["away_since"] = 0.0
                        if was_away_long:
                            arrivals.append(m)
                            self._presence_events.append({
                                "ts": now_str,
                                "name": m.get("name", "Member"),
                                "event": "Arrived Home",
                            })
                            self._presence_events = self._presence_events[-12:]
                else:
                    # Grace window prevents false Away while phone sleeps Wi-Fi
                    if rt["home"] and (now_ts - rt.get("last_seen", 0)) >= grace_sec:
                        rt["home"] = False
                        rt["away_since"] = now_ts
                        rt["confirmed_away"] = True
                        departures.append(m)
                        self._presence_events.append({
                            "ts": now_str,
                            "name": m.get("name", "Member"),
                            "event": "Left Home",
                        })
                        self._presence_events = self._presence_events[-12:]
                    elif (not rt["home"]) and (not rt.get("confirmed_away", False)):
                        if rt.get("away_since", 0) > 0 and (now_ts - rt["away_since"]) >= grace_sec:
                            rt["confirmed_away"] = True

            if not roster:
                self._presence_all_away = None
                self._pending_sec_action = None
            else:
                home_count = 0
                all_confirmed_away = True
                for m in roster:
                    mid = str(m.get("id") or m.get("mac") or m.get("ip"))
                    rt = self._presence_runtime.get(mid) or {}
                    if rt.get("home"):
                        home_count += 1
                        all_confirmed_away = False
                    elif not rt.get("confirmed_away", False):
                        all_confirmed_away = False

                if all_confirmed_away and self._presence_all_away is not True:
                    self._presence_all_away = True
                    if sett.get("auto_arm_away", True):
                        who = ", ".join(m.get("name", "Member") for m in (departures or roster))
                        sec_trigger = {"action": "arm", "reason": "auto_away", "who": who, "ts": now_ts}
                        self._pending_sec_action = sec_trigger
                elif home_count > 0:
                    if self._presence_all_away is True and sett.get("auto_disarm_home", True):
                        who = ", ".join(m.get("name", "Member") for m in arrivals) or "Family member"
                        sec_trigger = {"action": "disarm", "reason": "auto_home", "who": who, "ts": now_ts}
                        self._pending_sec_action = sec_trigger
                    self._presence_all_away = False

                if sec_trigger is None and self._pending_sec_action:
                    if (now_ts - float(self._pending_sec_action.get("ts", 0))) <= 600:
                        sec_trigger = dict(self._pending_sec_action)
                    else:
                        self._pending_sec_action = None

        for m in arrivals:
            if m.get("welcome_banner", True):
                self.dash_action("message", {
                    "text": f"Welcome Home, {m.get('name', 'Friend')}!",
                    "duration": 120,
                    "priority": "info",
                })

        if sec_trigger:
            act = sec_trigger.get("action")
            reason = sec_trigger.get("reason", "hub")
            who = sec_trigger.get("who", "")
            if act == "arm":
                ok, msg, retryable = self.security_arm(reason=reason, who=who)
                ev_label = "Security Auto-Armed"
            else:
                ok, msg, retryable = self.security_disarm(reason=reason, who=who)
                ev_label = "Security Auto-Disarmed"

            with self._presence_lock:
                if ok:
                    self._pending_sec_action = None
                    self._sec_last_auto_msg = f"{ev_label} at {now_str}"
                    self._presence_events.append({
                        "ts": now_str,
                        "name": who or "System",
                        "event": ev_label,
                    })
                    self._presence_events = self._presence_events[-12:]
                else:
                    self._sec_last_auto_msg = f"{ev_label} failed: {msg}"
                    if not retryable:
                        self._pending_sec_action = None

        return arrivals

    def start_presence_monitor(self):
        def _loop():
            time.sleep(3)
            while not self._presence_stop.is_set():
                try:
                    self.poll_presence_once(ping_members=True)
                except Exception:
                    pass
                self._presence_stop.wait(45)
        threading.Thread(target=_loop, daemon=True).start()

    def get_presence_status(self, client_ip="", arp_path="/proc/net/arp"):
        roster = self._load_presence_roster()
        sett = self._load_presence_settings()
        grace_sec = max(30, min(1800, int(sett.get("away_grace_sec", 180) or 180)))
        arp = read_arp_table(arp_path)
        clean_cip = sanitize_ip(client_ip.replace("::ffff:", "") if client_ip else "")
        client_mac = ""
        for d in arp:
            if d["ip"] == clean_cip:
                client_mac = d["mac"]
                break

        now_ts = time.time()
        members_out = []
        with self._presence_lock:
            for m in roster:
                mid = str(m.get("id") or m.get("mac") or m.get("ip"))
                rt = self._presence_runtime.get(mid) or {}
                home = bool(rt.get("home", False))
                # Live check against current ARP if runtime hasn't polled yet
                if not rt:
                    mac = sanitize_mac(m.get("mac", ""))
                    ip = sanitize_ip(m.get("ip", ""))
                    home = any((mac and d["mac"] == mac and d["reachable"]) or (ip and d["ip"] == ip and d["reachable"]) for d in arp)
                away_in = None
                if home and rt.get("last_seen", 0) > 0:
                    missed = now_ts - float(rt["last_seen"])
                    if missed >= 50:
                        away_in = max(0, int(round(grace_sec - missed)))
                members_out.append({
                    "id": mid,
                    "name": m.get("name", "Member"),
                    "mac": m.get("mac", ""),
                    "ip": rt.get("ip") or m.get("ip", ""),
                    "avatar": m.get("avatar", "H"),
                    "home": home,
                    "arrived_at": rt.get("arrived_at", ""),
                    "away_in_sec": away_in,
                    "welcome_banner": bool(m.get("welcome_banner", True)),
                })
            events = list(self._presence_events)[::-1]
            auto_note = self._sec_last_auto_msg

        return {
            "members": members_out,
            "home_count": sum(1 for x in members_out if x["home"]),
            "client_ip": clean_cip,
            "client_mac": client_mac,
            "lan_devices": [d for d in arp if d["reachable"]][:20],
            "events": events,
            "settings": sett,
            "security": self.security_status(),
            "auto_security_note": auto_note,
        }

    def add_presence_member(self, name, mac="", ip="", welcome_banner=True):
        clean_name = re.sub(r"[^\w\s.-]", "", str(name or "").strip())[:24].strip()
        clean_mac = sanitize_mac(mac)
        clean_ip = sanitize_ip(ip)
        if not clean_name:
            return False, "Enter a name (e.g. Vicky)"
        if not clean_mac and not clean_ip:
            return False, "Provide a valid LAN IP or MAC address"
        roster = self._load_presence_roster()
        mid = clean_mac or clean_ip
        roster = [m for m in roster if str(m.get("id")) != mid]
        roster.append({
            "id": mid,
            "name": clean_name,
            "mac": clean_mac,
            "ip": clean_ip,
            "avatar": clean_name[0].upper(),
            "welcome_banner": bool(welcome_banner),
        })
        if not self._save_presence_roster(roster):
            return False, "Could not save presence roster"
        self.poll_presence_once(ping_members=False)
        return True, f"Added {clean_name} to Who's Home board"

    def remove_presence_member(self, mid):
        target = str(mid or "").strip()
        roster = self._load_presence_roster()
        new_r = [m for m in roster if str(m.get("id")) != target]
        if len(new_r) == len(roster):
            return False, "Member not found"
        self._save_presence_roster(new_r)
        with self._presence_lock:
            self._presence_runtime.pop(target, None)
            if not new_r:
                self._presence_all_away = None
                self._pending_sec_action = None
        return True, "Removed from Who's Home board"

    def trigger_welcome_test(self, name="Vicky"):
        clean_name = re.sub(r"[^\w\s.-]", "", str(name or "Vicky").strip())[:24] or "Vicky"
        res, err = self.dash_action("message", {
            "text": f"Welcome Home, {clean_name}!",
            "duration": 45,
            "priority": "info",
        })
        if res is None:
            return False, f"Wall display error: {err}"
        return True, f"Flashed 'Welcome Home, {clean_name}!' on wall display"

    def detect_wifi_bt_quick(self, sys_net="/sys/class/net", proc_wireless="/proc/net/wireless", sys_bt="/sys/class/bluetooth"):
        now_t = time.time()
        cache = getattr(self, "_netbt_cache", None)
        is_real = (sys_net == "/sys/class/net" and sys_bt == "/sys/class/bluetooth")
        if is_real and cache and (now_t - cache[0]) < 8.0:
            return dict(cache[1])

        wifi_connected = False
        wifi_iface = ""
        try:
            wireless_ifaces = set()
            if os.path.isfile(proc_wireless):
                with open(proc_wireless, "r", encoding="utf-8", errors="replace") as pf:
                    for line in pf.readlines()[2:]:
                        if ":" in line:
                            iface = line.split(":", 1)[0].strip()
                            if iface:
                                wireless_ifaces.add(iface)
            if os.path.isdir(sys_net):
                for iface in sorted(os.listdir(sys_net)):
                    ip_dir = os.path.join(sys_net, iface)
                    is_wlan = (
                        os.path.isdir(os.path.join(ip_dir, "wireless"))
                        or os.path.isdir(os.path.join(ip_dir, "phy80211"))
                        or iface in wireless_ifaces
                    )
                    if not is_wlan and os.path.isfile(os.path.join(ip_dir, "uevent")):
                        try:
                            with open(os.path.join(ip_dir, "uevent"), "r", encoding="utf-8", errors="replace") as uf:
                                if "DEVTYPE=wlan" in uf.read():
                                    is_wlan = True
                        except Exception:
                            pass
                    if not is_wlan:
                        continue
                    op_state, carrier, flags_val = "", "", 0
                    try:
                        with open(os.path.join(ip_dir, "operstate"), "r", encoding="utf-8", errors="replace") as f:
                            op_state = f.read().strip().lower()
                    except Exception:
                        pass
                    try:
                        with open(os.path.join(ip_dir, "carrier"), "r", encoding="utf-8", errors="replace") as f:
                            carrier = f.read().strip()
                    except Exception:
                        pass
                    try:
                        with open(os.path.join(ip_dir, "flags"), "r", encoding="utf-8", errors="replace") as f:
                            flags_val = int(f.read().strip(), 0)
                    except Exception:
                        pass
                    if (
                        op_state == "up"
                        or (carrier == "1" and op_state != "down")
                        or (op_state == "unknown" and (flags_val & 0x1) and ((flags_val & 0x40) or iface in wireless_ifaces))
                    ):
                        wifi_connected = True
                        wifi_iface = iface
                        break
        except Exception:
            pass

        bt_connected = False
        try:
            if os.path.isdir(sys_bt):
                for entry in os.listdir(sys_bt):
                    if entry.startswith("hci") and ":" in entry:
                        left, right = entry.split(":", 1)
                        if left[3:].isdigit() and len(right) > 0:
                            bt_connected = True
                            break
        except Exception:
            pass

        if is_real and not wifi_connected and shutil.which("nmcli"):
            rc, out, _ = run_cmd(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev"], timeout=2)
            if rc == 0 and out:
                for line in out.splitlines():
                    parts = line.split(":")
                    if len(parts) >= 3 and parts[1] == "wifi" and parts[2] == "connected":
                        wifi_connected = True
                        wifi_iface = parts[0]
                        break

        if is_real and not bt_connected and os.path.isdir(sys_bt):
            if shutil.which("hcitool"):
                rc_h, out_h, _ = run_cmd(["hcitool", "con"], timeout=2)
                if rc_h == 0 and any(tok in out_h for tok in ("ACL ", "SCO ", "LE ")):
                    bt_connected = True
            if not bt_connected and shutil.which("bluetoothctl"):
                rc_b, out_b, _ = run_cmd(["bluetoothctl", "devices"], timeout=2)
                if rc_b == 0 and out_b:
                    for line in out_b.splitlines()[:10]:
                        parts = line.split()
                        if len(parts) >= 2 and parts[0] == "Device":
                            _, info_b, _ = run_cmd(["bluetoothctl", "info", parts[1]], timeout=2)
                            if "Connected: yes" in info_b:
                                bt_connected = True
                                break

        res = {"wifi_connected": wifi_connected, "wifi_iface": wifi_iface, "bt_connected": bt_connected}
        if is_real:
            self._netbt_cache = (now_t, dict(res))
        return res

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
            "net_bt": self.detect_wifi_bt_quick(),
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
    "background_color": "#080406",
    "theme_color": "#DC2626",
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
<defs>
  <linearGradient id="armor" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#DC2626"/><stop offset="100%" stop-color="#7F1D1D"/></linearGradient>
  <linearGradient id="gold" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#FDE047"/><stop offset="100%" stop-color="#D97706"/></linearGradient>
  <radialGradient id="arc" cx="50%" cy="50%" r="50%"><stop offset="0%" stop-color="#E0F2FE"/><stop offset="55%" stop-color="#38BDF8"/><stop offset="100%" stop-color="#0284C7"/></radialGradient>
</defs>
<rect width="192" height="192" rx="44" fill="#080406"/>
<rect x="12" y="12" width="168" height="168" rx="34" fill="url(#armor)" opacity="0.28" stroke="url(#gold)" stroke-width="3"/>
<path d="M96 34 L152 80 L144 150 L48 150 L40 80 Z" fill="url(#armor)" stroke="url(#gold)" stroke-width="4"/>
<circle cx="96" cy="98" r="28" fill="#09131F" stroke="#38BDF8" stroke-width="4"/>
<polygon points="96,76 116,112 76,112" fill="none" stroke="url(#arc)" stroke-width="4"/>
<circle cx="96" cy="100" r="9" fill="url(#arc)"/>
</svg>"""


HUB_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#080406">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<title>VickyHome Hub v__VERSION__</title>
<style>
  :root {
    --bg: #080406;
    --surface: #12090D;
    --surface2: #1A0E13;
    --border: rgba(245, 158, 11, 0.34);
    --text: #FEFCE8;
    --muted: #D6C7B2;
    --cyan: #38BDF8;
    --gold: #FACC15;
    --crimson: #DC2626;
    --blue: #3B82F6;
    --green: #22C55E;
    --amber: #F59E0B;
    --red: #EF4444;
    --purple: #A855F7;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; -webkit-tap-highlight-color: transparent; }
  body {
    background:
      radial-gradient(circle at 10% 0%, rgba(185, 28, 28, 0.24), transparent 44%),
      radial-gradient(circle at 90% 8%, rgba(56, 189, 248, 0.14), transparent 38%),
      var(--bg);
    color: var(--text); min-height: 100vh; padding-bottom: 84px;
  }
  body.theme-classic {
    --bg: #060912;
    --surface: #0D1424;
    --surface2: #131D33;
    --border: #1F2D49;
    --text: #F1F5F9;
    --muted: #94A3B8;
    --gold: #38BDF8;
    background: var(--bg);
  }
  a { color: inherit; text-decoration: none; }

  /* Top App Bar */
  .topbar {
    position: sticky; top: 0; z-index: 50;
    background: rgba(10, 5, 7, 0.92); backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border); padding: 12px 16px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    box-shadow: 0 2px 18px rgba(220, 38, 38, 0.16);
  }
  body.theme-classic .topbar { background: rgba(6, 9, 18, 0.92); box-shadow: none; }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand-icon {
    width: 36px; height: 36px; border-radius: 50%;
    background: radial-gradient(circle, #E0F2FE 0%, #38BDF8 36%, #0C2A44 68%, #7F1D1D 100%);
    border: 2px solid #FACC15;
    box-shadow: 0 0 14px rgba(56, 189, 248, 0.55), inset 0 0 8px rgba(250, 204, 21, 0.45);
    display: flex; align-items: center; justify-content: center; font-size: 0.72rem; font-weight: 900; color: #050912; letter-spacing: 0.03em;
  }
  body.theme-classic .brand-icon {
    border-radius: 10px; border: none; box-shadow: none; color: #FFF; font-size: 1.05rem;
    background: linear-gradient(135deg, #0EA5E9, #6366F1);
  }
  .brand h1 { font-size: 1.08rem; font-weight: 800; letter-spacing: 0.01em; color: #FEF08A; }
  body.theme-classic .brand h1 { color: var(--text); letter-spacing: -0.01em; }
  .brand small { display: block; font-size: 0.72rem; color: #7DD3FC; font-weight: 600; }
  body.theme-classic .brand small { color: var(--muted); font-weight: 400; }
  .top-right { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
  .score-pill {
    padding: 5px 11px; border-radius: 999px; font-size: 0.78rem; font-weight: 800;
    background: rgba(34, 197, 94, 0.14); border: 1px solid rgba(34, 197, 94, 0.45); color: #86EFAC;
  }
  .score-pill.warn { background: rgba(245, 158, 11, 0.15); border-color: rgba(245, 158, 11, 0.5); color: #FDE68A; }
  .score-pill.bad { background: rgba(239, 68, 68, 0.16); border-color: rgba(239, 68, 68, 0.5); color: #FCA5A5; }
  .icon-btn {
    background: var(--surface2); border: 1px solid var(--border); color: var(--text);
    border-radius: 10px; padding: 7px 10px; font-size: 0.78rem; font-weight: 700; cursor: pointer;
  }
  .icon-btn.stark-btn { border-color: rgba(56, 189, 248, 0.5); color: #BAE6FD; background: rgba(12, 42, 68, 0.55); }
  body.theme-classic .icon-btn.stark-btn { border-color: var(--border); color: var(--muted); background: var(--surface2); }
  .icon-btn:active { transform: scale(0.96); }

  /* Desktop Tabs + Mobile Bottom Nav */
  .nav-tabs {
    position: fixed; bottom: 0; left: 0; right: 0; z-index: 60;
    background: rgba(14, 7, 10, 0.96); backdrop-filter: blur(12px);
    border-top: 1px solid var(--border);
    display: grid; grid-template-columns: repeat(7, 1fr); padding: 6px 2px calc(6px + env(safe-area-inset-bottom));
  }
  body.theme-classic .nav-tabs { background: rgba(11, 17, 30, 0.96); }
  .nav-tab {
    background: none; border: none; color: var(--muted); cursor: pointer;
    display: flex; flex-direction: column; align-items: center; gap: 2px;
    padding: 6px 2px; border-radius: 10px; font-size: 0.7rem; font-weight: 700;
  }
  .nav-tab .ic { font-size: 1.15rem; line-height: 1.1; }
  .nav-tab.active {
    color: var(--gold); background: rgba(220, 38, 38, 0.22);
    box-shadow: inset 0 0 0 1px rgba(250, 204, 21, 0.42);
  }
  body.theme-classic .nav-tab.active { color: var(--cyan); background: rgba(56, 189, 248, 0.12); box-shadow: none; }

  @media (min-width: 820px) {
    body { padding-bottom: 24px; }
    .nav-tabs {
      position: sticky; top: 61px; bottom: auto; border-top: none; border-bottom: 1px solid var(--border);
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
    background: linear-gradient(160deg, rgba(24, 10, 14, 0.96), rgba(12, 8, 14, 0.97));
    border: 1px solid var(--border); border-radius: 16px;
    padding: 15px; margin-bottom: 13px;
    box-shadow: inset 0 1px 0 rgba(250, 204, 21, 0.16), 0 8px 22px rgba(0, 0, 0, 0.42);
  }
  body.theme-classic .card { background: var(--surface); box-shadow: none; }
  .card-hdr { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 11px; flex-wrap: wrap; }
  .card-title { font-size: 0.9rem; font-weight: 800; color: var(--gold); text-transform: uppercase; letter-spacing: 0.06em; display: flex; align-items: center; gap: 7px; }
  .card-title::before {
    content: ""; width: 7px; height: 7px; border-radius: 50%; background: var(--cyan);
    box-shadow: 0 0 8px var(--cyan); flex-shrink: 0;
  }
  body.theme-classic .card-title { color: var(--cyan); letter-spacing: 0.05em; }
  body.theme-classic .card-title::before { display: none; }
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
    background: var(--surface2); border: 1px solid var(--border); border-top: 2px solid rgba(56, 189, 248, 0.55);
    border-radius: 12px; padding: 11px 12px;
  }
  body.theme-classic .metric-box { border-top: 1px solid var(--border); }
  .metric-box .k { font-size: 0.73rem; color: #FCD34D; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; }
  body.theme-classic .metric-box .k { color: var(--muted); letter-spacing: 0; }
  .metric-box .v { font-size: 1.3rem; font-weight: 800; margin-top: 3px; color: #E0F2FE; }
  body.theme-classic .metric-box .v { color: var(--text); }
  .metric-box .s { font-size: 0.74rem; color: var(--muted); margin-top: 2px; }

  /* App Launcher Tiles */
  .apps-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }
  @media (min-width: 640px) { .apps-grid { grid-template-columns: repeat(4, 1fr); } }
  .app-tile {
    background: linear-gradient(160deg, #210F16, #10080D); border: 1px solid var(--border);
    border-radius: 14px; padding: 13px; display: flex; flex-direction: column; gap: 5px;
    transition: transform 0.12s, border-color 0.12s, box-shadow 0.12s;
  }
  body.theme-classic .app-tile { background: linear-gradient(160deg, #131D33, #0D1424); }
  .app-tile:hover { border-color: var(--cyan); box-shadow: 0 0 14px rgba(56, 189, 248, 0.2); transform: translateY(-2px); }
  .app-tile .ic { font-size: 1.55rem; }
  .app-tile .nm { font-size: 0.92rem; font-weight: 800; color: #FEF08A; }
  body.theme-classic .app-tile .nm { color: var(--text); }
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
  .btn-red { background: #450D14; border-color: var(--red); color: #FCA5A5; }
  .btn-purple { background: #2B1245; border-color: var(--purple); color: #E9D5FF; }

  .in-row { display: flex; gap: 8px; flex-wrap: wrap; }
  input[type="text"], select {
    flex: 1; min-width: 150px; background: #0A0609; border: 1px solid var(--border); color: var(--text);
    border-radius: 10px; padding: 10px 12px; font-size: 0.88rem; outline: none;
  }
  body.theme-classic input[type="text"], body.theme-classic select { background: #080D18; }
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
    background: #140A0E; border: 1px solid var(--border); color: var(--muted);
    border-radius: 8px; padding: 5px 9px; font-size: 0.74rem; font-weight: 700; cursor: pointer;
  }
  body.theme-classic .mini-btn { background: #0B1220; }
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
    background: #090507; border: 1px solid var(--border); border-radius: 12px;
    padding: 12px; font-size: 0.8rem; line-height: 1.5; color: #E2E8F0;
    white-space: pre-wrap; word-break: break-word; max-height: 340px; overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  body.theme-classic pre.ai-box { background: #070B14; }

  /* Clean Update Buffer & Release Notes */
  .upd-prog-wrap { background: var(--surface2); border: 1px solid var(--border); border-radius: 12px; padding: 11px 12px; margin-bottom: 10px; }
  .upd-prog-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 0.8rem; font-weight: 700; color: #E2E8F0; margin-bottom: 8px; }
  .upd-spin {
    display: inline-block; width: 13px; height: 13px; border: 2px solid rgba(56,189,248,0.28);
    border-top-color: var(--cyan); border-radius: 50%; animation: updSpin 0.8s linear infinite; vertical-align: middle; margin-right: 6px;
  }
  @keyframes updSpin { to { transform: rotate(360deg); } }
  .upd-bar-bg { width: 100%; height: 8px; background: #070B14; border-radius: 999px; overflow: hidden; border: 1px solid var(--border); }
  .upd-bar-fill {
    height: 100%; width: 0%; border-radius: 999px; transition: width 0.45s ease;
    background: linear-gradient(90deg, #DC2626, #F59E0B, #38BDF8, #F59E0B);
    background-size: 200% 100%; animation: updShimmer 1.6s linear infinite;
  }
  body.theme-classic .upd-bar-fill { background: linear-gradient(90deg, #0284C7, #38BDF8, #22C55E, #38BDF8); background-size: 200% 100%; }
  @keyframes updShimmer { 0% { background-position: 0% 0%; } 100% { background-position: 200% 0%; } }
  .feat-box { background: rgba(20, 10, 14, 0.8); border: 1px solid var(--border); border-radius: 12px; padding: 10px 12px; margin-bottom: 10px; }
  body.theme-classic .feat-box { background: rgba(15, 23, 42, 0.72); }
  .feat-hdr { font-size: 0.76rem; font-weight: 800; text-transform: uppercase; letter-spacing: 0.05em; color: #86EFAC; margin-bottom: 6px; }
  .feat-list { list-style: none; display: flex; flex-direction: column; gap: 5px; }
  .feat-list li { font-size: 0.82rem; color: #E2E8F0; line-height: 1.4; display: flex; gap: 7px; align-items: flex-start; }
  .feat-list li::before { content: "\2713"; color: #4ADE80; font-weight: 900; flex-shrink: 0; }
  details.upd-raw { margin-top: 6px; }
  details.upd-raw summary { font-size: 0.75rem; color: var(--muted); cursor: pointer; user-select: none; }

  /* Toast */
  #toast {
    position: fixed; bottom: 80px; left: 50%; transform: translateX(-50%); z-index: 99;
    background: #14090D; border: 1.5px solid #FACC15; color: #7DD3FC;
    padding: 9px 18px; border-radius: 999px; font-size: 0.86rem; font-weight: 700;
    opacity: 0; pointer-events: none; transition: opacity 0.2s; max-width: 92vw; text-align: center;
  }
  body.theme-classic #toast { background: #0F172A; border-color: var(--cyan); }
  #toast.show { opacity: 1; }
</style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <div class="brand-icon" id="brandArc">MK85</div>
      <div>
        <h1>VickyHome Hub</h1>
        <small id="subHost">J.A.R.V.I.S. • Connecting...</small>
      </div>
    </div>
    <div class="top-right">
      <span class="score-pill" id="scorePill">Health --</span>
      <button class="icon-btn stark-btn" id="btnUiTheme" onclick="toggleHubUiTheme()" title="Switch Iron Man Stark HUD / Classic">&#9889; Stark HUD</button>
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
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            <span class="badge" id="wifiTopBadge" onclick="switchTab('connect')" style="cursor:pointer;display:none;">&#128246; Wi-Fi</span>
            <span class="badge" id="btTopBadge" onclick="switchTab('connect')" style="cursor:pointer;display:none;">&#128225; BT</span>
            <span class="badge ok" id="celBadge">Theme: Auto</span>
          </div>
        </div>
        <div class="metrics-grid">
          <div class="metric-box"><div class="k">RAM Free</div><div class="v" id="mRam">--</div><div class="s" id="mSwap">Swap --</div></div>
          <div class="metric-box"><div class="k">CPU Temp</div><div class="v" id="mTemp">--</div><div class="s" id="mLoad">Load --</div></div>
          <div class="metric-box"><div class="k">Disk Free</div><div class="v" id="mDisk">--</div><div class="s" id="mDiskPct">--</div></div>
          <div class="metric-box"><div class="k">Ads Blocked</div><div class="v" id="mAds">--</div><div class="s" id="mAdsPct">--</div></div>
        </div>
      </div>

      <div class="card" id="homeUpdCard" style="display:none;border-color:rgba(56,189,248,0.45);">
        <div class="card-hdr">
          <div class="card-title" id="homeUpdTitle">&#128260; Server Update</div>
          <span class="badge amber" id="homeUpdBadge">Ready</span>
        </div>
        <div id="homeUpdProg" class="upd-prog-wrap" style="display:none;">
          <div class="upd-prog-top"><span id="homeUpdStep"><span class="upd-spin"></span>Updating...</span><span id="homeUpdPct">0%</span></div>
          <div class="upd-bar-bg"><div class="upd-bar-fill" id="homeUpdBar"></div></div>
        </div>
        <div id="homeUpdFeats" class="feat-box" style="display:none;">
          <div class="feat-hdr" id="homeUpdFeatHdr">New Features</div>
          <ul class="feat-list" id="homeUpdFeatList"></ul>
        </div>
        <div class="btn-grid-2" id="homeUpdBtns">
          <button class="btn btn-green" id="homeUpdRunBtn" onclick="runServerUpdate()">Update Server Now</button>
          <button class="btn" id="homeUpdAltBtn" onclick="switchTab('tools')">Details</button>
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
        <div class="card-hdr">
          <div class="card-title">&#127897; AI Morning Anchor</div>
          <span class="badge ok" id="ancProv">Free AI Ready</span>
        </div>
        <div id="ancText" style="font-size:0.88rem;line-height:1.55;color:#E2E8F0;background:#080D18;border:1px solid var(--border);border-radius:12px;padding:11px 13px;margin-bottom:10px;">
          Tap <b>Generate &amp; Speak</b> for a 45-second spoken AI briefing of Thalavapalayam weather, upcoming festivals, top headlines &amp; server health.
        </div>
        <div class="btn-grid-4">
          <button class="btn btn-green" id="btnAncSpeak" onclick="playAnchor(false)">&#9654; Speak</button>
          <button class="btn btn-cyan" id="btnAncFresh" onclick="playAnchor(true)">&#128260; Fresh AI</button>
          <button class="btn btn-amber" onclick="stopAnchorSpeech()">&#9209; Stop</button>
          <button class="btn btn-purple" onclick="sendAnchorToWall()">&#128250; Wall</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr">
          <div class="card-title">&#127968; Who's Home Arrival Board</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            <span class="badge" id="secStateBadge">Sec: --</span>
            <span class="badge ok" id="presBadge">0 home</span>
          </div>
        </div>
        <div id="presMembers" class="btn-row" style="margin-bottom:10px;"><span style="font-size:0.82rem;color:var(--muted);">No family phones added yet — tap "+ Add This Phone" below!</span></div>
        <div class="btn-grid-3" style="margin-bottom:8px;">
          <button class="btn btn-cyan" onclick="openAddMyPhone()">+ Add This Phone</button>
          <button class="btn" onclick="toggleLanPick()">Scan LAN Phones</button>
          <button class="btn btn-amber" onclick="testWelcomeWall()">Test Welcome</button>
        </div>
        <div class="btn-grid-4" style="margin-bottom:8px;">
          <button class="btn btn-green" id="btnAutoSec" onclick="toggleAutoSecurity()">Auto-Arm: ON</button>
          <button class="btn" id="btnGraceSec" onclick="cycleGraceDelay()">Grace: 3m</button>
          <button class="btn btn-red" onclick="manualSecuritySet(true)">Arm Security</button>
          <button class="btn" onclick="manualSecuritySet(false)">Disarm Security</button>
        </div>
        <div id="presAddBox" style="display:none;background:#080D18;border:1px solid var(--cyan);border-radius:12px;padding:10px;margin-bottom:8px;">
          <div class="in-row">
            <input type="text" id="prNameIn" placeholder="Name (e.g. Vicky)" />
            <input type="text" id="prMacIn" placeholder="MAC (auto-filled)" />
            <input type="text" id="prIpIn" placeholder="IP (auto-filled)" />
            <button class="btn btn-green" onclick="submitPresenceAdd()">Save</button>
            <button class="btn" onclick="document.getElementById('presAddBox').style.display='none'">Cancel</button>
          </div>
        </div>
        <div id="presLanBox" style="display:none;" class="q-list"></div>
        <div id="secStatusLine" style="font-size:0.76rem;color:#94A3B8;margin-top:6px;"></div>
        <div id="presEvents" style="font-size:0.76rem;color:var(--muted);margin-top:4px;"></div>
      </div>

      <div class="card" id="secCamCard">
        <div class="card-hdr">
          <div class="card-title">&#128247; Security Cam Live Snap &amp; Event Timeline</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            <span class="badge" id="secSnapBadge">No snap yet</span>
            <button class="btn btn-cyan" id="btnTakeSnap" style="padding:6px 12px;font-size:0.78rem;" onclick="takeSecuritySnapshot()">&#128248; Take Snapshot</button>
          </div>
        </div>
        <div id="secLiveWrap" style="display:none;background:#080D18;border:1px solid rgba(56,189,248,0.22);border-radius:12px;padding:8px;margin-bottom:10px;">
          <img id="secLiveImg" alt="Latest security webcam snapshot" style="width:100%;max-height:320px;object-fit:contain;border-radius:8px;display:block;background:#020617;" />
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:6px;flex-wrap:wrap;">
            <span id="secLiveCaption" style="font-size:0.76rem;color:#CBD5E1;"></span>
            <button class="mini-btn" id="btnSecLatest" style="display:none;" onclick="resetSecSnapSelection()">Back to Latest</button>
          </div>
        </div>
        <div id="secLiveEmpty" style="background:#080D18;border:1px dashed rgba(148,163,184,0.28);border-radius:12px;padding:18px 12px;text-align:center;color:var(--muted);font-size:0.8rem;margin-bottom:10px;">
          Tap <b>&#128248; Take Snapshot</b> for an instant frame from your USB webcam, or wait for motion/person alerts.
        </div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <span style="font-size:0.78rem;font-weight:700;color:#CBD5E1;">Recent Alert Timeline</span>
          <span id="secEvCounts" style="font-size:0.72rem;color:var(--muted);">0 events</span>
        </div>
        <div id="secTimeline" style="display:flex;gap:8px;overflow-x:auto;padding-bottom:4px;">
          <div style="font-size:0.76rem;color:var(--muted);">No motion or person alerts logged yet.</div>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr">
          <div class="card-title">&#127756; 4K Projector Ambient Lounge</div>
          <a class="mini-btn" href="/ambient" target="_blank">Open Fullscreen</a>
        </div>
        <div class="btn-grid-4">
          <a class="btn btn-amber" href="/ambient?scene=fireplace" target="_blank">&#128293; Fireplace</a>
          <a class="btn btn-cyan" href="/ambient?scene=rain" target="_blank">&#127783; Monsoon</a>
          <a class="btn btn-purple" href="/ambient?scene=aurora" target="_blank">&#127756; Aurora</a>
          <a class="btn btn-green" href="/ambient?scene=fireworks" target="_blank">&#127878; 2027 Sky</a>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><div class="card-title">All Server Apps</div><span class="badge">Direct Open</span></div>
        <div class="apps-grid">
          <a class="app-tile" id="appCinema" target="_blank"><span class="ic">&#127916;</span><span class="nm">Projector Cinema</span><span class="ds">4K Clarity Player (:8096)</span></a>
          <a class="app-tile" id="appRemote" target="_blank"><span class="ic">&#128241;</span><span class="nm">Cinema Remote</span><span class="ds">Phone Controller</span></a>
          <a class="app-tile" href="/ambient" target="_blank"><span class="ic">&#127756;</span><span class="nm">4K Ambient Lounge</span><span class="ds">Fireplace, Rain &amp; Audio</span></a>
          <a class="app-tile" id="appFiles" target="_blank"><span class="ic">&#128193;</span><span class="nm">FileBrowser</span><span class="ds">Browse &amp; Upload (:8080)</span></a>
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
          <button class="btn btn-red" onclick="dashAct('theme',{theme:'ironman'})">&#9889; Iron Man</button>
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
        <div class="card-hdr">
          <div class="card-title">&#128260; Server Software Update</div>
          <span class="badge" id="updBadge">Ready</span>
        </div>
        <div id="updInfo" style="font-size:0.83rem;color:#CBD5E1;line-height:1.5;margin-bottom:10px;">
          Safe 1-click updates — your settings &amp; secrets are always preserved.
        </div>
        <div id="updProgBox" class="upd-prog-wrap" style="display:none;">
          <div class="upd-prog-top"><span id="updProgTxt"><span class="upd-spin"></span>Updating...</span><span id="updProgPct">0%</span></div>
          <div class="upd-bar-bg"><div class="upd-bar-fill" id="updProgBar"></div></div>
        </div>
        <div id="updFeatBox" class="feat-box" style="display:none;">
          <div class="feat-hdr" id="updFeatHdr">What's New</div>
          <ul class="feat-list" id="updFeatList"></ul>
        </div>
        <div class="btn-grid-2" style="margin-bottom:8px;">
          <button class="btn btn-cyan" id="btnCheckUpd" onclick="loadUpdateStatus(true)">Check Updates</button>
          <button class="btn btn-green" id="btnRunUpd" onclick="runServerUpdate()">Update Server Now</button>
        </div>
        <details class="upd-raw" id="updRawWrap" style="display:none;">
          <summary>Technical Update Log</summary>
          <pre class="ai-box" id="updLog" style="margin-top:6px;max-height:180px;"></pre>
        </details>
      </div>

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
  let anchorCache = null;
  let presenceCache = { members: [], lan_devices: [], client_ip: "", client_mac: "" };

  function setLinks() {
    document.getElementById("appCinema").href = proto + "//" + host + ":8096/";
    document.getElementById("openCinFull").href = proto + "//" + host + ":8096/";
    document.getElementById("appRemote").href = proto + "//" + host + ":8096/remote";
    document.getElementById("appFiles").href = proto + "//" + host + ":8080/";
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
    if (name === "tools") { loadUpdateStatus(false); }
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

  let updPollT = null;
  function _renderFeatList(listEl, boxEl, hdrEl, title, items) {
    if (!items || !items.length) {
      boxEl.style.display = "none";
      return;
    }
    hdrEl.textContent = title;
    listEl.innerHTML = items.map(t => "<li>" + esc(t) + "</li>").join("");
    boxEl.style.display = "block";
  }

  function renderUpdateUi(u) {
    const bdg = document.getElementById("updBadge");
    const info = document.getElementById("updInfo");
    const progBox = document.getElementById("updProgBox");
    const progTxt = document.getElementById("updProgTxt");
    const progPct = document.getElementById("updProgPct");
    const progBar = document.getElementById("updProgBar");
    const featBox = document.getElementById("updFeatBox");
    const featHdr = document.getElementById("updFeatHdr");
    const featList = document.getElementById("updFeatList");
    const rawWrap = document.getElementById("updRawWrap");
    const logEl = document.getElementById("updLog");
    const btnRun = document.getElementById("btnRunUpd");

    const hCard = document.getElementById("homeUpdCard");
    const hTitle = document.getElementById("homeUpdTitle");
    const hBdg = document.getElementById("homeUpdBadge");
    const hProg = document.getElementById("homeUpdProg");
    const hStep = document.getElementById("homeUpdStep");
    const hPct = document.getElementById("homeUpdPct");
    const hBar = document.getElementById("homeUpdBar");
    const hFeats = document.getElementById("homeUpdFeats");
    const hFeatHdr = document.getElementById("homeUpdFeatHdr");
    const hFeatList = document.getElementById("homeUpdFeatList");
    const hRunBtn = document.getElementById("homeUpdRunBtn");
    const hAltBtn = document.getElementById("homeUpdAltBtn");

    if (!u.repo_found) {
      bdg.textContent = "Not Linked";
      bdg.className = "badge amber";
      info.textContent = u.error || "Repo folder not found.";
      progBox.style.display = "none";
      featBox.style.display = "none";
      hCard.style.display = "none";
      return;
    }

    const prog = u.progress || {};
    const pct = Math.max(0, Math.min(100, Number(prog.pct || 0)));

    if (u.running) {
      bdg.textContent = "Updating " + pct + "%";
      bdg.className = "badge amber";
      btnRun.disabled = true;
      btnRun.textContent = "Updating...";
      progBox.style.display = "block";
      progTxt.innerHTML = '<span class="upd-spin"></span>' + esc(prog.label || "Updating server...");
      progPct.textContent = pct + "%";
      progBar.style.width = Math.max(8, pct) + "%";

      hCard.style.display = "block";
      hTitle.textContent = "🔄 Updating Server...";
      hBdg.textContent = pct + "%";
      hBdg.className = "badge amber";
      hProg.style.display = "block";
      hStep.innerHTML = '<span class="upd-spin"></span>' + esc(prog.label || "Updating server...");
      hPct.textContent = pct + "%";
      hBar.style.width = Math.max(8, pct) + "%";
      hRunBtn.disabled = true;
      hRunBtn.textContent = "Updating...";
    } else {
      btnRun.disabled = false;
      btnRun.textContent = "Update Server Now";
      hRunBtn.disabled = false;
      progBox.style.display = prog.error ? "block" : "none";
      if (prog.error) {
        progTxt.textContent = "Update issue: " + prog.error;
        progPct.textContent = "Error";
        progBar.style.width = "100%";
      }

      if (u.fetch_error) {
        bdg.textContent = "Offline Check";
        bdg.className = "badge amber";
      } else if (u.update_available) {
        bdg.textContent = u.behind + " New Update" + (u.behind > 1 ? "s" : "");
        bdg.className = "badge amber";
      } else if (u.just_updated) {
        bdg.textContent = "Updated!";
        bdg.className = "badge ok";
      } else {
        bdg.textContent = "Up to date";
        bdg.className = "badge ok";
      }

      // Clean Home Dash Banner (shown only when update ready or just updated)
      if (u.update_available) {
        hCard.style.display = "block";
        hTitle.textContent = "🆕 Server Update Ready";
        hBdg.textContent = u.behind + " new";
        hBdg.className = "badge amber";
        hProg.style.display = "none";
        _renderFeatList(hFeatList, hFeats, hFeatHdr, "What's Coming in This Update", u.pending_features);
        hRunBtn.style.display = "inline-block";
        hRunBtn.textContent = "Update Server Now";
        hRunBtn.onclick = runServerUpdate;
        hAltBtn.textContent = "Tools";
        hAltBtn.onclick = () => switchTab("tools");
      } else if (u.just_updated) {
        hCard.style.display = "block";
        hTitle.textContent = "✅ Server Updated!";
        hBdg.textContent = "Latest (" + esc(u.local_sha) + ")";
        hBdg.className = "badge ok";
        hProg.style.display = "none";
        _renderFeatList(hFeatList, hFeats, hFeatHdr, "New Features Installed", u.installed_features);
        hRunBtn.style.display = "inline-block";
        hRunBtn.textContent = "Got it";
        hRunBtn.onclick = ackUpdateNotice;
        hAltBtn.textContent = "Open Tools";
        hAltBtn.onclick = () => switchTab("tools");
      } else {
        hCard.style.display = "none";
      }
    }

    let infoTxt = "Version: " + (u.branch || "main") + " • " + (u.local_sha || "--");
    if (u.local_msg) infoTxt += " — " + u.local_msg;
    if (u.fetch_error) infoTxt += " (Check failed: " + u.fetch_error + ")";
    info.textContent = infoTxt;

    if (u.update_available && (u.pending_features || []).length) {
      _renderFeatList(featList, featBox, featHdr, "New Features Ready to Install", u.pending_features);
    } else if (u.just_updated && (u.installed_features || []).length) {
      _renderFeatList(featList, featBox, featHdr, "Just Installed — New Features", u.installed_features);
    } else if ((u.recent_features || []).length) {
      _renderFeatList(featList, featBox, featHdr, "Latest Installed Features", u.recent_features);
    } else {
      featBox.style.display = "none";
    }

    if (u.log_tail) {
      rawWrap.style.display = "block";
      logEl.textContent = u.log_tail;
    } else {
      rawWrap.style.display = "none";
    }
  }

  async function loadUpdateStatus(doFetch) {
    const bdg = document.getElementById("updBadge");
    const info = document.getElementById("updInfo");
    if (doFetch) {
      bdg.textContent = "Checking...";
      bdg.className = "badge amber";
      info.innerHTML = '<span class="upd-spin"></span>Checking GitHub for new features...';
    }
    try {
      const r = await fetch("/api/update/status" + (doFetch ? "?fetch=1" : ""));
      const u = await r.json();
      renderUpdateUi(u);
      if (u.running && !updPollT) {
        updPollT = setTimeout(() => { updPollT = null; loadUpdateStatus(false); }, 2000);
      }
    } catch (e) {
      if (updPollT) return;
      bdg.textContent = "Reconnecting...";
      bdg.className = "badge amber";
    }
  }

  async function ackUpdateNotice() {
    try { await apiPost("/api/update/ack", {}); } catch (e) {}
    document.getElementById("homeUpdCard").style.display = "none";
    loadUpdateStatus(false);
  }

  async function runServerUpdate() {
    if (!confirm("Update server now?\n\nYour configs & secrets stay untouched. A clean progress bar will track the update.")) return;
    renderUpdateUi({
      repo_found: true,
      running: true,
      progress: { pct: 12, label: "Starting safe update..." },
      pending_features: [],
      installed_features: [],
      recent_features: [],
    });
    try {
      const res = await apiPost("/api/update/run", {});
      showToast(res.status || res.error || "Update started");
      if (res.ok) {
        let tries = 0;
        const poll = async () => {
          tries += 1;
          try {
            const r = await fetch("/api/update/status");
            const u = await r.json();
            renderUpdateUi(u);
            if (!u.running && tries > 2) {
              showToast("Server updated!");
              if (u.just_updated) switchTab("home");
              return;
            }
          } catch (e) {
            renderUpdateUi({
              repo_found: true,
              running: true,
              progress: { pct: 92, label: "Restarting VickyHome Hub service..." },
            });
          }
          if (tries < 35) setTimeout(poll, 1800);
          else loadUpdateStatus(false);
        };
        setTimeout(poll, 1200);
      } else {
        loadUpdateStatus(false);
      }
    } catch (e) {
      showToast("Update request failed");
      loadUpdateStatus(false);
    }
  }

  function renderOverview(d) {
    latestOverview = d;
    const sys = d.system || {}, mem = sys.mem || {}, disk = sys.disk || {};
    const dash = d.dashboard || {}, cin = d.cinema || {}, ag = d.adguard || {}, heal = d.healer || {};

    document.getElementById("subHost").textContent = (sys.hostname || "vickyhome") + " • Up " + (sys.uptime || "--");
    const sp = document.getElementById("scorePill");
    sp.textContent = "Health " + d.score + "/100";
    sp.className = "score-pill" + (d.score < 70 ? " bad" : (d.score < 90 ? " warn" : ""));

    const nb = d.net_bt || {};
    const wb = document.getElementById("wifiTopBadge");
    if (wb) {
      if (nb.wifi_connected) {
        wb.style.display = "inline-flex";
        wb.className = "badge ok";
        wb.innerHTML = "&#128246; WIFI";
      } else {
        wb.style.display = "none";
      }
    }
    const bb = document.getElementById("btTopBadge");
    if (bb) {
      if (nb.bt_connected) {
        bb.style.display = "inline-flex";
        bb.className = "badge ok";
        bb.innerHTML = "&#128225; BT";
      } else {
        bb.style.display = "none";
      }
    }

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

  // ---------- AI Morning Anchor (v5.0) ----------
  function speakText(txt) {
    if (!("speechSynthesis" in window)) { showToast("Browser voice unavailable — read briefing above"); return; }
    try {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(txt);
      u.rate = 1.0;
      u.pitch = 1.0;
      const voices = window.speechSynthesis.getVoices() || [];
      const pick = voices.find(v => /en-(IN|GB|US)/i.test(v.lang)) || voices[0];
      if (pick) u.voice = pick;
      u.onstart = () => { document.getElementById("btnAncSpeak").textContent = "🔊 Speaking..."; };
      u.onend = () => { document.getElementById("btnAncSpeak").textContent = "▶ Speak"; };
      u.onerror = () => { document.getElementById("btnAncSpeak").textContent = "▶ Speak"; };
      window.speechSynthesis.speak(u);
    } catch (e) { showToast("Speech error"); }
  }
  function stopAnchorSpeech() {
    try { if ("speechSynthesis" in window) window.speechSynthesis.cancel(); } catch (e) {}
    document.getElementById("btnAncSpeak").textContent = "▶ Speak";
  }
  async function playAnchor(forceFresh) {
    const box = document.getElementById("ancText");
    const btn = document.getElementById("btnAncFresh");
    if (forceFresh || !anchorCache) {
      btn.textContent = "Writing...";
      box.textContent = "Gathering Thalavapalayam weather, festivals, headlines & asking Free AI Anchor...";
      try {
        const res = await apiPost("/api/anchor/briefing", { force: !!forceFresh });
        anchorCache = res;
        renderAnchor(res);
        if (res.speech_text) speakText(res.speech_text);
      } catch (e) {
        box.textContent = "Could not generate briefing right now.";
      } finally {
        btn.textContent = "🔄 Fresh AI";
      }
    } else {
      speakText(anchorCache.speech_text);
    }
  }
  function renderAnchor(a) {
    if (!a || !a.speech_text) return;
    document.getElementById("ancProv").textContent = (a.provider || "AI") + " • " + (a.generated_at || "");
    document.getElementById("ancText").textContent = a.speech_text;
  }
  function sendAnchorToWall() {
    if (!anchorCache || !anchorCache.speech_text) { showToast("Generate a briefing first"); return; }
    dashAct("message", { text: anchorCache.speech_text.slice(0, 150), duration: 90, priority: "info" });
  }

  // ---------- Who's Home Smart Arrival Board (v5.0) ----------
  async function loadPresence() {
    try {
      const r = await fetch("/api/presence/status");
      const p = await r.json();
      presenceCache = p;
      document.getElementById("presBadge").textContent = (p.home_count || 0) + " / " + (p.members || []).length + " home";
      const mems = p.members || [];
      document.getElementById("presMembers").innerHTML = mems.length
        ? mems.map((m, i) => {
            const sub = m.home
              ? (m.away_in_sec != null ? ("(away in " + m.away_in_sec + "s)") : (m.arrived_at ? ("(" + esc(m.arrived_at) + ")") : "Home"))
              : "Away";
            return '<span class="badge ' + (m.home ? "ok" : "") + '" style="display:inline-flex;align-items:center;gap:6px;padding:6px 11px;font-size:0.82rem;">' +
              '<span class="dot ' + (m.home ? "on" : "off") + '"></span>' +
              '<b>' + esc(m.name) + '</b> ' + sub +
              ' <button style="background:none;border:none;color:#FCA5A5;cursor:pointer;font-weight:800;margin-left:3px;" onclick="removePresenceIdx(' + i + ')">&times;</button></span>';
          }).join("")
        : '<span style="font-size:0.82rem;color:var(--muted);">No family phones added yet — tap "+ Add This Phone" below!</span>';

      const devs = p.lan_devices || [];
      document.getElementById("presLanBox").innerHTML = devs.map((d, i) =>
        '<div class="q-item"><div class="q-dom alw"><b>' + esc(d.ip) + '</b> <span style="color:var(--muted);">' + esc(d.mac) + '</span></div>' +
        '<button class="mini-btn" onclick="pickLanDeviceIdx(' + i + ')">Add</button></div>'
      ).join("") || '<div style="font-size:0.8rem;color:var(--muted);">No active LAN devices in ARP yet.</div>';

      const sec = p.security || {};
      const sett = p.settings || {};
      const secBadge = document.getElementById("secStateBadge");
      if (sec.reachable === false) {
        secBadge.textContent = "Sec: Bot Offline";
        secBadge.className = "badge amber";
      } else if (sec.armed) {
        secBadge.textContent = "Sec: ARMED";
        secBadge.className = "badge red";
      } else {
        secBadge.textContent = "Sec: Standby";
        secBadge.className = "badge ok";
      }

      const autoOn = (sett.auto_arm_away !== false);
      const graceSec = Number(sett.away_grace_sec || 180);
      const btnAuto = document.getElementById("btnAutoSec");
      btnAuto.textContent = "Auto-Arm: " + (autoOn ? "ON" : "OFF");
      btnAuto.className = "btn " + (autoOn ? "btn-green" : "");
      const btnGrace = document.getElementById("btnGraceSec");
      if (btnGrace) btnGrace.textContent = "Grace: " + (graceSec >= 60 ? Math.round(graceSec / 60) + "m" : graceSec + "s");

      const secParts = [];
      secParts.push(autoOn ? ("Auto-arms " + Math.round(graceSec / 60) + "m after everyone leaves & disarms on arrival") : "Auto-arm on leave is DISABLED");
      if (sec.reachable === false) secParts.push("Security API offline (check vickyhome-telegram-bot)");
      else if (sec.connected === false) secParts.push("USB security webcam disconnected");
      if (p.auto_security_note) secParts.push(p.auto_security_note);
      document.getElementById("secStatusLine").textContent = secParts.join(" • ");
      renderSecurityCam(sec);

      const evs = p.events || [];
      document.getElementById("presEvents").innerHTML = evs.length
        ? ("Recent: " + evs.slice(0, 3).map(e => esc(e.name) + " " + esc(e.event) + " (" + esc(e.ts) + ")").join(" • "))
        : "Auto-checks every 45s and flashes 'Welcome Home!' on your wall display on arrival.";
    } catch (e) {}
  }
  let secSelectedSnap = null;
  let secLastShownKey = "";
  function renderSecurityCam(sec) {
    const s = sec || {};
    const latest = s.latest_snapshot || null;
    const recent = Array.isArray(s.recent_events) ? s.recent_events : [];
    const cntEl = document.getElementById("secEvCounts");
    if (cntEl) {
      cntEl.textContent = Number(s.total_events || 0) + " total (" + Number(s.person_events || 0) + " person, " + Number(s.motion_events || 0) + " motion)";
    }
    const active = secSelectedSnap || latest;
    const wrap = document.getElementById("secLiveWrap");
    const empty = document.getElementById("secLiveEmpty");
    const img = document.getElementById("secLiveImg");
    const cap = document.getElementById("secLiveCaption");
    const badge = document.getElementById("secSnapBadge");
    const backBtn = document.getElementById("btnSecLatest");
    if (active && active.file) {
      const key = active.file + "|" + (active.ts || "");
      if (key !== secLastShownKey) {
        secLastShownKey = key;
        img.src = "/api/security/snap/" + encodeURIComponent(active.file) + "?v=" + encodeURIComponent(active.ts || String(Date.now()));
      }
      const srcLabel = active.source === "manual" ? "Manual Snapshot" : String(active.source || "Alert").toUpperCase();
      cap.textContent = srcLabel + (active.ts ? (" • " + active.ts) : "");
      if (badge) {
        badge.textContent = secSelectedSnap ? "Viewing Alert" : (active.source === "manual" ? "Live Snap" : "Latest Alert");
        badge.className = "badge ok";
      }
      if (backBtn) backBtn.style.display = secSelectedSnap ? "inline-flex" : "none";
      if (wrap) wrap.style.display = "block";
      if (empty) empty.style.display = "none";
    } else {
      secLastShownKey = "";
      if (wrap) wrap.style.display = "none";
      if (empty) empty.style.display = "block";
      if (badge) {
        badge.textContent = "No snap yet";
        badge.className = "badge";
      }
      if (backBtn) backBtn.style.display = "none";
    }
    const tl = document.getElementById("secTimeline");
    if (!tl) return;
    if (!recent.length) {
      tl.innerHTML = '<div style="font-size:0.76rem;color:var(--muted);">No motion or person alerts logged yet.</div>';
      return;
    }
    tl.innerHTML = recent.map((ev, idx) => {
      const isPerson = String(ev.type || "").toUpperCase() === "PERSON";
      const hasSnap = Boolean(ev.snap_file);
      const isSel = Boolean(secSelectedSnap && hasSnap && secSelectedSnap.file === ev.snap_file && secSelectedSnap.ts === ev.ts);
      const borderCol = isSel ? "var(--cyan)" : "rgba(148,163,184,0.22)";
      const thumbHtml = hasSnap
        ? '<img src="/api/security/snap/' + encodeURIComponent(ev.snap_file) + '" alt="Alert thumbnail" style="width:100%;height:78px;object-fit:cover;border-radius:6px;display:block;margin-bottom:5px;background:#020617;" />'
        : '<div style="width:100%;height:78px;border-radius:6px;background:#0F172A;display:flex;align-items:center;justify-content:center;font-size:0.7rem;color:var(--muted);margin-bottom:5px;">No thumbnail</div>';
      return '<div onclick="' + (hasSnap ? ('selectSecTimelineSnap(' + idx + ')') : '') + '" style="min-width:138px;max-width:150px;flex:0 0 auto;background:#080D18;border:1px solid ' + borderCol + ';border-radius:10px;padding:6px;' + (hasSnap ? 'cursor:pointer;' : 'opacity:0.8;') + '">' +
        thumbHtml +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:4px;margin-bottom:3px;">' +
          '<span class="badge ' + (isPerson ? 'red' : 'amber') + '" style="font-size:0.64rem;padding:2px 6px;">' + esc(ev.type || "MOTION") + '</span>' +
          '<span style="font-size:0.66rem;color:var(--muted);">' + esc((ev.ts || "").slice(11, 19) || ev.ts || "") + '</span>' +
        '</div>' +
        '<div title="' + esc(ev.detail || "") + '" style="font-size:0.68rem;color:#CBD5E1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + esc(ev.detail || "") + '</div>' +
      '</div>';
    }).join("");
  }
  function selectSecTimelineSnap(idx) {
    const recent = ((presenceCache.security || {}).recent_events) || [];
    const ev = recent[idx];
    if (!ev || !ev.snap_file) return;
    secSelectedSnap = {
      file: ev.snap_file,
      ts: ev.ts || "",
      source: String(ev.type || "alert").toLowerCase(),
    };
    renderSecurityCam(presenceCache.security || {});
  }
  function resetSecSnapSelection() {
    secSelectedSnap = null;
    renderSecurityCam(presenceCache.security || {});
  }
  async function takeSecuritySnapshot() {
    const btn = document.getElementById("btnTakeSnap");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Capturing...";
    }
    try {
      const res = await apiPost("/api/security/snapshot", {});
      if (res.ok) {
        secSelectedSnap = null;
        secLastShownKey = "";
        showToast("Snapshot captured" + (res.ts ? (" (" + res.ts.slice(11) + ")") : ""));
        await loadPresence();
      } else {
        showToast(res.error || "Could not capture snapshot");
      }
    } catch (e) {
      showToast("Snapshot capture failed");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = "&#128248; Take Snapshot";
      }
    }
  }
  async function cycleGraceDelay() {
    const cur = Number((presenceCache.settings || {}).away_grace_sec || 180);
    const next = cur <= 60 ? 120 : (cur <= 120 ? 180 : 60);
    const res = await apiPost("/api/presence/settings", { away_grace_sec: next });
    showToast("Away grace set to " + Math.round(next / 60) + " min");
    loadPresence();
  }
  async function toggleAutoSecurity() {
    const cur = ((presenceCache.settings || {}).auto_arm_away !== false);
    const next = !cur;
    const res = await apiPost("/api/presence/settings", { auto_arm_away: next, auto_disarm_home: next });
    showToast(res.status || res.error || (next ? "Auto-Arm ENABLED" : "Auto-Arm DISABLED"));
    loadPresence();
  }
  async function manualSecuritySet(enable) {
    const ep = enable ? "/api/security/arm" : "/api/security/disarm";
    const res = await apiPost(ep, { reason: "hub" });
    showToast(res.status || res.error || (enable ? "Security ARMED" : "Security DISARMED"));
    loadPresence();
  }
  function openAddMyPhone() {
    document.getElementById("prNameIn").value = "";
    document.getElementById("prMacIn").value = presenceCache.client_mac || "";
    document.getElementById("prIpIn").value = presenceCache.client_ip || "";
    document.getElementById("presAddBox").style.display = "block";
    document.getElementById("prNameIn").focus();
  }
  function toggleLanPick() {
    const b = document.getElementById("presLanBox");
    b.style.display = (b.style.display === "none" ? "flex" : "none");
  }
  function pickLanDeviceIdx(i) {
    const d = (presenceCache.lan_devices || [])[i];
    if (!d) return;
    document.getElementById("prNameIn").value = "";
    document.getElementById("prMacIn").value = d.mac || "";
    document.getElementById("prIpIn").value = d.ip || "";
    document.getElementById("presAddBox").style.display = "block";
    document.getElementById("prNameIn").focus();
  }
  async function submitPresenceAdd() {
    const name = (document.getElementById("prNameIn").value || "").trim();
    const mac = (document.getElementById("prMacIn").value || "").trim();
    const ip = (document.getElementById("prIpIn").value || "").trim();
    const res = await apiPost("/api/presence/add", { name: name, mac: mac, ip: ip, welcome_banner: true });
    showToast(res.status || res.error || "Saved");
    if (res.ok) document.getElementById("presAddBox").style.display = "none";
    loadPresence();
  }
  async function removePresenceIdx(i) {
    const m = (presenceCache.members || [])[i];
    if (!m || !confirm("Remove " + m.name + " from Who's Home?")) return;
    const res = await apiPost("/api/presence/remove", { id: m.id });
    showToast(res.status || res.error || "Removed");
    loadPresence();
  }
  async function testWelcomeWall() {
    const first = (presenceCache.members && presenceCache.members[0]) ? presenceCache.members[0].name : "Vicky";
    const res = await apiPost("/api/presence/test_welcome", { name: first });
    showToast(res.status || res.error || "Sent");
  }

  function applyHubUiTheme(mode) {
    const isClassic = (mode === "classic");
    document.body.classList.toggle("theme-classic", isClassic);
    const btn = document.getElementById("btnUiTheme");
    const arc = document.getElementById("brandArc");
    if (btn) btn.innerHTML = isClassic ? "&#9889; Iron Man" : "&#9889; Stark HUD";
    if (arc) arc.textContent = isClassic ? "VH" : "MK85";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", isClassic ? "#060912" : "#080406");
  }
  function toggleHubUiTheme() {
    const next = document.body.classList.contains("theme-classic") ? "ironman" : "classic";
    try { localStorage.setItem("vh_ui_theme", next); } catch (e) {}
    applyHubUiTheme(next);
    showToast(next === "classic" ? "Switched to Classic Hub UI" : "Mark-85 Stark HUD Activated");
  }
  applyHubUiTheme((function () { try { return localStorage.getItem("vh_ui_theme") || "ironman"; } catch (e) { return "ironman"; } })());

  refreshAll(false);
  loadPresence();
  loadUpdateStatus(false);
  fetch("/api/anchor/latest").then(r => r.json()).then(a => { if (a && a.speech_text) { anchorCache = a; renderAnchor(a); } }).catch(() => {});
  setInterval(() => { refreshAll(false); loadPresence(); }, 10000);
</script>
</body>
</html>
"""


AMBIENT_LOUNGE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#000000">
<title>VickyHome 4K Ambient Lounge</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  html, body { width: 100%; height: 100%; overflow: hidden; background: #000; color: #F8FAFC; user-select: none; }
  #bgCanvas { position: fixed; inset: 0; width: 100%; height: 100%; display: block; }
  #clockPill {
    position: fixed; top: 24px; right: 28px; z-index: 20;
    background: rgba(5, 8, 18, 0.56); backdrop-filter: blur(10px);
    border: 1px solid rgba(255,255,255,0.16); border-radius: 16px;
    padding: 12px 20px; text-align: right; transition: opacity 0.3s;
  }
  #clockPill.hidden { opacity: 0; pointer-events: none; }
  #clkTime { font-size: 2.3rem; font-weight: 800; letter-spacing: 0.03em; font-variant-numeric: tabular-nums; }
  #clkSub { font-size: 0.9rem; color: #CBD5E1; margin-top: 2px; }
  #hud {
    position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%); z-index: 30;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 8px;
    background: rgba(8, 12, 24, 0.84); backdrop-filter: blur(14px);
    border: 1.5px solid rgba(56, 189, 248, 0.4); border-radius: 18px;
    padding: 10px 14px; max-width: 95vw; transition: opacity 0.35s;
  }
  body.idle #hud { opacity: 0; pointer-events: none; }
  body.idle { cursor: none; }
  .abtn {
    background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.18); color: #F8FAFC;
    border-radius: 11px; padding: 8px 13px; font-size: 0.88rem; font-weight: 700; cursor: pointer;
    text-decoration: none; white-space: nowrap;
  }
  .abtn:hover, .abtn:focus { border-color: #38BDF8; outline: none; }
  .abtn.active { background: #0C4A6E; border-color: #38BDF8; color: #7DD3FC; }
  .abtn.sound-on { background: #064E3B; border-color: #34D399; color: #A7F3D0; }
  #volSl { width: 88px; accent-color: #38BDF8; cursor: pointer; }
</style>
</head>
<body>
  <canvas id="bgCanvas"></canvas>

  <div id="clockPill">
    <div id="clkTime">--:--</div>
    <div id="clkSub">Thalavapalayam</div>
  </div>

  <div id="hud" onclick="event.stopPropagation()">
    <button class="abtn" id="sc-fireplace" onclick="setScene('fireplace')">&#128293; Fireplace (1)</button>
    <button class="abtn" id="sc-rain" onclick="setScene('rain')">&#127783; Monsoon (2)</button>
    <button class="abtn" id="sc-aurora" onclick="setScene('aurora')">&#127756; Aurora (3)</button>
    <button class="abtn" id="sc-fireworks" onclick="setScene('fireworks')">&#127878; 2027 Sky (4)</button>
    <button class="abtn" id="btnSound" onclick="toggleSound()">&#128263; Sound OFF (M)</button>
    <input type="range" id="volSl" min="5" max="100" value="55" oninput="setVol(this.value)" />
    <button class="abtn" onclick="toggleClock()">Clock (C)</button>
    <button class="abtn" onclick="dimWall()">Dim Wall</button>
    <button class="abtn" onclick="toggleFull()">Full (F)</button>
    <a class="abtn" href="/">Hub</a>
  </div>

<script>
  const cv = document.getElementById("bgCanvas");
  const ctx = cv.getContext("2d", { alpha: false });
  const params = new URLSearchParams(window.location.search);
  let scene = ["fireplace", "rain", "aurora", "fireworks"].includes(params.get("scene")) ? params.get("scene") : "fireplace";
  let W = 1280, H = 720, tSec = 0, lastTs = performance.now();
  let idleT = null, clockShown = true;

  // Procedural state arrays (zero GC churn)
  let embers = [], drops = [], streaks = [], stars = [], meteors = [], rockets = [], sparks = [];
  let lightningAlpha = 0, nextLightning = 5.0;

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    W = Math.min(1920, Math.max(640, Math.round(window.innerWidth * dpr)));
    H = Math.min(1080, Math.max(360, Math.round(window.innerHeight * dpr)));
    cv.width = W; cv.height = H;
    initParticles();
  }
  window.addEventListener("resize", resize);

  function initParticles() {
    embers = Array.from({length: 85}, () => ({
      x: W * (0.2 + Math.random() * 0.6), y: H * (0.65 + Math.random() * 0.35),
      vx: (Math.random() - 0.5) * 40, vy: -(35 + Math.random() * 95),
      r: 1.5 + Math.random() * 3.5, life: Math.random(), maxL: 1.5 + Math.random() * 2.5
    }));
    streaks = Array.from({length: 140}, () => ({
      x: Math.random() * W, y: Math.random() * H,
      len: 18 + Math.random() * 32, spd: 520 + Math.random() * 440, a: 0.14 + Math.random() * 0.25
    }));
    drops = Array.from({length: 48}, () => ({
      x: Math.random() * W, y: Math.random() * H,
      r: 2 + Math.random() * 4.5, spd: 12 + Math.random() * 38
    }));
    stars = Array.from({length: 180}, () => ({
      x: Math.random() * W, y: Math.random() * H * 0.85,
      r: 0.7 + Math.random() * 1.9, ph: Math.random() * 6.28, sp: 1 + Math.random() * 2.5
    }));
    meteors = []; rockets = []; sparks = [];
  }

  // ---------- Real-Time Procedural WebAudio Soundscapes (ZERO MP3 files!) ----------
  let ac = null, masterGain = null, soundOn = false, volume = 0.55;
  let activeNodes = [], fxInterval = null;

  function ensureAudio() {
    if (!ac) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return false;
      ac = new AC();
      masterGain = ac.createGain();
      masterGain.gain.value = volume;
      masterGain.connect(ac.destination);
    }
    if (ac.state === "suspended") ac.resume().catch(() => {});
    return true;
  }

  function stopSoundNodes() {
    clearInterval(fxInterval); fxInterval = null;
    activeNodes.forEach(n => { try { if (n.stop) n.stop(); n.disconnect(); } catch (e) {} });
    activeNodes = [];
  }

  function makeNoiseBuffer(type) {
    const len = ac.sampleRate * 3;
    const buf = ac.createBuffer(2, len, ac.sampleRate);
    for (let ch = 0; ch < 2; ch++) {
      const d = buf.getChannelData(ch);
      let last = 0;
      for (let i = 0; i < len; i++) {
        const w = Math.random() * 2 - 1;
        if (type === "brown") {
          last = (last + 0.02 * w) / 1.02;
          d[i] = last * 3.2;
        } else {
          last = last * 0.86 + w * 0.14;
          d[i] = last * 1.8;
        }
      }
    }
    return buf;
  }

  function startSceneAudio() {
    stopSoundNodes();
    if (!soundOn || !ensureAudio()) return;

    if (scene === "fireplace") {
      // Warm firebox rumble + random wood crackle pops
      const src = ac.createBufferSource();
      src.buffer = makeNoiseBuffer("brown"); src.loop = true;
      const lp = ac.createBiquadFilter(); lp.type = "lowpass"; lp.frequency.value = 260;
      const g = ac.createGain(); g.gain.value = 0.55;
      src.connect(lp); lp.connect(g); g.connect(masterGain); src.start();
      activeNodes.push(src, lp, g);
      fxInterval = setInterval(() => {
        if (!soundOn || !ac || Math.random() > 0.55) return;
        const o = ac.createOscillator(), cg = ac.createGain(), hp = ac.createBiquadFilter();
        o.type = "triangle"; o.frequency.setValueAtTime(900 + Math.random() * 2600, ac.currentTime);
        o.frequency.exponentialRampToValueAtTime(140, ac.currentTime + 0.035);
        hp.type = "highpass"; hp.frequency.value = 600;
        cg.gain.setValueAtTime(0.08 + Math.random() * 0.14, ac.currentTime);
        cg.gain.exponentialRampToValueAtTime(0.001, ac.currentTime + 0.04);
        o.connect(hp); hp.connect(cg); cg.connect(masterGain);
        o.start(); o.stop(ac.currentTime + 0.045);
      }, 170);
    } else if (scene === "rain") {
      // Monsoon rain bed + gentle distant thunder
      const src = ac.createBufferSource();
      src.buffer = makeNoiseBuffer("pink"); src.loop = true;
      const bp = ac.createBiquadFilter(); bp.type = "bandpass"; bp.frequency.value = 1100; bp.Q.value = 0.55;
      const g = ac.createGain(); g.gain.value = 0.48;
      src.connect(bp); bp.connect(g); g.connect(masterGain); src.start();
      activeNodes.push(src, bp, g);
    } else if (scene === "aurora") {
      // Deep space harmonic drone pad (C2, G2, D3, E3)
      [65.41, 98.0, 146.83, 164.81].forEach((freq, idx) => {
        const osc = ac.createOscillator(), lp = ac.createBiquadFilter(), g = ac.createGain();
        osc.type = idx % 2 === 0 ? "sine" : "triangle";
        osc.frequency.value = freq;
        lp.type = "lowpass"; lp.frequency.value = 340;
        g.gain.value = idx < 2 ? 0.14 : 0.07;
        osc.connect(lp); lp.connect(g); g.connect(masterGain); osc.start();
        activeNodes.push(osc, lp, g);
      });
    } else if (scene === "fireworks") {
      // Gentle night breeze bed + soft firework burst thumps triggered on explosion
      const src = ac.createBufferSource();
      src.buffer = makeNoiseBuffer("brown"); src.loop = true;
      const lp = ac.createBiquadFilter(); lp.type = "lowpass"; lp.frequency.value = 180;
      const g = ac.createGain(); g.gain.value = 0.2;
      src.connect(lp); lp.connect(g); g.connect(masterGain); src.start();
      activeNodes.push(src, lp, g);
    }
  }

  function playFireworkPop() {
    if (!soundOn || !ac) return;
    try {
      const o = ac.createOscillator(), g = ac.createGain();
      o.type = "sine";
      o.frequency.setValueAtTime(115 + Math.random() * 55, ac.currentTime);
      o.frequency.exponentialRampToValueAtTime(28, ac.currentTime + 0.28);
      g.gain.setValueAtTime(0.22, ac.currentTime);
      g.gain.exponentialRampToValueAtTime(0.001, ac.currentTime + 0.30);
      o.connect(g); g.connect(masterGain);
      o.start(); o.stop(ac.currentTime + 0.32);
    } catch (e) {}
  }

  function playThunder() {
    if (!soundOn || !ac) return;
    try {
      const src = ac.createBufferSource();
      src.buffer = makeNoiseBuffer("brown");
      const lp = ac.createBiquadFilter(); lp.type = "lowpass"; lp.frequency.value = 120;
      const g = ac.createGain();
      g.gain.setValueAtTime(0.01, ac.currentTime);
      g.gain.linearRampToValueAtTime(0.45, ac.currentTime + 0.4);
      g.gain.exponentialRampToValueAtTime(0.001, ac.currentTime + 2.6);
      src.connect(lp); lp.connect(g); g.connect(masterGain);
      src.start(); src.stop(ac.currentTime + 2.7);
    } catch (e) {}
  }

  function toggleSound() {
    soundOn = !soundOn;
    const b = document.getElementById("btnSound");
    b.textContent = soundOn ? "🔊 Sound ON (M)" : "🔇 Sound OFF (M)";
    b.classList.toggle("sound-on", soundOn);
    if (soundOn) startSceneAudio(); else stopSoundNodes();
  }
  function setVol(v) {
    volume = Math.max(0.05, Math.min(1.0, Number(v) / 100.0));
    if (masterGain && ac) masterGain.gain.setTargetAtTime(volume, ac.currentTime, 0.05);
  }

  // ---------- Scene Renderers ----------
  function drawFireplace(dt) {
    const bg = ctx.createRadialGradient(W * 0.5, H * 0.85, 20, W * 0.5, H * 0.65, W * 0.72);
    bg.addColorStop(0, "#4A1805"); bg.addColorStop(0.45, "#1E0902"); bg.addColorStop(1, "#050201");
    ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

    // Organic flickering flame tongues (additive blending)
    ctx.save();
    ctx.globalCompositeOperation = "lighter";
    const baseY = H * 0.90;
    for (let i = 0; i < 14; i++) {
      const norm = (i / 13) - 0.5;
      const cx = W * (0.5 + norm * 0.46) + Math.sin(tSec * (2.6 + i * 0.25) + i) * 18;
      const fh = H * (0.28 + 0.26 * (1 - Math.abs(norm) * 1.4) + 0.08 * Math.sin(tSec * (4.1 + i * 0.3)));
      const fw = W * (0.065 + 0.03 * Math.cos(tSec * 3.1 + i));
      const g = ctx.createRadialGradient(cx, baseY - fh * 0.22, fw * 0.1, cx, baseY - fh * 0.45, fh);
      g.addColorStop(0, "rgba(255, 245, 180, 0.65)");
      g.addColorStop(0.32, "rgba(255, 145, 20, 0.45)");
      g.addColorStop(0.7, "rgba(210, 45, 5, 0.20)");
      g.addColorStop(1, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.ellipse(cx, baseY - fh * 0.35, fw, fh * 0.65, Math.sin(tSec * 2 + i) * 0.12, 0, Math.PI * 2);
      ctx.fill();
    }

    // Glowing embers & rising sparks
    for (const e of embers) {
      e.x += (e.vx + Math.sin(tSec * 3 + e.y * 0.02) * 24) * dt;
      e.y += e.vy * dt;
      e.life += dt;
      if (e.life > e.maxL || e.y < H * 0.05) {
        e.x = W * (0.24 + Math.random() * 0.52); e.y = H * (0.84 + Math.random() * 0.12);
        e.vx = (Math.random() - 0.5) * 45; e.vy = -(40 + Math.random() * 105);
        e.life = 0; e.maxL = 1.4 + Math.random() * 2.4;
      }
      const alpha = Math.max(0, 1 - e.life / e.maxL);
      ctx.fillStyle = `rgba(255, ${180 + Math.floor(alpha * 70)}, 70, ${alpha * 0.85})`;
      ctx.beginPath(); ctx.arc(e.x, e.y, e.r * (0.4 + alpha * 0.6), 0, Math.PI * 2); ctx.fill();
    }
    ctx.restore();

    // Dark charred hearth logs silhouette at bottom
    ctx.fillStyle = "#0D0502";
    ctx.beginPath();
    ctx.ellipse(W * 0.5, H * 0.96, W * 0.34, H * 0.065, 0, 0, Math.PI * 2);
    ctx.fill();
  }

  function drawRain(dt) {
    nextLightning -= dt;
    if (nextLightning <= 0) {
      lightningAlpha = 0.42;
      nextLightning = 7 + Math.random() * 11;
      playThunder();
    }
    lightningAlpha = Math.max(0, lightningAlpha - dt * 1.4);

    const bg = ctx.createLinearGradient(0, 0, 0, H);
    bg.addColorStop(0, "#040A17"); bg.addColorStop(0.55, "#0B192E"); bg.addColorStop(1, "#050B14");
    ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
    if (lightningAlpha > 0.01) {
      ctx.fillStyle = `rgba(186, 230, 253, ${lightningAlpha})`;
      ctx.fillRect(0, 0, W, H);
    }

    // Soft distant monsoon bokeh city lights
    for (let i = 0; i < 8; i++) {
      const bx = W * (0.1 + i * 0.115), by = H * (0.68 + Math.sin(i * 2.1) * 0.09);
      const rg = ctx.createRadialGradient(bx, by, 2, bx, by, W * 0.045);
      rg.addColorStop(0, i % 2 === 0 ? "rgba(251, 191, 36, 0.16)" : "rgba(56, 189, 248, 0.14)");
      rg.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = rg; ctx.fillRect(bx - W * 0.05, by - W * 0.05, W * 0.1, W * 0.1);
    }

    // Diagonal wind-driven monsoon rain streaks
    ctx.lineWidth = 1.4;
    for (const s of streaks) {
      s.x -= s.spd * 0.14 * dt; s.y += s.spd * dt;
      if (s.y > H + 30) { s.y = -30; s.x = Math.random() * (W + 150); }
      ctx.strokeStyle = `rgba(186, 230, 253, ${s.a})`;
      ctx.beginPath(); ctx.moveTo(s.x, s.y); ctx.lineTo(s.x + s.len * 0.14, s.y - s.len); ctx.stroke();
    }

    // Glistening glass window raindrops
    for (const d of drops) {
      d.y += d.spd * dt;
      d.x += Math.sin(tSec + d.y * 0.02) * 3 * dt;
      if (d.y > H + 10) { d.y = -10; d.x = Math.random() * W; }
      ctx.fillStyle = "rgba(224, 242, 254, 0.28)";
      ctx.beginPath(); ctx.ellipse(d.x, d.y, d.r * 0.8, d.r * 1.3, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = "rgba(255, 255, 255, 0.65)";
      ctx.beginPath(); ctx.arc(d.x - d.r * 0.25, d.y - d.r * 0.35, d.r * 0.25, 0, Math.PI * 2); ctx.fill();
    }
  }

  function drawAurora(dt) {
    const bg = ctx.createLinearGradient(0, 0, 0, H);
    bg.addColorStop(0, "#020612"); bg.addColorStop(0.65, "#061529"); bg.addColorStop(1, "#030712");
    ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

    // Twinkling stars
    for (const st of stars) {
      const a = 0.35 + 0.65 * Math.abs(Math.sin(tSec * st.sp + st.ph));
      ctx.fillStyle = `rgba(241, 245, 249, ${a})`;
      ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2); ctx.fill();
    }

    // Flowing Northern Lights ribbons
    ctx.save();
    ctx.globalCompositeOperation = "lighter";
    const bands = [
      { col1: "rgba(16, 185, 129, 0.30)", col2: "rgba(56, 189, 248, 0.0)", yBase: H * 0.34, amp: 55, freq: 0.0024, spd: 0.55 },
      { col1: "rgba(56, 189, 248, 0.24)", col2: "rgba(139, 92, 246, 0.0)", yBase: H * 0.42, amp: 70, freq: 0.0018, spd: -0.42 },
      { col1: "rgba(168, 85, 247, 0.20)", col2: "rgba(16, 185, 129, 0.0)", yBase: H * 0.28, amp: 45, freq: 0.0031, spd: 0.35 }
    ];
    for (const b of bands) {
      for (let x = 0; x <= W; x += 18) {
        const y = b.yBase + Math.sin(x * b.freq + tSec * b.spd) * b.amp + Math.cos(x * b.freq * 0.5 - tSec * 0.4) * 28;
        const hCol = H * 0.28 + Math.sin(x * 0.004 + tSec) * 45;
        const g = ctx.createLinearGradient(x, y - hCol * 0.4, x, y + hCol);
        g.addColorStop(0, "rgba(0,0,0,0)"); g.addColorStop(0.35, b.col1); g.addColorStop(1, b.col2);
        ctx.fillStyle = g; ctx.fillRect(x, y - hCol * 0.4, 20, hCol * 1.4);
      }
    }

    // Occasional shooting star
    if (Math.random() < 0.012 && meteors.length < 2) {
      meteors.push({ x: Math.random() * W * 0.8, y: Math.random() * H * 0.35, vx: 520, vy: 210, life: 0.65 });
    }
    meteors = meteors.filter(m => {
      m.x += m.vx * dt; m.y += m.vy * dt; m.life -= dt;
      ctx.strokeStyle = `rgba(255,255,255,${Math.max(0, m.life * 1.4)})`;
      ctx.lineWidth = 2; ctx.beginPath(); ctx.moveTo(m.x, m.y); ctx.lineTo(m.x - 65, m.y - 26); ctx.stroke();
      return m.life > 0;
    });
    ctx.restore();
  }

  function drawFireworks(dt) {
    ctx.fillStyle = "rgba(4, 7, 20, 0.22)";
    ctx.fillRect(0, 0, W, H);
    const cols = ["#FACC15", "#38BDF8", "#F472B6", "#34D399", "#FB923C", "#E879F9"];

    if (rockets.length < 4 && Math.random() < 0.045) {
      rockets.push({
        x: W * (0.12 + Math.random() * 0.76), y: H,
        ty: H * (0.14 + Math.random() * 0.42),
        vy: -(480 + Math.random() * 240),
        col: cols[Math.floor(Math.random() * cols.length)]
      });
    }
    rockets = rockets.filter(r => {
      r.y += r.vy * dt;
      ctx.strokeStyle = r.col; ctx.lineWidth = 2.5;
      ctx.beginPath(); ctx.moveTo(r.x, r.y); ctx.lineTo(r.x, r.y + 18); ctx.stroke();
      if (r.y <= r.ty) {
        playFireworkPop();
        const c2 = cols[Math.floor(Math.random() * cols.length)];
        for (let i = 0; i < 42; i++) {
          const ang = (Math.PI * 2 * i) / 42 + (Math.random() - 0.5) * 0.12;
          const sp = 75 + Math.random() * 210;
          sparks.push({ x: r.x, y: r.y, vx: Math.cos(ang) * sp, vy: Math.sin(ang) * sp, col: i % 2 ? r.col : c2, life: 1.1 + Math.random() * 0.7, maxL: 1.8 });
        }
        return false;
      }
      return true;
    });
    sparks = sparks.filter(p => {
      p.x += p.vx * dt; p.y += p.vy * dt; p.vy += 120 * dt; p.vx *= 0.985; p.life -= dt;
      const a = Math.max(0, p.life / p.maxL);
      ctx.globalAlpha = a; ctx.fillStyle = p.col;
      ctx.beginPath(); ctx.arc(p.x, p.y, 2.5, 0, Math.PI * 2); ctx.fill();
      ctx.globalAlpha = 1;
      return p.life > 0;
    });
  }

  function loop(now) {
    const dt = Math.min(0.05, (now - lastTs) / 1000);
    lastTs = now; tSec += dt;
    if (scene === "fireplace") drawFireplace(dt);
    else if (scene === "rain") drawRain(dt);
    else if (scene === "aurora") drawAurora(dt);
    else drawFireworks(dt);
    requestAnimationFrame(loop);
  }

  function setScene(s) {
    scene = s;
    document.querySelectorAll(".abtn[id^='sc-']").forEach(b => b.classList.toggle("active", b.id === "sc-" + s));
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, W, H);
    if (soundOn) startSceneAudio();
    wakeHud();
  }
  function toggleClock() { clockShown = !clockShown; document.getElementById("clockPill").classList.toggle("hidden", !clockShown); }
  function toggleFull() {
    if (!document.fullscreenElement) (document.documentElement.requestFullscreen || (() => {})).call(document.documentElement);
    else if (document.exitFullscreen) document.exitFullscreen();
  }
  function dimWall() {
    fetch("/api/cinema/cmd", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ action: "cinema_mode", payload: {} }) }).catch(() => {});
  }
  function wakeHud() {
    document.body.classList.remove("idle");
    clearTimeout(idleT);
    idleT = setTimeout(() => document.body.classList.add("idle"), 4200);
  }
  function tickClock() {
    const d = new Date();
    document.getElementById("clkTime").textContent = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }
  function loadWeather() {
    fetch("/api/overview").then(r => r.json()).then(o => {
      const t = o.dashboard && o.dashboard.weather && o.dashboard.weather.temp;
      const c = o.dashboard && o.dashboard.weather && (o.dashboard.weather.cond || o.dashboard.weather.condition || "");
      if (t) document.getElementById("clkSub").textContent = "Thalavapalayam • " + t + (c ? (" " + c) : "");
    }).catch(() => {});
  }

  document.addEventListener("mousemove", wakeHud);
  document.addEventListener("click", wakeHud);
  document.addEventListener("keydown", e => {
    wakeHud();
    if (e.key === "1") setScene("fireplace");
    else if (e.key === "2") setScene("rain");
    else if (e.key === "3") setScene("aurora");
    else if (e.key === "4") setScene("fireworks");
    else if (e.key.toLowerCase() === "m") toggleSound();
    else if (e.key.toLowerCase() === "c") toggleClock();
    else if (e.key.toLowerCase() === "f") toggleFull();
    else if (e.key === "Escape") window.location.href = "/";
  });

  resize();
  setScene(scene);
  tickClock(); loadWeather();
  setInterval(tickClock, 15000);
  setInterval(loadWeather, 300000);
  requestAnimationFrame(loop);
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
            if path in ("/ambient", "/ambient/"):
                self._send_bytes(AMBIENT_LOUNGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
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
            if path == "/api/anchor/latest":
                with backend._anchor_lock:
                    cached = backend._anchor_cache or {}
                self._send_json(cached)
                return
            if path == "/api/presence/status":
                cip = self.client_address[0] if self.client_address else ""
                self._send_json(backend.get_presence_status(client_ip=cip))
                return
            if path == "/api/security/status":
                self._send_json(backend.security_status())
                return
            if path.startswith("/api/security/snap/"):
                fname = urllib.parse.unquote(path[len("/api/security/snap/"):])
                raw, code, err = backend.security_snapshot_image(fname)
                if raw is None:
                    self._send_json({"ok": False, "error": err or "Snapshot not found"}, status=code or 404)
                    return
                self._send_bytes(raw, "image/jpeg", status=200, cache="no-store")
                return
            if path == "/api/update/status":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                do_fetch = (q.get("fetch") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(backend.get_update_status(fetch=do_fetch))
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
            if path == "/api/anchor/briefing":
                self._send_json(backend.generate_morning_briefing(force=bool(data.get("force", False))))
                return
            if path == "/api/presence/add":
                ok, msg = backend.add_presence_member(
                    data.get("name", ""),
                    mac=data.get("mac", ""),
                    ip=data.get("ip", ""),
                    welcome_banner=bool(data.get("welcome_banner", True)),
                )
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/presence/remove":
                ok, msg = backend.remove_presence_member(data.get("id", ""))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 400)
                return
            if path == "/api/presence/test_welcome":
                ok, msg = backend.trigger_welcome_test(data.get("name", "Vicky"))
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 502)
                return
            if path == "/api/presence/settings":
                ok, msg, sett = backend.update_presence_settings(data)
                self._send_json({"ok": ok, "status": msg, "settings": sett}, status=200 if ok else 400)
                return
            if path == "/api/security/arm":
                ok, msg, _ = backend.security_arm(reason=str(data.get("reason") or "hub"), who=str(data.get("who") or ""))
                self._send_json({"ok": ok, "armed": ok, "status": msg}, status=200 if ok else 409)
                return
            if path == "/api/security/disarm":
                ok, msg, _ = backend.security_disarm(reason=str(data.get("reason") or "hub"), who=str(data.get("who") or ""))
                self._send_json({"ok": ok, "armed": False, "status": msg}, status=200 if ok else 502)
                return
            if path == "/api/security/snapshot":
                ok, payload, status = backend.security_snapshot_capture()
                self._send_json(payload, status=status)
                return
            if path == "/api/update/run":
                ok, msg = backend.start_server_update()
                self._send_json({"ok": ok, "status": msg}, status=200 if ok else 409)
                return
            if path == "/api/update/ack":
                self._send_json({"ok": backend.ack_update_notice()})
                return
            self._send_json({"error": "Not found"}, status=404)

    return HubHandler


def main():
    cfg = load_conf()
    host = cfg.get("HOST", "0.0.0.0")
    port = int(cfg.get("PORT", "80"))
    backend = HubBackend(cfg)
    backend.start_presence_monitor()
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
