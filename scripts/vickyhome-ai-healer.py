#!/usr/bin/env python3
"""VickyHome AI Auto-Healer (v3.1) - Safe self-healing guardian using Free AI models.

Runs every 5 minutes via systemd timer (0 MB idle RAM on a 1 GB Atom server).
- Layer 1: Deterministic health checks (services, dashboard, cinema, RAM, swap, CPU temp, disk, DNS).
- Layer 2: Multi-provider FREE AI diagnosis (Google Gemini Free -> Groq Free -> OpenRouter Free)
           with automatic offline SRE rule-engine fallback when offline or unconfigured.
- Layer 3: Strict allowlist action executor (NEVER executes arbitrary shell commands from AI),
           with per-action cooldowns, anti-loop caps, and post-heal verification.
- Layer 4: Automatic Telegram notifications reusing /etc/vickyhome-tgbot.conf.
"""

import argparse
import datetime
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HEALER_VERSION = "3.1"

CONF_PATH = "/etc/vickyhome-ai-healer.conf"
TGBOT_CONF_PATH = "/etc/vickyhome-tgbot.conf"
DASH_CONF_PATH = "/home/vicky/dashboard_config.json"
STATE_DIR = "/var/lib/vickyhome-ai-healer"
STATE_FILE = os.path.join(STATE_DIR, "state.json")
LOG_FILE = "/var/log/vickyhome-ai-healer.log"

# Prefer IPv4 for outbound HTTPS (tailscale0 advertises IPv6 even when ISP IPv6 is unreachable)
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_first_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    res = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
    v4 = [r for r in res if r[0] == socket.AF_INET]
    return v4 if v4 else res


socket.getaddrinfo = _ipv4_first_getaddrinfo

# Immutable allowlist of services the auto-healer is permitted to monitor & restart.
# Intentionally EXCLUDES ssh, wicd, NetworkManager, systemd-*, lightdm so remote access is never risked.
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

ALLOWED_STATIC_ACTIONS = (
    "restart_dashboard",
    "clear_caches",
    "trim_logs_and_tmp",
    "cool_cpu",
    "notify_only",
)

DEFAULT_CONFIG = {
    "AUTO_HEAL": "1",
    "AI_PROVIDER_ORDER": "gemini,groq,openrouter",
    "GEMINI_API_KEY": "",
    "GEMINI_MODEL": "gemini-2.5-flash",
    "GROQ_API_KEY": "",
    "GROQ_MODEL": "openai/gpt-oss-20b",
    "OPENROUTER_API_KEY": "",
    "OPENROUTER_MODEL": "openrouter/free",
    "MIN_AVAIL_RAM_MB": "95",
    "MAX_SWAP_PCT": "80",
    "WARN_DISK_PCT": "85",
    "CRIT_DISK_PCT": "92",
    "WARN_TEMP_C": "82",
    "CRIT_TEMP_C": "88",
    "MAX_LOAD_5M": "3.5",
    "ACTION_COOLDOWN_SEC": "1800",
    "MAX_ACTIONS_PER_HOUR": "4",
    "ALERT_COOLDOWN_SEC": "1800",
}


def log_line(msg, log_path=LOG_FILE):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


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


