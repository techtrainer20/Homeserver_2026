#!/usr/bin/env python3
"""Automated verification suite for homeserver_2026 v1.5."""

import ast
import importlib.util
import json
import os
import py_compile
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name, path, stub_missing=False):
    import sys

    stubs_added = []
    if stub_missing:
        for mod_name in ("PIL", "PIL.Image", "PIL.ImageTk", "PIL.ImageOps", "PIL.ImageEnhance", "PIL.ImageFilter", "requests", "requests.adapters", "urllib3", "urllib3.util", "urllib3.util.retry", "feedparser", "tkinter"):
            if mod_name not in sys.modules:
                try:
                    __import__(mod_name)
                except Exception:
                    stub = types.ModuleType(mod_name)
                    if mod_name == "PIL.Image":
                        class _Resampling:
                            LANCZOS = 1
                        stub.Resampling = _Resampling
                    elif mod_name == "requests":
                        class _Session:
                            def __init__(self):
                                self.headers = {}
                            def mount(self, *a, **kw):
                                pass
                        stub.Session = _Session
                    elif mod_name == "requests.adapters":
                        class _HTTPAdapter:
                            def __init__(self, *a, **kw):
                                pass
                        stub.HTTPAdapter = _HTTPAdapter
                    elif mod_name == "urllib3.util.retry":
                        class _Retry:
                            def __init__(self, *a, **kw):
                                pass
                        stub.Retry = _Retry
                    elif mod_name == "tkinter":
                        stub.Canvas = object
                        stub.Frame = object
                        stub.Label = object
                    sys.modules[mod_name] = stub
                    stubs_added.append(mod_name)
        if "PIL" in sys.modules and "PIL.Image" in sys.modules:
            sys.modules["PIL"].Image = sys.modules["PIL.Image"]
            sys.modules["PIL"].ImageTk = sys.modules.get("PIL.ImageTk")
            sys.modules["PIL"].ImageOps = sys.modules.get("PIL.ImageOps")
            sys.modules["PIL"].ImageEnhance = sys.modules.get("PIL.ImageEnhance")
            sys.modules["PIL"].ImageFilter = sys.modules.get("PIL.ImageFilter")

    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSyntaxAndBMP(unittest.TestCase):
    def test_python_files_compile(self):
        targets = [
            REPO_ROOT / "dashboard" / "newdash25.py",
            REPO_ROOT / "telegram-bot" / "vickyhome-telegram-bot.py",
            REPO_ROOT / "telegram-bot" / "vickyhome-auth-alert.py",
        ]
        for path in targets:
            py_compile.compile(str(path), doraise=True)

    def test_dashboard_is_strictly_bmp(self):
        src = (REPO_ROOT / "dashboard" / "newdash25.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        non_bmp = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for ch in node.value:
                    if ord(ch) > 0xFFFF:
                        non_bmp.append((getattr(node, "lineno", 0), hex(ord(ch))))
        self.assertEqual(non_bmp, [], f"Found non-BMP chars in newdash25.py: {non_bmp[:5]}")

    def test_example_config_json_valid(self):
        cfg_path = REPO_ROOT / "dashboard" / "dashboard_config.example.json"
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertIn("minimal_clock_screen", data["night_mode"])
        self.assertIn("cpu_temp_warn_c", data["alerts"])
        self.assertIn("ram_warn_percent", data["alerts"])
        self.assertIn("disk_warn_percent", data["alerts"])

    def test_linux_scripts_have_lf_endings_and_shebang(self):
        sh_files = [
            REPO_ROOT / "install.sh",
            REPO_ROOT / "dashboard" / "start_dashboard.sh",
            REPO_ROOT / "scripts" / "health_watchdog.sh",
            REPO_ROOT / "scripts" / "backup_configs.sh",
            REPO_ROOT / "scripts" / "update.sh",
        ]
        for p in sh_files:
            raw = p.read_bytes()
            self.assertTrue(raw.startswith(b"#!/bin/bash\n"), f"{p.name} must start with LF #!/bin/bash")
            self.assertNotIn(b"\r\n", raw, f"{p.name} contains CRLF line endings")


class TestDashboardAndRemoteV15(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls._orig_home = os.environ.get("HOME")
        cls._orig_userprofile = os.environ.get("USERPROFILE")
        os.environ["HOME"] = cls.tmpdir.name
        os.environ["USERPROFILE"] = cls.tmpdir.name

        cls.dash = _load_module("newdash25_v15", REPO_ROOT / "dashboard" / "newdash25.py", stub_missing=True)
        cls.bot = _load_module("tgbot_v15", REPO_ROOT / "telegram-bot" / "vickyhome-telegram-bot.py")
        cls.auth = _load_module("auth_v15", REPO_ROOT / "telegram-bot" / "vickyhome-auth-alert.py")

        # Point config/events/log paths into temp dir for isolated testing
        cls.dash.CONFIG_PATH = os.path.join(cls.tmpdir.name, "dashboard_config.json")
        cls.dash.EVENTS_PATH = os.path.join(cls.tmpdir.name, "dashboard_events.json")
        cls.dash.LOG_PATH = os.path.join(cls.tmpdir.name, "dash.log")
        cls.dash.CONFIG["phone_control"]["token"] = "TEST_SECRET_TOKEN_15"
        cls.dash.CONFIG["adguard"]["password"] = "SUPER_SECRET_AGH"
        cls.dash.save_config_atomic(cls.dash.CONFIG)
        cls.dash.log_msg("v1.5 test log line")

        cls.server = cls.dash._ThreadingHTTPServer(("127.0.0.1", 0), cls.dash.PhoneControlHandler)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        if cls._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = cls._orig_home
        if cls._orig_userprofile is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = cls._orig_userprofile
        cls.tmpdir.cleanup()

    def _req(self, path, method="GET", body=None, token="TEST_SECRET_TOKEN_15", use_header=False):
        headers = {}
        url = f"{self.base_url}{path}"
        if token is not None:
            if use_header:
                headers["X-Dash-Token"] = token
            else:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}token={token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read().decode("utf-8")

    def test_versions(self):
        self.assertEqual(self.dash.DASHBOARD_VERSION, "1.5")
        self.assertEqual(self.bot.BOT_VERSION, "1.5")
        self.assertEqual(self.auth.AUTH_ALERT_VERSION, "1.5")

    def test_deep_merge_config_preserves_nested_defaults(self):
        merged = self.dash.deep_merge_config(
            self.dash.DEFAULT_CONFIG,
            {"night_mode": {"start_hour": 22}, "alerts": {"battery_low_threshold": 15}},
        )
        self.assertEqual(merged["night_mode"]["start_hour"], 22)
        self.assertIn("minimal_clock_screen", merged["night_mode"])
        self.assertEqual(merged["alerts"]["battery_low_threshold"], 15)
        self.assertEqual(merged["alerts"]["cpu_temp_warn_c"], 75.0)

    def test_compute_health_score(self):
        ok_score, ok_grade, ok_issues = self.dash.compute_health_score(
            {"cpu_temp": 48.0, "ram_percent": 42.0, "disk_percent": 50.0, "inet_ping": "12ms", "services": {"AGH": True, "BOT": True}}
        )
        self.assertEqual(ok_score, 100)
        self.assertEqual(ok_grade, "OPTIMAL")
        self.assertEqual(ok_issues, [])

        bad_score, bad_grade, bad_issues = self.dash.compute_health_score(
            {"cpu_temp": 84.0, "ram_percent": 96.0, "disk_percent": 96.0, "inet_ping": "Offline", "services": {"AGH": False, "BOT": True}}
        )
        self.assertLess(bad_score, 40)
        self.assertEqual(bad_grade, "CRITICAL")
        self.assertGreaterEqual(len(bad_issues), 4)

    def test_remote_auth_and_pwa_endpoints(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/api/status", token="WRONG_TOKEN")
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        code, ctype, svg = self._req("/icon.svg", token=None)
        self.assertEqual(code, 200)
        self.assertIn("svg", ctype)
        self.assertIn("<svg", svg)

        code, _, manifest_raw = self._req("/manifest.json", use_header=True)
        self.assertEqual(code, 200)
        manifest = json.loads(manifest_raw)
        self.assertIn("1.5", manifest["name"])

        code, _, html = self._req("/")
        self.assertEqual(code, 200)
        self.assertIn("Wall Dashboard Control v1.5", html)
        self.assertIn("switchTab('cfg')", html)

    def test_remote_health_status_and_redacted_config(self):
        code, _, raw_h = self._req("/api/health", use_header=True)
        self.assertEqual(code, 200)
        h = json.loads(raw_h)
        self.assertEqual(h["version"], "1.5")
        self.assertIn("score", h)

        code, _, raw_c = self._req("/api/config", use_header=True)
        self.assertEqual(code, 200)
        cfg = json.loads(raw_c)["config"]
        self.assertEqual(cfg["phone_control"]["token"], "***REDACTED***")
        self.assertEqual(cfg["adguard"]["password"], "***REDACTED***")

        code, _, raw_p = self._req(
            "/api/config",
            method="POST",
            body={"location_name": "Karur", "theme": "oled", "night_mode": {"minimal_clock_screen": True}},
            use_header=True,
        )
        self.assertEqual(code, 200)
        self.assertIn("Saved", json.loads(raw_p)["status"])
        self.assertEqual(self.dash.CONFIG["location_name"], "Karur")
        self.assertEqual(self.dash.CONFIG["phone_control"]["token"], "TEST_SECRET_TOKEN_15")
        self.assertTrue(self.dash.CONFIG["night_mode"]["minimal_clock_screen"])

    def test_remote_events_crud_and_alerts_logs(self):
        code, _, res = self._req(
            "/api/events/add",
            method="POST",
            body={"title": "Server Anniversary", "date": "2027-01-15"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(res)["count"], 1)

        _, _, ev_raw = self._req("/api/events")
        evs = json.loads(ev_raw)
        self.assertEqual(len(evs["events"]), 1)
        self.assertEqual(evs["events"][0]["title"], "Server Anniversary")

        code, _, del_res = self._req("/api/events/delete", method="POST", body={"index": 0})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(del_res)["count"], 0)

        code, _, al_res = self._req(
            "/api/alert/security",
            method="POST",
            body={"kind": "SECURITY", "message": "PERSON DETECTED (1)", "priority": "urgent", "duration": 60},
        )
        self.assertEqual(code, 200)
        _, _, logs_raw = self._req("/api/logs")
        logs = json.loads(logs_raw)
        self.assertTrue(any("PERSON DETECTED" in a["message"] for a in logs["alerts"]))
        self.assertTrue(any("v1.5 test log line" in ln for ln in logs["lines"]))

    def test_telegram_bot_dashboard_commands_e2e(self):
        bot_cfg = {"DASH_URL": self.base_url, "DASH_TOKEN": "TEST_SECRET_TOKEN_15"}
        self.assertIn("Wall Dashboard v1.5", self.bot.cmd_dash(bot_cfg))
        self.assertIn("Health Score:", self.bot.cmd_health(bot_cfg))
        self.assertIn("Switched to slide 3", self.bot.cmd_slide(bot_cfg, "system"))
        self.assertIn("Theme set to OLED", self.bot.cmd_theme(bot_cfg, "oled"))
        self.assertIn("Banner displayed", self.bot.cmd_banner(bot_cfg, "!Intruder test"))
        self.assertIn("Brightness set to 70%", self.bot.cmd_brightness(bot_cfg, "70"))
        self.assertIn("Timer started", self.bot.cmd_timer(bot_cfg, "5"))
        self.assertIn("Timer canceled", self.bot.cmd_timer(bot_cfg, "cancel"))
        self.assertIn("Night Clock ON", self.bot.cmd_night(bot_cfg, "on"))

    def test_telegram_security_schedule(self):
        sched = self.bot.parse_security_schedule("23:00-06:00")
        self.assertEqual(sched, (23 * 60, 6 * 60))
        self.assertTrue(self.bot.is_in_schedule(23 * 60 + 30, *sched))
        self.assertTrue(self.bot.is_in_schedule(2 * 60, *sched))
        self.assertFalse(self.bot.is_in_schedule(14 * 60, *sched))
        self.assertIsNone(self.bot.parse_security_schedule("invalid"))

    def test_auth_alert_helpers(self):
        self.assertEqual(self.auth.classify_ip("127.0.0.1"), "Localhost")
        self.assertEqual(self.auth.classify_ip("100.88.12.34"), "Tailscale VPN")
        self.assertEqual(self.auth.classify_ip("192.168.1.50"), "Home LAN")
        self.assertEqual(self.auth.classify_ip("8.8.8.8"), "EXTERNAL INTERNET")
        self.assertIsNotNone(self.auth.RE_SSH_OK.search("sshd[123]: Accepted publickey for vicky from 192.168.1.50 port 5555"))
        self.assertIsNotNone(self.auth.RE_SSH_FAIL.search("sshd[123]: Failed password for invalid user admin from 203.0.113.9 port 4444"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