def load_config(conf_path=CONF_PATH, tg_conf_path=TGBOT_CONF_PATH):
    cfg = dict(DEFAULT_CONFIG)
    # Inherit free AI keys from /etc/vickyhome-tgbot.conf if already configured there
    tg_kv = parse_kv_file(tg_conf_path)
    for k in ("GEMINI_API_KEY", "GEMINI_MODEL", "GROQ_API_KEY", "OPENROUTER_API_KEY"):
        if tg_kv.get(k):
            cfg[k] = tg_kv[k]
    cfg.update({k: v for k, v in parse_kv_file(conf_path).items() if v != "" or k not in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY")})
    return cfg


def load_state(state_file=STATE_FILE):
    default_st = {
        "last_check_ts": 0,
        "last_status": "unknown",
        "last_provider": "none",
        "action_timestamps": {},
        "recent_actions": [],
        "last_alert_ts": 0,
        "last_alert_sig": "",
        "cpu_cooled": False,
        "history": [],
    }
    if not os.path.isfile(state_file):
        return default_st
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            default_st.update(data)
    except Exception:
        pass
    return default_st


def save_state(state, state_file=STATE_FILE):
    try:
        os.makedirs(os.path.dirname(state_file), mode=0o755, exist_ok=True)
        tmp = state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.chmod(tmp, 0o644)
        os.replace(tmp, state_file)
    except Exception:
        pass


def scrub_secrets(text):
    """Remove tokens, passwords, keys, and auth headers before sending logs to any external AI."""
    if not text:
        return ""
    s = str(text)
    patterns = [
        (r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[^\s\"']+", r"\1[REDACTED]"),
        (r"(?i)(token|password|passwd|secret|api[_-]?key)\s*[:=]\s*[^\s&\"',;]+", r"\1=[REDACTED]"),
        (r"\b\d{8,11}:[A-Za-z0-9_-]{30,50}\b", "[TG_TOKEN_REDACTED]"),
        (r"\bAIza[0-9A-Za-z_-]{30,45}\b", "[GEMINI_KEY_REDACTED]"),
        (r"\bgsk_[0-9A-Za-z_-]{20,80}\b", "[GROQ_KEY_REDACTED]"),
        (r"\bsk-or-[0-9A-Za-z_-]{20,90}\b", "[OPENROUTER_KEY_REDACTED]"),
    ]
    for pat, rep in patterns:
        s = re.sub(pat, rep, s)
    return s


def run_cmd(cmd, timeout=10):
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def _read_meminfo():
    vals = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    vals[parts[0].rstrip(":")] = int(parts[1])
    except Exception:
        pass
    total_mb = vals.get("MemTotal", 0) // 1024
    avail_mb = vals.get("MemAvailable", vals.get("MemFree", 0)) // 1024
    swap_total = vals.get("SwapTotal", 0) // 1024
    swap_free = vals.get("SwapFree", 0) // 1024
    swap_used = max(0, swap_total - swap_free)
    swap_pct = round((swap_used * 100.0 / swap_total), 1) if swap_total > 0 else 0.0
    return {
        "total_mb": total_mb,
        "avail_mb": avail_mb,
        "swap_total_mb": swap_total,
        "swap_used_mb": swap_used,
        "swap_pct": swap_pct,
    }


def _read_cpu_temp():
    temps = []
    try:
        base = "/sys/class/thermal"
        if os.path.isdir(base):
            for entry in sorted(os.listdir(base)):
                if entry.startswith("thermal_zone"):
                    tp = os.path.join(base, entry, "temp")
                    try:
                        raw = int(open(tp, "r").read().strip())
                        c = raw / 1000.0 if raw > 200 else float(raw)
                        if 5.0 <= c <= 125.0:
                            temps.append(round(c, 1))
                    except Exception:
                        pass
    except Exception:
        pass
    return max(temps) if temps else None


def _read_loadavg():
    try:
        parts = open("/proc/loadavg", "r").read().split()
        return float(parts[0]), float(parts[1]), float(parts[2])
    except Exception:
        return 0.0, 0.0, 0.0


def _read_disk(path="/"):
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, total - free)
        pct = round((used * 100.0 / total), 1) if total > 0 else 0.0
        return {
            "total_gb": round(total / (1024.0 ** 3), 1),
            "free_gb": round(free / (1024.0 ** 3), 1),
            "used_pct": pct,
        }
    except Exception:
        return {"total_gb": 0.0, "free_gb": 0.0, "used_pct": 0.0}


def _check_dashboard_health(dash_conf_path=DASH_CONF_PATH):
    rc_pg, out_pg, _ = run_cmd(["pgrep", "-f", "python3 /home/vicky/newdash25.py"], timeout=5)
    running = rc_pg == 0 and bool(out_pg)
    api_ok = False
    api_err = ""
    tok = "home8765"
    try:
        with open(dash_conf_path, "r", encoding="utf-8") as f:
            dcfg = json.load(f)
            tok = dcfg.get("phone_control", {}).get("token", "home8765")
    except Exception:
        pass
    try:
        req = urllib.request.Request(f"http://127.0.0.1:8765/api/status?token={urllib.parse.quote(str(tok))}")
        with urllib.request.urlopen(req, timeout=5) as r:
            api_ok = (r.status == 200)
    except Exception as e:
        api_err = str(e)
    return {"running": running, "api_ok": api_ok, "error": api_err}


def _check_cinema_health():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8096/api/health", timeout=5) as r:
            return r.status == 200, ""
    except Exception as e:
        return False, str(e)


def _service_is_enabled(svc):
    rc, out, _ = run_cmd(["systemctl", "is-enabled", f"{svc}.service"], timeout=5)
    return rc == 0 and out.strip() in ("enabled", "static", "enabled-runtime")


def _service_is_active(svc):
    rc, out, _ = run_cmd(["systemctl", "is-active", f"{svc}.service"], timeout=5)
    return rc == 0 and out.strip() == "active"


def _service_error_tail(svc, lines=12):
    _, out, _ = run_cmd(["journalctl", "-u", f"{svc}.service", "-n", str(lines), "--no-pager"], timeout=6)
    return scrub_secrets(out[-1200:])


def collect_health_snapshot(cfg):
    mem = _read_meminfo()
    temp_c = _read_cpu_temp()
    l1, l5, l15 = _read_loadavg()
    disk = _read_disk("/")

    min_ram = float(cfg.get("MIN_AVAIL_RAM_MB", 95))
    max_swap = float(cfg.get("MAX_SWAP_PCT", 80))
    warn_disk = float(cfg.get("WARN_DISK_PCT", 85))
    crit_disk = float(cfg.get("CRIT_DISK_PCT", 92))
    warn_temp = float(cfg.get("WARN_TEMP_C", 82))
    crit_temp = float(cfg.get("CRIT_TEMP_C", 88))
    max_load = float(cfg.get("MAX_LOAD_5M", 3.5))

    anomalies = []
    services_status = {}
    error_logs = {}

    for svc in ALLOWED_RESTART_SERVICES:
        enabled = _service_is_enabled(svc)
        active = _service_is_active(svc)
        services_status[svc] = "active" if active else ("down" if enabled else "disabled")
        if enabled and not active:
            anomalies.append({
                "type": "service_down",
                "target": svc,
                "severity": "critical" if svc in ("AdGuardHome", "tailscaled", "vickyhome-telegram-bot") else "warn",
                "detail": f"Enabled service {svc}.service is not active",
            })
            error_logs[svc] = _service_error_tail(svc, lines=12)

    # Cinema HTTP check if service is active
    if services_status.get("vickyhome-cinema") == "active":
        cin_ok, cin_err = _check_cinema_health()
        if not cin_ok:
            anomalies.append({
                "type": "service_unresponsive",
                "target": "vickyhome-cinema",
                "severity": "warn",
                "detail": f"vickyhome-cinema HTTP :8096 failed: {cin_err[:120]}",
            })

    # Wall dashboard check (only if start_dashboard.sh or newdash25.py exists)
    dash_health = {"running": False, "api_ok": False, "error": ""}
    if os.path.isfile("/home/vicky/newdash25.py"):
        dash_health = _check_dashboard_health()
        if not dash_health["running"] or not dash_health["api_ok"]:
            anomalies.append({
                "type": "dashboard_unhealthy",
                "target": "newdash25.py",
                "severity": "warn",
                "detail": f"Dashboard running={dash_health['running']} api_ok={dash_health['api_ok']} ({dash_health['error'][:100]})",
            })
            try:
                with open("/home/vicky/dash.log", "r", encoding="utf-8", errors="replace") as f:
                    error_logs["dashboard"] = scrub_secrets("".join(f.readlines()[-12:])[-1000:])
            except Exception:
                pass

    if mem["total_mb"] > 0 and mem["avail_mb"] < min_ram:
        anomalies.append({
            "type": "low_ram",
            "target": "memory",
            "severity": "critical" if mem["avail_mb"] < 60 else "warn",
            "detail": f"Available RAM critically low: {mem['avail_mb']} MB / {mem['total_mb']} MB",
        })

    if mem["swap_total_mb"] > 0 and mem["swap_pct"] >= max_swap:
        anomalies.append({
            "type": "high_swap",
            "target": "swap",
            "severity": "warn",
            "detail": f"Swap usage high: {mem['swap_pct']}% ({mem['swap_used_mb']}/{mem['swap_total_mb']} MB)",
        })

    if disk["used_pct"] >= warn_disk:
        anomalies.append({
            "type": "high_disk",
            "target": "/",
            "severity": "critical" if disk["used_pct"] >= crit_disk else "warn",
            "detail": f"Root disk usage high: {disk['used_pct']}% ({disk['free_gb']} GB free)",
        })

    if temp_c is not None and temp_c >= warn_temp:
        anomalies.append({
            "type": "high_temp",
            "target": "cpu",
            "severity": "critical" if temp_c >= crit_temp else "warn",
            "detail": f"CPU temperature high: {temp_c} C",
        })

    if l5 >= max_load:
        anomalies.append({
            "type": "high_load",
            "target": "cpu",
            "severity": "warn",
            "detail": f"5-min CPU load average elevated: {l5:.2f}",
        })

    return {
        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "hostname": socket.gethostname(),
        "mem": mem,
        "temp_c": temp_c,
        "load": {"1m": l1, "5m": l5, "15m": l15},
        "disk": disk,
        "services": services_status,
        "dashboard": dash_health,
        "anomalies": anomalies,
        "error_logs": error_logs,
    }


def validate_actions(raw_actions):
    """Strict security gate: ONLY allowlisted actions may pass; reject anything unsafe."""
    approved = []
    rejected = []
    seen = set()
    for act in (raw_actions or []):
        s = str(act or "").strip()
        if not s:
            continue
        if s in ALLOWED_STATIC_ACTIONS:
            if s not in seen:
                approved.append(s)
                seen.add(s)
        elif s.startswith("restart_service:"):
            svc = s.split(":", 1)[1].strip()
            if svc in ALLOWED_RESTART_SERVICES:
                norm = f"restart_service:{svc}"
                if norm not in seen:
                    approved.append(norm)
                    seen.add(norm)
            else:
                rejected.append(s)
        else:
            rejected.append(s)
    return approved, rejected


def _extract_json_obj(raw_text):
    if not raw_text:
        return None
    txt = str(raw_text).strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt).strip()
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", txt)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _build_ai_prompt(snapshot):
    allowed_list = list(ALLOWED_STATIC_ACTIONS) + [f"restart_service:{s}" for s in ALLOWED_RESTART_SERVICES]
    compact = {
        "hostname": snapshot["hostname"],
        "hardware": "Lenovo S10e Debian 10 32-bit Atom, 992MB RAM + 512MB zram0",
        "mem": snapshot["mem"],
        "temp_c": snapshot["temp_c"],
        "load": snapshot["load"],
        "disk": snapshot["disk"],
        "services": snapshot["services"],
        "dashboard": snapshot["dashboard"],
        "anomalies": snapshot["anomalies"],
        "error_logs": snapshot["error_logs"],
    }
    return (
        "You are a careful Linux SRE auto-healer for a 1 GB RAM home server.\n"
        "Analyze the telemetry snapshot and return ONLY valid JSON with keys:\n"
        '  "severity": "ok" | "warn" | "critical",\n'
        '  "root_cause": "1-2 short plain-English sentences",\n'
        '  "actions": [list of zero or more actions strictly from ALLOWED_ACTIONS],\n'
        '  "advice": "1 short human follow-up tip"\n'
        "Rules:\n"
        "- ONLY choose actions from ALLOWED_ACTIONS. Never invent shell commands.\n"
        "- If healthy (no anomalies), set severity='ok' and actions=[].\n"
        "- For unresponsive/down services, pick 'restart_service:<name>'.\n"
        "- For hung/stopped dashboard, pick 'restart_dashboard'.\n"
        "- For low RAM, pick 'clear_caches'. For high disk, pick 'trim_logs_and_tmp'. For high temp, pick 'cool_cpu'.\n"
        f"ALLOWED_ACTIONS: {json.dumps(allowed_list)}\n"
        f"TELEMETRY: {json.dumps(compact)}"
    )


def _call_gemini(prompt, api_key, model="gemini-2.5-flash", timeout=15):
    models_to_try = [model] if model else ["gemini-2.5-flash"]
    for fb_m in ("gemini-flash-lite-latest", "gemini-2.0-flash", "gemini-flash-latest"):
        if fb_m not in models_to_try:
            models_to_try.append(fb_m)
    last_err = ""
    for mdl in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(mdl)}:generateContent?key={urllib.parse.quote(api_key)}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 400,
                "responseMimeType": "application/json",
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            txt = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = _extract_json_obj(txt)
            if parsed:
                return parsed, f"Gemini ({mdl})"
        except Exception as e:
            last_err = str(e)
    raise RuntimeError(last_err or "Gemini returned invalid JSON")


def _call_openai_compat(prompt, endpoint, api_key, model, label, extra_headers=None, timeout=15):
    payload = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 400,
        "messages": [
            {"role": "system", "content": "You are a strict Linux SRE auto-healer. Reply with valid JSON only."},
            {"role": "user", "content": prompt},
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": f"VickyHome-AI-Healer/{HEALER_VERSION}",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    txt = data["choices"][0]["message"]["content"]
    parsed = _extract_json_obj(txt)
    if not parsed:
        raise RuntimeError(f"{label} returned non-JSON")
    return parsed, f"{label} ({model})"


def offline_sre_diagnose(snapshot):
    """Deterministic zero-key fallback SRE engine: always works even if internet or free AI APIs are down."""
    anomalies = snapshot.get("anomalies") or []
    if not anomalies:
        return {
            "severity": "ok",
            "root_cause": "All monitored services, memory, CPU temperature, and disk are healthy.",
            "actions": [],
            "advice": "No action needed.",
            "provider": "Local SRE Engine",
        }

    actions = []
    causes = []
    sev = "warn"
    for a in anomalies:
        if a.get("severity") == "critical":
            sev = "critical"
        causes.append(a.get("detail", a.get("type", "anomaly")))
        t = a.get("type")
        tgt = a.get("target")
        if t in ("service_down", "service_unresponsive") and tgt in ALLOWED_RESTART_SERVICES:
            actions.append(f"restart_service:{tgt}")
        elif t == "dashboard_unhealthy":
            actions.append("restart_dashboard")
        elif t in ("low_ram", "high_swap"):
            actions.append("clear_caches")
        elif t == "high_disk":
            actions.append("trim_logs_and_tmp")
        elif t == "high_temp":
            actions.append("cool_cpu")

    if not actions:
        actions = ["notify_only"]

    return {
        "severity": sev,
        "root_cause": "; ".join(causes[:3]),
        "actions": actions,
        "advice": "Check Telegram alert details or add a free Gemini/Groq/OpenRouter key in /etc/vickyhome-ai-healer.conf for AI root-cause analysis.",
        "provider": "Local SRE Engine (offline fallback)",
    }


def diagnose_with_ai(snapshot, cfg):
    prompt = _build_ai_prompt(snapshot)
    order = [p.strip().lower() for p in cfg.get("AI_PROVIDER_ORDER", "gemini,groq,openrouter").split(",") if p.strip()]
    errors = []

    for prov in order:
        try:
            if prov == "gemini" and cfg.get("GEMINI_API_KEY"):
                res, label = _call_gemini(prompt, cfg["GEMINI_API_KEY"], cfg.get("GEMINI_MODEL", "gemini-2.5-flash"))
                res["provider"] = label
                return res
            if prov == "groq" and cfg.get("GROQ_API_KEY"):
                g_models = [cfg.get("GROQ_MODEL", "openai/gpt-oss-20b")]
                for gm in ("openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"):
                    if gm not in g_models:
                        g_models.append(gm)
                g_err = ""
                for gm in g_models:
                    try:
                        res, label = _call_openai_compat(
                            prompt,
                            "https://api.groq.com/openai/v1/chat/completions",
                            cfg["GROQ_API_KEY"],
                            gm,
                            "Groq Free",
                        )
                        res["provider"] = label
                        return res
                    except Exception as ge:
                        g_err = str(ge)
                raise RuntimeError(g_err or "Groq failed")
            if prov == "openrouter" and cfg.get("OPENROUTER_API_KEY"):
                res, label = _call_openai_compat(
                    prompt,
                    "https://openrouter.ai/api/v1/chat/completions",
                    cfg["OPENROUTER_API_KEY"],
                    cfg.get("OPENROUTER_MODEL", "openrouter/free"),
                    "OpenRouter Free",
                    extra_headers={"HTTP-Referer": "https://github.com/techtrainer20/Homeserver_2026", "X-Title": "VickyHome AI Healer"},
                )
                res["provider"] = label
                return res
        except Exception as e:
            errors.append(f"{prov}: {scrub_secrets(str(e))[:120]}")

    fb = offline_sre_diagnose(snapshot)
    if errors:
        fb["provider_errors"] = errors
    return fb


def _set_cpu_governor(gov):
    changed = 0
    try:
        base = "/sys/devices/system/cpu"
        for name in os.listdir(base):
            if re.match(r"^cpu[0-9]+$", name):
                gp = os.path.join(base, name, "cpufreq", "scaling_governor")
                if os.path.isfile(gp):
                    with open(gp, "w", encoding="utf-8") as f:
                        f.write(gov + "\n")
                    changed += 1
    except Exception:
        pass
    return changed > 0


def execute_action(action, dry_run=False):
    """Execute one strictly pre-validated allowlisted action and return (ok, detail)."""
    if action == "notify_only":
        return True, "Alert-only (no system change)"
    if dry_run:
        return True, f"DRY-RUN would execute {action}"

    if action.startswith("restart_service:"):
        svc = action.split(":", 1)[1]
        if svc not in ALLOWED_RESTART_SERVICES:
            return False, f"Blocked unsafe service {svc}"
        rc, _, err = run_cmd(["systemctl", "restart", f"{svc}.service"], timeout=25)
        time.sleep(2)
        active = _service_is_active(svc)
        return (rc == 0 and active), (f"{svc} restarted & active" if active else f"{svc} restart failed: {err[:100]}")

    if action == "restart_dashboard":
        run_cmd(["pkill", "-9", "-f", "python3 /home/vicky/newdash25.py"], timeout=5)
        time.sleep(8)
        dh = _check_dashboard_health()
        return (dh["running"] and dh["api_ok"]), f"Dashboard running={dh['running']} api_ok={dh['api_ok']}"

    if action == "clear_caches":
        run_cmd(["sync"], timeout=10)
        try:
            with open("/proc/sys/vm/drop_caches", "w", encoding="utf-8") as f:
                f.write("3\n")
            mem = _read_meminfo()
            return True, f"Dropped kernel caches (available RAM now {mem['avail_mb']} MB)"
        except Exception as e:
            return False, f"drop_caches failed: {e}"

    if action == "trim_logs_and_tmp":
        run_cmd(["journalctl", "--vacuum-size=20M"], timeout=15)
        run_cmd(["apt-get", "clean"], timeout=15)
        run_cmd(["find", "/tmp", "-maxdepth", "2", "-type", "f", "-mtime", "+1", "-delete"], timeout=15)
        for lf in ("/var/log/tailscale-autoheal.log", "/var/log/usb_auto_mount.log", "/var/log/filebrowser-watchdog.log", "/var/log/boot.log", LOG_FILE):
            try:
                if os.path.isfile(lf) and os.path.getsize(lf) > 3 * 1024 * 1024:
                    with open(lf, "r", encoding="utf-8", errors="replace") as f:
                        tail = f.readlines()[-200:]
                    with open(lf, "w", encoding="utf-8") as f:
                        f.writelines(tail)
            except Exception:
                pass
        d = _read_disk("/")
        return True, f"Cleaned caches/logs (disk now {d['used_pct']}%, {d['free_gb']} GB free)"

    if action == "cool_cpu":
        ok = _set_cpu_governor("powersave")
        return ok, ("Switched CPU governor to powersave until cooled" if ok else "Could not change CPU governor")

    return False, f"Unknown action: {action}"


def execute_allowlisted_plan(actions, state, cfg, dry_run=False, now_ts=None):
    now = float(now_ts if now_ts is not None else time.time())
    cooldown = int(cfg.get("ACTION_COOLDOWN_SEC", 1800))
    max_per_hr = int(cfg.get("MAX_ACTIONS_PER_HOUR", 4))

    approved, rejected = validate_actions(actions)
    recent = [t for t in (state.get("recent_actions") or []) if (now - float(t)) < 3600]
    ts_map = dict(state.get("action_timestamps") or {})

    results = []
    for bad in rejected:
        log_line(f"BLOCKED_UNSAFE_ACTION: {bad}")
        results.append({"action": bad, "status": "blocked_unsafe", "detail": "Rejected by strict allowlist"})

    for act in approved:
        if act == "notify_only":
            results.append({"action": act, "status": "ok", "detail": "Notify only"})
            continue
        last_t = float(ts_map.get(act, 0))
        if (now - last_t) < cooldown:
            wait_m = int((cooldown - (now - last_t)) // 60) + 1
            results.append({"action": act, "status": "cooldown", "detail": f"Skipped (cooldown {wait_m}m left)"})
            continue
        if len(recent) >= max_per_hr:
            results.append({"action": act, "status": "rate_limited", "detail": f"Skipped (max {max_per_hr} heals/hour reached)"})
            continue

        ok, detail = execute_action(act, dry_run=dry_run)
        if not dry_run:
            ts_map[act] = now
            recent.append(now)
            if act == "cool_cpu" and ok:
                state["cpu_cooled"] = True
        results.append({"action": act, "status": "healed" if ok else "failed", "detail": detail})
        log_line(f"ACTION {act} -> {'OK' if ok else 'FAIL'}: {detail}")

    state["action_timestamps"] = ts_map
    state["recent_actions"] = recent[-20:]
    return results


def send_telegram_alert(text, tg_conf_path=TGBOT_CONF_PATH):
    tg = parse_kv_file(tg_conf_path)
    token = tg.get("BOT_TOKEN", "")
    chat_id = tg.get("ALLOWED_CHAT_ID", "")
    if not token or not chat_id:
        return False, "Telegram config not configured"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text[:3900]}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200, ""
    except Exception as e:
        return False, str(e)


def format_report_message(snapshot, diagnosis, exec_results):
    anomalies = snapshot.get("anomalies") or []
    sev = str(diagnosis.get("severity", "ok")).upper()
    icon = "✅" if not anomalies else ("🚨" if sev == "CRITICAL" else "⚠️")
    lines = [
        f"{icon} VickyHome AI Health Guard (v{HEALER_VERSION})",
        f"Host: {snapshot['hostname']} | {snapshot['timestamp']}",
        f"RAM: {snapshot['mem']['avail_mb']}/{snapshot['mem']['total_mb']} MB avail | Swap: {snapshot['mem']['swap_pct']}%",
        f"CPU: {snapshot['temp_c']}°C | Load: {snapshot['load']['5m']:.2f} | Disk: {snapshot['disk']['used_pct']}% ({snapshot['disk']['free_gb']} GB free)",
        f"Brain: {diagnosis.get('provider', 'Local SRE Engine')}",
    ]
    if anomalies:
        lines.append("")
        lines.append("Detected Issues:")
        for a in anomalies[:5]:
            lines.append(f"• {a['detail']}")
    if diagnosis.get("root_cause"):
        lines.append("")
        lines.append(f"Diagnosis: {diagnosis['root_cause']}")
    if exec_results:
        lines.append("")
        lines.append("Auto-Heal Actions:")
        for r in exec_results:
            lines.append(f"• {r['action']} [{r['status']}]: {r['detail']}")
    if diagnosis.get("advice"):
        lines.append("")
        lines.append(f"Tip: {diagnosis['advice']}")
    return "\n".join(lines)


def configured_providers(cfg):
    out = []
    if cfg.get("GEMINI_API_KEY"):
        out.append(f"Gemini ({cfg.get('GEMINI_MODEL', 'gemini-2.5-flash')})")
    if cfg.get("GROQ_API_KEY"):
        out.append(f"Groq ({cfg.get('GROQ_MODEL', 'llama-3.3-70b-versatile')})")
    if cfg.get("OPENROUTER_API_KEY"):
        out.append(f"OpenRouter ({cfg.get('OPENROUTER_MODEL', 'openrouter/free')})")
    out.append("Local SRE Fallback (always on)")
    return out


def main():
    ap = argparse.ArgumentParser(description="VickyHome Safe AI Auto-Healer")
    ap.add_argument("--check-only", action="store_true", help="Run health check without executing heal actions or sending alerts")
    ap.add_argument("--force-ai", action="store_true", help="Always query configured free AI even when healthy")
    ap.add_argument("--json", action="store_true", help="Output JSON summary")
    ap.add_argument("--report", action="store_true", help="Show recent auto-heal history and configured providers")
    ap.add_argument("--config", default=CONF_PATH, help="Path to config file")
    args = ap.parse_args()

    cfg = load_config(args.config)
    state = load_state()

    if args.report:
        provs = configured_providers(cfg)
        hist = state.get("history") or []
        out = [
            f"VickyHome AI Auto-Healer v{HEALER_VERSION}",
            f"Auto-Heal Mode: {'ON (safe allowlist)' if cfg.get('AUTO_HEAL') == '1' else 'ALERT-ONLY'}",
            f"AI Chain: {' -> '.join(provs)}",
            f"Last Check: {datetime.datetime.fromtimestamp(state['last_check_ts']).strftime('%Y-%m-%d %H:%M:%S') if state.get('last_check_ts') else 'never'} ({state.get('last_status', 'unknown')})",
        ]
        if hist:
            out.append("\nRecent Events:")
            for h in hist[-6:]:
                out.append(f"• {h.get('ts')} [{h.get('severity')}] {h.get('summary')} ({h.get('provider')})")
        else:
            out.append("\nRecent Events: None (server has stayed healthy!)")
        print("\n".join(out))
        return 0

    snapshot = collect_health_snapshot(cfg)
    anomalies = snapshot["anomalies"]

    # Restore normal 'ondemand' governor once CPU has cooled back below 74 C
    if state.get("cpu_cooled") and snapshot["temp_c"] is not None and snapshot["temp_c"] <= 74.0:
        if _set_cpu_governor("ondemand"):
            state["cpu_cooled"] = False
            log_line(f"CPU cooled to {snapshot['temp_c']} C; restored ondemand governor")

    if not anomalies and not args.force_ai:
        diag = offline_sre_diagnose(snapshot)
        exec_results = []
        if not args.check_only:
            state["last_check_ts"] = int(time.time())
            state["last_status"] = "healthy"
            save_state(state)
        if args.json:
            print(json.dumps({"snapshot": snapshot, "diagnosis": diag, "results": exec_results}, indent=2))
        else:
            print(format_report_message(snapshot, diag, exec_results))
        return 0

    # Anomaly detected (or --force-ai requested) -> consult Free AI chain with offline fallback
    diag = diagnose_with_ai(snapshot, cfg)
    dry_run = args.check_only or (cfg.get("AUTO_HEAL", "1") != "1")
    exec_results = []
    if anomalies:
        exec_results = execute_allowlisted_plan(diag.get("actions") or [], state, cfg, dry_run=dry_run)

    msg = format_report_message(snapshot, diag, exec_results)

    if not args.check_only:
        now_ts = time.time()
        state["last_check_ts"] = int(now_ts)
        state["last_status"] = "healthy" if not anomalies else ("healed" if any(r["status"] == "healed" for r in exec_results) else "abnormal")
        state["last_provider"] = diag.get("provider", "Local SRE Engine")
        if anomalies:
            sig = "|".join(sorted(f"{a['type']}:{a['target']}" for a in anomalies))
            alert_cd = int(cfg.get("ALERT_COOLDOWN_SEC", 1800))
            did_heal = any(r["status"] in ("healed", "failed") for r in exec_results)
            if did_heal or sig != state.get("last_alert_sig") or (now_ts - float(state.get("last_alert_ts", 0))) >= alert_cd:
                send_telegram_alert(msg)
                state["last_alert_ts"] = int(now_ts)
                state["last_alert_sig"] = sig
            hist = list(state.get("history") or [])
            hist.append({
                "ts": snapshot["timestamp"],
                "severity": diag.get("severity", "warn"),
                "provider": diag.get("provider", "Local SRE Engine"),
                "summary": "; ".join(a["detail"] for a in anomalies[:2]),
                "actions": [f"{r['action']}:{r['status']}" for r in exec_results],
            })
            state["history"] = hist[-25:]
            log_line(f"ANOMALY [{diag.get('provider')}]: {diag.get('root_cause')}")
        save_state(state)

    if args.json:
        print(json.dumps({"snapshot": snapshot, "diagnosis": diag, "results": exec_results}, indent=2))
    else:
        print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
