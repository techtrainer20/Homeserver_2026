#!/usr/bin/env python3
"""Automated verification suite for homeserver_2026 v2.0 (Dashboard, Remote, Bot, Auth & Projector Cinema)."""

import ast
import datetime
import importlib.util
import json
import os
import py_compile
import shutil
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name, path, stub_missing=False):
    import sys

    if stub_missing:
        for mod_name in (
            "PIL", "PIL.Image", "PIL.ImageTk", "PIL.ImageOps", "PIL.ImageEnhance", "PIL.ImageFilter",
            "requests", "requests.adapters", "urllib3", "urllib3.util", "urllib3.util.retry",
            "feedparser", "tkinter",
        ):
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
            REPO_ROOT / "cinema" / "vickyhome-cinema.py",
            REPO_ROOT / "hub" / "vickyhome-hub.py",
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


class TestFullStackV19(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls._orig_home = os.environ.get("HOME")
        cls._orig_userprofile = os.environ.get("USERPROFILE")
        os.environ["HOME"] = cls.tmpdir.name
        os.environ["USERPROFILE"] = cls.tmpdir.name
        cls._orig_proxies = {k: os.environ.pop(k, None) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"

        cls.dash = _load_module("newdash25_v19", REPO_ROOT / "dashboard" / "newdash25.py", stub_missing=True)
        cls.cinema = _load_module("cinema_v19", REPO_ROOT / "cinema" / "vickyhome-cinema.py")
        cls.bot = _load_module("tgbot_v19", REPO_ROOT / "telegram-bot" / "vickyhome-telegram-bot.py")
        cls.auth = _load_module("auth_v19", REPO_ROOT / "telegram-bot" / "vickyhome-auth-alert.py")

        # 1. Start isolated Dashboard Phone Remote server
        cls.dash.CONFIG_PATH = os.path.join(cls.tmpdir.name, "dashboard_config.json")
        cls.dash.EVENTS_PATH = os.path.join(cls.tmpdir.name, "dashboard_events.json")
        cls.dash.LOG_PATH = os.path.join(cls.tmpdir.name, "dash.log")
        cls.dash.CONFIG["phone_control"]["token"] = "TEST_SECRET_TOKEN_19"
        cls.dash.CONFIG["adguard"]["password"] = "SUPER_SECRET_AGH"
        cls.dash.save_config_atomic(cls.dash.CONFIG)
        cls.dash.log_msg("v1.9 test log line")

        cls.server = cls.dash._ThreadingHTTPServer(("127.0.0.1", 0), cls.dash.PhoneControlHandler)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

        # 2. Set up isolated Projector Cinema library + HTTP server
        cls.media_dir = Path(cls.tmpdir.name) / "shared"
        (cls.media_dir / "Movies").mkdir(parents=True)
        (cls.media_dir / "USB-Drive").mkdir(parents=True)
        (cls.media_dir / "Oppo find x9").mkdir(parents=True)
        (cls.media_dir / "Movies" / "Interstellar.2014.mp4").write_bytes(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 10)
        (cls.media_dir / "Movies" / "Interstellar.2014.en.srt").write_text(
            "1\n00:00:01,500 --> 00:00:04,250\nStay!<script>alert(1)</script>\n",
            encoding="utf-8",
        )
        (cls.media_dir / "USB-Drive" / "Vacation_Clip.mkv").write_bytes(b"MKVDATA" * 40)
        (cls.media_dir / "Oppo find x9" / "VID_20260901_120000.mp4").write_bytes(b"CLIPDATA" * 20)

        cin_cfg = {
            "HOST": "127.0.0.1",
            "PORT": "0",
            "MEDIA_ROOT": str(cls.media_dir),
            "STATE_DIR": os.path.join(cls.tmpdir.name, "cinema_state"),
            "CACHE_DIR": os.path.join(cls.tmpdir.name, "cinema_cache"),
            "DASH_URL": cls.base_url,
            "DASH_TOKEN": "TEST_SECRET_TOKEN_19",
            "POSTER_FETCH_ENABLED": "0",
        }
        cls.cin_engine = cls.cinema.CinemaEngine(cin_cfg)
        cls.cin_engine.has_ffmpeg = False  # deterministic SVG fallback test
        cls.cin_server = cls.cinema._ThreadingCinemaServer(
            ("127.0.0.1", 0), cls.cinema.make_cinema_handler(cls.cin_engine)
        )
        cls.cin_port = cls.cin_server.server_address[1]
        cls.cin_url = f"http://127.0.0.1:{cls.cin_port}"
        cls.cin_thread = threading.Thread(target=cls.cin_server.serve_forever, daemon=True)
        cls.cin_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.cin_server.shutdown()
        cls.cin_server.server_close()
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
        for k, v in cls._orig_proxies.items():
            if v is not None:
                os.environ[k] = v
        cls.tmpdir.cleanup()

    def _req(self, path, method="GET", body=None, token="TEST_SECRET_TOKEN_19", use_header=False, base=None, extra_headers=None):
        headers = dict(extra_headers or {})
        url = f"{base or self.base_url}{path}"
        if token is not None and base is None:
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
            return r.status, dict(r.headers), r.read()

    def test_versions(self):
        self.assertEqual(self.dash.DASHBOARD_VERSION, "4.1")
        self.assertEqual(self.cinema.CINEMA_VERSION, "2.0")
        self.assertEqual(self.bot.BOT_VERSION, "3.0")
        self.assertEqual(self.auth.AUTH_ALERT_VERSION, "2.0")

    def test_event_celebration_and_2027_fireworks(self):
        # Normal day -> None (0% CPU)
        self.assertIsNone(self.dash.detect_active_celebration([], now=datetime.datetime(2026, 12, 16, 14, 0), override_mode="auto"))

        # Christmas 2026
        xmas = self.dash.detect_active_celebration([], now=datetime.datetime(2026, 12, 25, 10, 0))
        self.assertEqual(xmas["key"], "christmas")
        self.assertEqual(xmas["theme"]["effect"], "snow")

        # New Year's Eve 2026 live countdown to 2027
        nye = self.dash.detect_active_celebration([], now=datetime.datetime(2026, 12, 31, 23, 55, 0))
        self.assertEqual(nye["key"], "newyear")
        self.assertIn("COUNTDOWN TO 2027: 00h 05m 00s", nye["greeting"])
        self.assertEqual(nye["theme"]["effect"], "fireworks")

        # New Year's Day 2027 fireworks
        nyd = self.dash.detect_active_celebration([], now=datetime.datetime(2027, 1, 1, 0, 1, 0))
        self.assertEqual(nyd["key"], "newyear")
        self.assertIn("HAPPY NEW YEAR 2027!", nyd["greeting"])

        # Pongal & Republic Day
        self.assertEqual(self.dash.detect_active_celebration([], now=datetime.datetime(2027, 1, 15, 9, 0))["key"], "pongal")
        self.assertEqual(self.dash.detect_active_celebration([], now=datetime.datetime(2027, 1, 26, 9, 0))["key"], "tricolor")

        # Custom events from dashboard_events.json (Diwali & Birthday)
        diwali = self.dash.detect_active_celebration(
            [{"title": "Deepavali 2027", "days_left": 0}],
            now=datetime.datetime(2027, 10, 29, 18, 0),
        )
        self.assertEqual(diwali["key"], "diwali")
        bday = self.dash.detect_active_celebration(
            [{"title": "Vicky Birthday", "days_left": 0}],
            now=datetime.datetime(2027, 5, 10, 9, 0),
        )
        self.assertEqual(bday["key"], "birthday")

        # Manual preview & off overrides
        prev = self.dash.detect_active_celebration([], now=datetime.datetime(2026, 12, 16, 14, 0), override_mode="newyear")
        self.assertEqual(prev["key"], "newyear")
        self.assertIn("2027", prev["greeting"])
        self.assertIsNone(self.dash.detect_active_celebration([], now=datetime.datetime(2027, 1, 1, 0, 1), override_mode="off"))

        # HTTP POST /api/celebration + Telegram /celebrate
        code, _, res_b = self._req("/api/celebration", method="POST", body={"mode": "newyear"})
        self.assertEqual(code, 200)
        self.assertIn("NEWYEAR", json.loads(res_b.decode("utf-8"))["status"])
        self.assertEqual(self.dash.STATE.celebration_mode, "newyear")

    def test_deep_merge_config_and_health_score(self):
        merged = self.dash.deep_merge_config(
            self.dash.DEFAULT_CONFIG,
            {"night_mode": {"start_hour": 22}, "alerts": {"battery_low_threshold": 15}},
        )
        self.assertEqual(merged["night_mode"]["start_hour"], 22)
        self.assertIn("minimal_clock_screen", merged["night_mode"])
        self.assertEqual(merged["alerts"]["cpu_temp_warn_c"], 75.0)

        ok_score, ok_grade, _ = self.dash.compute_health_score(
            {"cpu_temp": 48.0, "ram_percent": 42.0, "disk_percent": 50.0, "inet_ping": "12ms", "services": {"AGH": True}}
        )
        self.assertEqual((ok_score, ok_grade), (100, "OPTIMAL"))

        bad_score, bad_grade, _ = self.dash.compute_health_score(
            {"cpu_temp": 84.0, "ram_percent": 96.0, "disk_percent": 96.0, "inet_ping": "Offline", "services": {"AGH": False}}
        )
        self.assertLess(bad_score, 40)
        self.assertEqual(bad_grade, "CRITICAL")

    def test_remote_pwa_events_config_and_logs(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/api/status", token="WRONG_TOKEN")
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        code, _, html_b = self._req("/")
        html_s = html_b.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("Wall Dashboard Control v4.1", html_s)
        self.assertIn("Projector Cinema (:8096)", html_s)
        self.assertIn("Projector Remote (:8096)", html_s)
        self.assertIn("setRotationPaused(false)", html_s)
        self.assertIn("setRotationPaused(true)", html_s)

        _, _, r_pause = self._req("/api/rotate/set", method="POST", body={"paused": True})
        self.assertIn("paused", json.loads(r_pause.decode("utf-8"))["status"].lower())
        self.assertTrue(self.dash.STATE.rotation_paused)
        _, _, r_play = self._req("/api/rotate/set", method="POST", body={"paused": False})
        self.assertIn("playing", json.loads(r_play.decode("utf-8"))["status"].lower())
        self.assertFalse(self.dash.STATE.rotation_paused)

        _, _, raw_c = self._req("/api/config", use_header=True)
        cfg = json.loads(raw_c.decode("utf-8"))["config"]
        self.assertEqual(cfg["phone_control"]["token"], "***REDACTED***")
        self.assertEqual(cfg["adguard"]["password"], "***REDACTED***")

        self._req("/api/events/add", method="POST", body={"title": "Movie Night", "date": "2027-02-14"})
        _, _, ev_raw = self._req("/api/events")
        self.assertEqual(len(json.loads(ev_raw.decode("utf-8"))["events"]), 1)
        self._req("/api/events/delete", method="POST", body={"index": 0})

        self._req("/api/alert/security", method="POST", body={"kind": "SECURITY", "message": "MOTION TEST", "priority": "urgent"})
        _, _, logs_raw = self._req("/api/logs")
        logs = json.loads(logs_raw.decode("utf-8"))
        self.assertTrue(any("MOTION TEST" in a["message"] for a in logs["alerts"]))

    def test_cinema_library_streaming_subtitles_and_progress(self):
        # 1. Theater UI loads cleanly
        code, _, html_b = self._req("/", base=self.cin_url, token=None)
        html_s = html_b.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("VickyHome Cinema", html_s)
        self.assertIn("Open in VLC", html_s)
        self.assertIn("MX Player", html_s)

        # 2. Library scan separates Movies from Personal Clips, finds USB & .srt subtitles
        code, _, lib_b = self._req("/api/library?refresh=1", base=self.cin_url, token=None)
        self.assertEqual(code, 200)
        lib = json.loads(lib_b.decode("utf-8"))
        self.assertEqual(lib["total"], 3)
        self.assertEqual(lib["movies_count"], 2)
        self.assertEqual(lib["clips_count"], 1)
        self.assertEqual(len(lib["usb_movies"]), 1)
        movie = [i for i in lib["items"] if i["ext"] == "MP4" and not i["is_clip"]][0]
        self.assertEqual(movie["title"], "Interstellar (2014)")
        self.assertEqual(
            self.cinema.pretty_title("isaiDub.io_-_Collision_Course_2026_Original_1080p_HD.mp4"),
            "Collision Course (2026)",
        )
        self.assertEqual(
            self.cinema.pretty_title("Moviesda.Mobi_-_Sigma_2026_Original_1080p_HD_(3.6_GB).mp4"),
            "Sigma (2026)",
        )
        self.assertEqual(
            self.cinema.pretty_title("isaiDub.io_-_The_Raid_2026_Original_1080p_HD_1.5_GB_.mp4"),
            "The Raid (2026)",
        )
        self.assertEqual(len(movie["subtitles"]), 1)

        # 3. Byte-range streaming (206 Partial Content) & path traversal blocked (404)
        q_movie = urllib.parse.quote(movie["rel"])
        code, hdrs, chunk = self._req(
            f"/stream?path={q_movie}",
            base=self.cin_url,
            token=None,
            extra_headers={"Range": "bytes=10-19"},
        )
        self.assertEqual(code, 206)
        self.assertEqual(chunk, b"ABCDEFGHIJ")
        self.assertIn("bytes 10-19/360", hdrs.get("Content-Range", ""))

        with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
            self._req("/stream?path=../../etc/passwd", base=self.cin_url, token=None)
        self.assertEqual(ctx_trav.exception.code, 404)
        ctx_trav.exception.close()

        # 4. .srt -> WebVTT on-the-fly conversion (with script tag stripped)
        q_sub = urllib.parse.quote(movie["subtitles"][0]["rel"])
        code, hdrs, vtt_b = self._req(f"/subtitle?path={q_sub}", base=self.cin_url, token=None)
        vtt_s = vtt_b.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("WEBVTT", vtt_s)
        self.assertIn("00:00:01.500 --> 00:00:04.250", vtt_s)
        self.assertNotIn("<script>", vtt_s)

        # 5. .m3u playlist & fallback SVG thumbnail
        code, _, m3u_b = self._req(f"/playlist.m3u?path={q_movie}", base=self.cin_url, token=None)
        self.assertEqual(code, 200)
        self.assertIn("#EXTM3U", m3u_b.decode("utf-8"))

        code, hdrs, thumb_b = self._req(f"/thumb?path={q_movie}", base=self.cin_url, token=None)
        self.assertEqual(code, 200)
        self.assertIn("<svg", thumb_b.decode("utf-8"))

        # 5b. Automatic poster title/year parsing, mocked online poster cache & refresh endpoint
        self.assertEqual(self.cinema.split_title_and_year("The Odyssey (2026)"), ("The Odyssey", 2026))
        self.assertEqual(self.cinema.split_title_and_year("Sigma (2026)"), ("Sigma", 2026))
        orig_lookup = self.cinema._lookup_imdb_poster
        orig_http = self.cinema._http_get_bytes
        try:
            self.cin_engine.poster_fetch_enabled = True
            self.cinema._lookup_imdb_poster = lambda title, yr=None: {
                "url": "https://example.invalid/poster.jpg",
                "title": title,
                "year": yr,
                "cast": "Matthew McConaughey, Anne Hathaway",
                "source": "imdb",
            }
            self.cinema._http_get_bytes = lambda url, timeout=6, max_bytes=2000000: (b"\xff\xd8\xff\xe0" + b"J" * 2048, "image/jpeg")
            code, hdrs, poster_b = self._req(f"/thumb?path={q_movie}", base=self.cin_url, token=None)
            self.assertEqual(code, 200)
            self.assertTrue(poster_b.startswith(b"\xff\xd8"))
            meta = self.cin_engine.get_cached_meta("Interstellar (2014)")
            self.assertIn("Matthew McConaughey", meta.get("cast", ""))
            code_r, _, ref_b = self._req("/api/posters/refresh", method="POST", base=self.cin_url, token=None)
            self.assertEqual(code_r, 200)
            self.assertTrue(json.loads(ref_b.decode("utf-8"))["ok"])
        finally:
            self.cinema._lookup_imdb_poster = orig_lookup
            self.cinema._http_get_bytes = orig_http
            self.cin_engine.poster_fetch_enabled = False

        # 6. Watch progress persistence -> Continue Watching
        self._req(
            "/api/progress",
            method="POST",
            body={"path": movie["rel"], "position": 185.0, "duration": 3600.0},
            base=self.cin_url,
            token=None,
        )
        _, _, lib2_b = self._req("/api/library", base=self.cin_url, token=None)
        lib2 = json.loads(lib2_b.decode("utf-8"))
        self.assertEqual(len(lib2["continue_watching"]), 1)
        self.assertEqual(lib2["continue_watching"][0]["position"], 185.0)

        self._req("/api/progress/clear", method="POST", body={"path": movie["rel"]}, base=self.cin_url, token=None)
        _, _, lib3_b = self._req("/api/library", base=self.cin_url, token=None)
        self.assertEqual(len(json.loads(lib3_b.decode("utf-8"))["continue_watching"]), 0)

        # 7. Cinema Mode dims Wall Dashboard via real HTTP bridge
        code, _, cm_b = self._req(
            "/api/cinema_mode",
            method="POST",
            body={"enabled": True, "title": "Interstellar (2014)"},
            base=self.cin_url,
            token=None,
        )
        self.assertEqual(code, 200)
        cm = json.loads(cm_b.decode("utf-8"))
        self.assertTrue(cm["cinema_mode"])
        self.assertIn("wall screen dimmed", cm["status"])
        self.assertTrue(self.dash.STATE.night_sleep_toggle_req)

        # 8. v2.0 Phone Remote page, Favorites & Live Remote Command Queue
        code_rm, _, rm_html = self._req("/remote", base=self.cin_url, token=None)
        self.assertEqual(code_rm, 200)
        self.assertIn("Projector Remote", rm_html.decode("utf-8"))

        code_fv, _, fv_b = self._req("/api/favorites", method="POST", body={"path": movie["rel"]}, base=self.cin_url, token=None)
        self.assertEqual(code_fv, 200)
        self.assertTrue(json.loads(fv_b.decode("utf-8"))["favorite"])

        self._req("/api/remote/cmd", method="POST", body={"action": "play"}, base=self.cin_url, token=None)
        self._req("/api/remote/cmd", method="POST", body={"action": "pause"}, base=self.cin_url, token=None)
        _, _, poll_b = self._req("/api/remote/poll?after=0", base=self.cin_url, token=None)
        cmds = json.loads(poll_b.decode("utf-8"))["commands"]
        self.assertEqual([c["action"] for c in cmds[-2:]], ["play", "pause"])

        self._req("/api/remote/state", method="POST", body={"playing": True, "paused": False, "title": "Interstellar (2014)", "position": 42}, base=self.cin_url, token=None)
        _, _, st_b = self._req("/api/remote/state", base=self.cin_url, token=None)
        self.assertEqual(json.loads(st_b.decode("utf-8"))["title"], "Interstellar (2014)")

        # 9. 4K Clarity Engine (WebGL CAS + Split Compare + Stats HUD) & Zero-Loss Range Caching
        req_rng = urllib.request.Request(
            self.cin_url + "/stream?path=" + urllib.parse.quote(movie["rel"]),
            headers={"Range": "bytes=0-15"},
        )
        with urllib.request.urlopen(req_rng, timeout=5) as r_rng:
            self.assertEqual(r_rng.status, 206)
            body_s = r_rng.read()
            self.assertEqual(len(body_s), 16)
            self.assertTrue(r_rng.headers.get("ETag"))
            self.assertTrue(r_rng.headers.get("Last-Modified"))
            self.assertIn("max-age=", r_rng.headers.get("Cache-Control", ""))

        _, _, home_html = self._req("/", base=self.cin_url, token=None)
        home_txt = home_html.decode("utf-8")
        for marker in ("glCanvas", "initClarityGL", "toggleSplitCompare", "toggleStatsHud", "4K: Ultra", "FidelityFX CAS"):
            self.assertIn(marker, home_txt)
        rem_txt = rm_html.decode("utf-8")
        self.assertIn("4K Clarity Mode", rem_txt)
        self.assertIn("Split A/B", rem_txt)
        st_pic, _, pic_b = self._req("/api/remote/cmd", method="POST", body={"action": "pic_cycle"}, base=self.cin_url, token=None)
        self.assertEqual(st_pic, 200)
        self.assertIn("4K Clarity", json.loads(pic_b.decode("utf-8"))["status"])

    def test_telegram_bot_dashboard_and_cinema_e2e(self):
        bot_cfg = {
            "DASH_URL": self.base_url,
            "DASH_TOKEN": "TEST_SECRET_TOKEN_19",
            "CINEMA_URL": self.cin_url,
        }
        self.assertIn("Wall Dashboard v4.1", self.bot.cmd_dash(bot_cfg))
        self.assertIn("Health Score:", self.bot.cmd_health(bot_cfg))
        self.assertIn("NEWYEAR", self.bot.cmd_celebrate(bot_cfg, "newyear"))
        self.assertIn("AUTO", self.bot.cmd_celebrate(bot_cfg, "auto"))
        self.assertIn("paused", self.bot.cmd_pause(bot_cfg).lower())
        self.assertIn("playing", self.bot.cmd_play(bot_cfg).lower())
        self.assertIn("paused", self.bot.cmd_slide(bot_cfg, "pause").lower())
        self.assertIn("playing", self.bot.cmd_slide(bot_cfg, "play").lower())
        self.assertIn("Switched to slide 3", self.bot.cmd_slide(bot_cfg, "system"))
        self.assertIn("Theme set to OLED", self.bot.cmd_theme(bot_cfg, "oled"))
        self.assertIn("Banner displayed", self.bot.cmd_banner(bot_cfg, "!Movie starting"))
        self.assertIn("Brightness set to 65%", self.bot.cmd_brightness(bot_cfg, "65"))
        self.assertIn("Timer started", self.bot.cmd_timer(bot_cfg, "5"))
        self.assertIn("Timer canceled", self.bot.cmd_timer(bot_cfg, "cancel"))
        self.assertIn("Night Clock ON", self.bot.cmd_night(bot_cfg, "on"))
        self.assertIn("Projector Cinema v2.0", self.bot.cmd_cinema(bot_cfg, ""))
        self.assertIn("Play", self.bot.cmd_cinema(bot_cfg, "play"))
        self.assertIn("Pause", self.bot.cmd_cinema(bot_cfg, "pause"))
        self.assertIn("Cinema Mode OFF", self.bot.cmd_cinema(bot_cfg, "off"))

        dash_kb = json.dumps(self.bot.build_dash_keyboard())
        self.assertIn("dash:play", dash_kb)
        self.assertIn("dash:pause", dash_kb)
        self.assertIn("cel:newyear", dash_kb)
        self.assertIn("heal:check", dash_kb)
        cin_kb = json.dumps(self.bot.build_cinema_keyboard())
        self.assertIn("cin:play", cin_kb)
        self.assertIn("cin:pause", cin_kb)

    def test_ai_healer_safety_failover_and_cooldowns(self):
        healer = _load_module("ai_healer_test", REPO_ROOT / "scripts" / "vickyhome-ai-healer.py")

        # 1. Strict allowlist gate rejects dangerous or non-allowlisted actions
        approved, rejected = healer.validate_actions([
            "restart_service:vickyhome-cinema",
            "restart_service:ssh",
            "restart_service:wicd",
            "rm -rf /",
            "reboot",
            "clear_caches",
            "trim_logs_and_tmp",
            "cool_cpu",
            "restart_dashboard",
        ])
        self.assertEqual(approved, ["restart_service:vickyhome-cinema", "clear_caches", "trim_logs_and_tmp", "cool_cpu", "restart_dashboard"])
        self.assertEqual(rejected, ["restart_service:ssh", "restart_service:wicd", "rm -rf /", "reboot"])

        # 2. Secret scrubber strips all key formats before any external AI call
        raw_log = "Authorization: Bearer abc123 token=secret999 AIzaSyABCDEF1234567890123456789012345 gsk_secretgroqkey123456789012345 sk-or-v1-secretopenrouterkey1234567890"
        scrubbed = healer.scrub_secrets(raw_log)
        for leaked in ("abc123", "secret999", "AIzaSyABCDEF", "gsk_secretgroq", "sk-or-v1-secret"):
            self.assertNotIn(leaked, scrubbed)

        # 3. Markdown-fenced JSON parsing from LLMs
        parsed = healer._extract_json_obj('```json\n{"severity":"warn","root_cause":"High RAM","actions":["clear_caches"],"advice":"Monitor"}\n```')
        self.assertEqual(parsed["actions"], ["clear_caches"])

        # 4. Offline SRE fallback works when all API keys are empty
        fake_snap = {
            "timestamp": "2026-12-16 21:35:00",
            "hostname": "vickyhome",
            "mem": {"total_mb": 992, "avail_mb": 55, "swap_total_mb": 1487, "swap_used_mb": 200, "swap_pct": 13.4},
            "temp_c": 89.0,
            "load": {"1m": 1.2, "5m": 1.1, "15m": 0.9},
            "disk": {"total_gb": 145.0, "free_gb": 10.0, "used_pct": 93.1},
            "services": {"vickyhome-cinema": "down"},
            "dashboard": {"running": True, "api_ok": True, "error": ""},
            "anomalies": [
                {"type": "service_down", "target": "vickyhome-cinema", "severity": "warn", "detail": "cinema down"},
                {"type": "low_ram", "target": "memory", "severity": "critical", "detail": "RAM 55 MB"},
                {"type": "high_disk", "target": "/", "severity": "critical", "detail": "Disk 93%"},
                {"type": "high_temp", "target": "cpu", "severity": "critical", "detail": "Temp 89C"},
            ],
            "error_logs": {},
        }
        empty_cfg = dict(healer.DEFAULT_CONFIG)
        diag = healer.diagnose_with_ai(fake_snap, empty_cfg)
        self.assertEqual(diag["severity"], "critical")
        self.assertIn("restart_service:vickyhome-cinema", diag["actions"])
        self.assertIn("clear_caches", diag["actions"])
        self.assertIn("trim_logs_and_tmp", diag["actions"])
        self.assertIn("cool_cpu", diag["actions"])

        # 5. Cooldown + hourly anti-loop cap
        st = {"action_timestamps": {"clear_caches": 1000.0}, "recent_actions": [1100.0]}
        res = healer.execute_allowlisted_plan(["clear_caches", "reboot"], st, {"ACTION_COOLDOWN_SEC": "1800", "MAX_ACTIONS_PER_HOUR": "2"}, dry_run=True, now_ts=1200.0)
        by_act = {r["action"]: r["status"] for r in res}
        self.assertEqual(by_act["clear_caches"], "cooldown")
        self.assertEqual(by_act["reboot"], "blocked_unsafe")

        # 6. Automatic key inheritance from tgbot.conf
        td = Path(tempfile.mkdtemp(prefix="healer_cfg_"))
        try:
            tg_f = td / "tg.conf"
            h_f = td / "h.conf"
            tg_f.write_text("GEMINI_API_KEY=AIzaInheritedKey12345\n", encoding="utf-8")
            h_f.write_text("AUTO_HEAL=1\nGEMINI_API_KEY=\n", encoding="utf-8")
            loaded = healer.load_config(str(h_f), str(tg_f))
            self.assertEqual(loaded["GEMINI_API_KEY"], "AIzaInheritedKey12345")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_telegram_security_schedule_and_auth_helpers(self):
        sched = self.bot.parse_security_schedule("23:00-06:00")
        self.assertTrue(self.bot.is_in_schedule(23 * 60 + 30, *sched))
        self.assertFalse(self.bot.is_in_schedule(14 * 60, *sched))
        self.assertEqual(self.auth.classify_ip("127.0.0.1"), "Localhost")
        self.assertEqual(self.auth.classify_ip("100.88.12.34"), "Tailscale VPN")
        self.assertEqual(self.auth.classify_ip("192.168.1.50"), "Home LAN")
        self.assertEqual(self.auth.classify_ip("8.8.8.8"), "EXTERNAL INTERNET")

    def test_vickyhome_hub_pwa_e2e_and_security(self):
        hub = _load_module("hub_test", REPO_ROOT / "hub" / "vickyhome-hub.py")
        self.assertEqual(hub.HUB_VERSION, "5.0")

        # 1. Security helpers: LAN/Tailscale IP guard, domain, MAC & SSID sanitizers
        self.assertTrue(hub.is_private_client_ip("127.0.0.1"))
        self.assertTrue(hub.is_private_client_ip("192.168.1.47"))
        self.assertTrue(hub.is_private_client_ip("100.78.162.68"))
        self.assertFalse(hub.is_private_client_ip("8.8.8.8"))
        self.assertEqual(hub.sanitize_domain("https://SpamRedir.XYZ/go?x=1"), "spamredir.xyz")
        self.assertEqual(hub.sanitize_domain("bad domain; rm -rf /"), "")
        self.assertEqual(hub.sanitize_mac("00:24:2c:d8:6c:a1"), "00:24:2C:D8:6C:A1")
        self.assertEqual(hub.sanitize_mac("00:24;rm -rf /"), "")
        self.assertEqual(hub.sanitize_ssid("MyHomeWiFi 5G"), "MyHomeWiFi 5G")
        self.assertEqual(hub.sanitize_ssid("bad\nssid"), "")

        # 2. Spin up real VickyHome Hub HTTP server bridged to live test Dashboard & Cinema
        td = Path(tempfile.mkdtemp(prefix="hub_cfg_"))
        dash_cfg_f = td / "dash.json"
        dash_cfg_f.write_text(json.dumps({"phone_control": {"token": "TEST_SECRET_TOKEN_19"}}), encoding="utf-8")
        backend = hub.HubBackend(
            {
                "HOST": "127.0.0.1",
                "PORT": "0",
                "DASH_URL": self.base_url,
                "CINEMA_URL": self.cin_url,
                "ADGUARD_URL": "http://127.0.0.1:9",
                "LAN_ONLY": "1",
            },
            dash_conf_path=str(dash_cfg_f),
            presence_path=str(td / "presence.json"),
            presence_settings_path=str(td / "presence_settings.json"),
            events_path=str(td / "events.json"),
            healer_conf_path=str(td / "no_healer.conf"),
            tgbot_conf_path=str(td / "no_tgbot.conf"),
        )
        srv = hub._ThreadingHubServer(("127.0.0.1", 0), hub.make_hub_handler(backend))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        hub_url = f"http://127.0.0.1:{port}"
        try:
            # PWA UI, manifest, SVG icon, health
            c_h, _, b_h = self._req("/", base=hub_url, token=None)
            self.assertEqual(c_h, 200)
            txt = b_h.decode("utf-8")
            for marker in ("VickyHome Hub", "2027 Fireworks", "4K Clarity", "Free AI Audit", "Block Forever", "Wi-Fi Manager", "Bluetooth Manager", "AI Morning Anchor", "Who's Home Arrival Board", "4K Projector Ambient Lounge", "Auto-Arm:", "Arm Security", "Disarm Security", "Server Software Update", "Check Updates", "Update Server Now"):
                self.assertIn(marker, txt)

            # 4K Projector Ambient Lounge page (/ambient)
            c_amb, _, b_amb = self._req("/ambient", base=hub_url, token=None)
            self.assertEqual(c_amb, 200)
            amb_txt = b_amb.decode("utf-8")
            for marker in ("drawFireplace", "drawRain", "drawAurora", "drawFireworks", "makeNoiseBuffer", "playFireworkPop"):
                self.assertIn(marker, amb_txt)

            c_m, _, b_m = self._req("/manifest.json", base=hub_url, token=None)
            self.assertEqual(c_m, 200)
            self.assertEqual(json.loads(b_m.decode("utf-8"))["short_name"], "VickyHome")

            c_i, _, b_i = self._req("/icon.svg", base=hub_url, token=None)
            self.assertEqual(c_i, 200)
            self.assertIn("<svg", b_i.decode("utf-8"))

            c_hl, _, b_hl = self._req("/api/health", base=hub_url, token=None)
            self.assertEqual(c_hl, 200)
            self.assertEqual(json.loads(b_hl.decode("utf-8"))["version"], "5.0")

            # Bridged Wall Dashboard action & strict endpoint allowlist
            c_d, _, b_d = self._req("/api/dash/action", method="POST", body={"endpoint": "celebration", "payload": {"mode": "newyear"}}, base=hub_url, token=None)
            self.assertEqual(c_d, 200)
            self.assertIn("NEWYEAR", json.loads(b_d.decode("utf-8"))["status"])
            self._req("/api/dash/action", method="POST", body={"endpoint": "celebration", "payload": {"mode": "auto"}}, base=hub_url, token=None)

            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                self._req("/api/dash/action", method="POST", body={"endpoint": "../etc/passwd"}, base=hub_url, token=None)
            self.assertEqual(ctx_bad.exception.code, 502)
            ctx_bad.exception.close()

            # Bridged Cinema 4K Clarity command
            c_c, _, b_c = self._req("/api/cinema/cmd", method="POST", body={"action": "pic_cycle"}, base=hub_url, token=None)
            self.assertEqual(c_c, 200)
            self.assertIn("4K Clarity", json.loads(b_c.decode("utf-8"))["status"])

            # Strict service restart allowlist blocks ssh/wicd
            with self.assertRaises(urllib.error.HTTPError) as ctx_r:
                self._req("/api/service/restart", method="POST", body={"service": "ssh"}, base=hub_url, token=None)
            self.assertEqual(ctx_r.exception.code, 403)
            self.assertIn("Blocked", json.loads(ctx_r.exception.read().decode("utf-8"))["status"])
            ctx_r.exception.close()

            # Strict Wi-Fi & Bluetooth input validation rejects malformed MAC/SSID
            with self.assertRaises(urllib.error.HTTPError) as ctx_bt:
                self._req("/api/bt/action", method="POST", body={"mac": "not-a-mac", "action": "connect"}, base=hub_url, token=None)
            self.assertEqual(ctx_bt.exception.code, 400)
            ctx_bt.exception.close()

            with self.assertRaises(urllib.error.HTTPError) as ctx_wf:
                self._req("/api/wifi/connect", method="POST", body={"ssid": ""}, base=hub_url, token=None)
            self.assertEqual(ctx_wf.exception.code, 400)
            ctx_wf.exception.close()

            # v5.0 AI Morning Anchor (offline fallback works with zero API keys)
            backend._fetch_top_headlines = lambda limit=4: ["[World] Test Headline"]
            c_anc, _, b_anc = self._req("/api/anchor/briefing", method="POST", body={"force": True}, base=hub_url, token=None)
            self.assertEqual(c_anc, 200)
            anc = json.loads(b_anc.decode("utf-8"))
            self.assertTrue(anc["ok"])
            self.assertIn("Vicky", anc["speech_text"])
            c_al, _, b_al = self._req("/api/anchor/latest", base=hub_url, token=None)
            self.assertEqual(c_al, 200)
            self.assertEqual(json.loads(b_al.decode("utf-8"))["speech_text"], anc["speech_text"])

            # v5.0 Who's Home Smart Arrival Board + Welcome Banner on Wall Display
            c_pa, _, b_pa = self._req("/api/presence/add", method="POST", body={"name": "Vicky", "mac": "AA:BB:CC:DD:EE:FF", "ip": "192.168.1.99"}, base=hub_url, token=None)
            self.assertEqual(c_pa, 200)
            self.assertTrue(json.loads(b_pa.decode("utf-8"))["ok"])

            c_ps, _, b_ps = self._req("/api/presence/status", base=hub_url, token=None)
            self.assertEqual(c_ps, 200)
            self.assertEqual(len(json.loads(b_ps.decode("utf-8"))["members"]), 1)

            # Simulate Away (>180s) -> Arrival in synthetic ARP table
            arp_f = td / "arp"
            arp_f.write_text("IP address       HW type     Flags       HW address            Mask     Device\n", encoding="utf-8")
            backend._presence_runtime["AA:BB:CC:DD:EE:FF"] = {"home": False, "last_seen": 0.0, "arrived_at": "", "away_since": time.time() - 300, "ip": "192.168.1.99"}
            arp_f.write_text("IP address       HW type     Flags       HW address            Mask     Device\n192.168.1.99     0x1         0x2         aa:bb:cc:dd:ee:ff     *        enp2s0\n", encoding="utf-8")
            arrivals = backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            self.assertEqual(len(arrivals), 1)
            self.assertEqual(arrivals[0]["name"], "Vicky")

            c_tw, _, b_tw = self._req("/api/presence/test_welcome", method="POST", body={"name": "Vicky"}, base=hub_url, token=None)
            self.assertEqual(c_tw, 200)
            self.assertIn("Welcome Home, Vicky!", json.loads(b_tw.decode("utf-8"))["status"])

            c_pr, _, b_pr = self._req("/api/presence/remove", method="POST", body={"id": "AA:BB:CC:DD:EE:FF"}, base=hub_url, token=None)
            self.assertEqual(c_pr, 200)
            self.assertTrue(json.loads(b_pr.decode("utf-8"))["ok"])
        finally:
            srv.shutdown()
            srv.server_close()
            shutil.rmtree(td, ignore_errors=True)

    def test_presence_auto_security_arm_disarm_and_toggle(self):
        hub = _load_module("hub_sec_test", REPO_ROOT / "hub" / "vickyhome-hub.py")
        td = Path(tempfile.mkdtemp(prefix="hub_sec_"))

        class _FakeMonitor:
            def __init__(self):
                self.armed = False
                self.arm_calls = 0
                self.disarm_calls = 0

            def is_armed(self):
                return self.armed

            def arm(self, _cfg, _tok, _cid):
                self.arm_calls += 1
                self.armed = True
                return True, "Security Mode ENABLED (test)"

            def disarm(self):
                self.disarm_calls += 1
                was = self.armed
                self.armed = False
                return "Security Mode DISABLED (test)" if was else "Already OFF"

            def get_status_dict(self, _cfg):
                return {
                    "ok": True,
                    "armed": self.armed,
                    "connected": True,
                    "device": "/dev/video0",
                    "session_events": 0,
                    "total_events": 0,
                    "person_events": 0,
                    "motion_events": 0,
                    "last_event": None,
                }

        fake_mon = _FakeMonitor()
        sec_cfg = {"SEC_API_TOKEN": "SEC_TEST_TOK"}
        sec_srv = self.bot._ThreadingSecServer(
            ("127.0.0.1", 0),
            self.bot.make_security_api_handler(sec_cfg, "", "", monitor=fake_mon),
        )
        sec_port = sec_srv.server_address[1]
        threading.Thread(target=sec_srv.serve_forever, daemon=True).start()

        tg_conf_f = td / "tgbot.conf"
        tg_conf_f.write_text("SEC_API_TOKEN=SEC_TEST_TOK\n", encoding="utf-8")
        dash_cfg_f = td / "dash.json"
        dash_cfg_f.write_text(json.dumps({"phone_control": {"token": "TEST_SECRET_TOKEN_19"}}), encoding="utf-8")

        backend = hub.HubBackend(
            {
                "HOST": "127.0.0.1",
                "PORT": "0",
                "DASH_URL": self.base_url,
                "CINEMA_URL": self.cin_url,
                "ADGUARD_URL": "http://127.0.0.1:9",
                "SEC_API_URL": f"http://127.0.0.1:{sec_port}",
                "LAN_ONLY": "1",
            },
            dash_conf_path=str(dash_cfg_f),
            presence_path=str(td / "presence.json"),
            presence_settings_path=str(td / "presence_settings.json"),
            events_path=str(td / "events.json"),
            healer_conf_path=str(td / "no_healer.conf"),
            tgbot_conf_path=str(tg_conf_f),
        )
        hub_srv = hub._ThreadingHubServer(("127.0.0.1", 0), hub.make_hub_handler(backend))
        hub_port = hub_srv.server_address[1]
        threading.Thread(target=hub_srv.serve_forever, daemon=True).start()
        hub_url = f"http://127.0.0.1:{hub_port}"

        try:
            # 1. Token guard rejects unauthorized access on Bot security API
            with self.assertRaises(urllib.error.HTTPError) as ctx_unauth:
                self._req("/api/security/status", base=f"http://127.0.0.1:{sec_port}", token="WRONG")
            self.assertEqual(ctx_unauth.exception.code, 403)
            ctx_unauth.exception.close()

            # 2. Register member currently at home
            arp_f = td / "arp"
            arp_home = "IP address       HW type     Flags       HW address            Mask     Device\n192.168.1.55     0x1         0x2         11:22:33:44:55:66     *        enp2s0\n"
            arp_empty = "IP address       HW type     Flags       HW address            Mask     Device\n"
            arp_f.write_text(arp_home, encoding="utf-8")

            backend._save_presence_roster([{"id": "11:22:33:44:55:66", "name": "Vicky", "mac": "11:22:33:44:55:66", "ip": "192.168.1.55", "avatar": "V", "welcome_banner": True}])
            backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            self.assertFalse(fake_mon.armed)

            # 3. User leaves home (>180s without ARP) -> automatically arms security!
            arp_f.write_text(arp_empty, encoding="utf-8")
            backend._presence_runtime["11:22:33:44:55:66"]["last_seen"] = time.time() - 250
            backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            self.assertTrue(fake_mon.armed)
            self.assertEqual(fake_mon.arm_calls, 1)

            # 4. Manual disarm while away -> subsequent poll does NOT fight manual disarm
            c_dis, _, b_dis = self._req("/api/security/disarm", method="POST", body={"reason": "hub"}, base=hub_url, token=None)
            self.assertEqual(c_dis, 200)
            self.assertFalse(fake_mon.armed)
            backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            self.assertFalse(fake_mon.armed)

            # 5. Re-arm manually, then user arrives home -> automatically disarms!
            c_arm, _, b_arm = self._req("/api/security/arm", method="POST", body={"reason": "hub"}, base=hub_url, token=None)
            self.assertEqual(c_arm, 200)
            self.assertTrue(fake_mon.armed)

            arp_f.write_text(arp_home, encoding="utf-8")
            backend._presence_runtime["11:22:33:44:55:66"]["away_since"] = time.time() - 300
            arrivals = backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            self.assertEqual(len(arrivals), 1)
            self.assertFalse(fake_mon.armed)

            # 6. Disable Auto-Arm via Telegram Bot /security_auto off -> leaving home does NOT arm
            bot_cfg = {"HUB_URL": hub_url}
            off_reply = self.bot.cmd_security_auto(bot_cfg, "off")
            self.assertIn("DISABLED", off_reply)

            arp_f.write_text(arp_empty, encoding="utf-8")
            backend._presence_runtime["11:22:33:44:55:66"]["last_seen"] = time.time() - 250
            backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            self.assertFalse(fake_mon.armed)

            # 7. Re-enable Auto-Arm via /security_auto on while already away -> arms on next poll!
            on_reply = self.bot.cmd_security_auto(bot_cfg, "on")
            self.assertIn("ENABLED", on_reply)
            backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            self.assertTrue(fake_mon.armed)

            # 8. Test custom away_grace_sec=60 and away_in_sec countdown while disconnecting
            c_gr, _, b_gr = self._req("/api/presence/settings", method="POST", body={"away_grace_sec": 60}, base=hub_url, token=None)
            self.assertEqual(c_gr, 200)
            self.assertEqual(json.loads(b_gr.decode("utf-8"))["settings"]["away_grace_sec"], 60)

            arp_f.write_text(arp_home, encoding="utf-8")
            backend.poll_presence_once(arp_path=str(arp_f), ping_members=False)
            backend._presence_runtime["11:22:33:44:55:66"]["last_seen"] = time.time() - 55
            c_ps2, _, b_ps2 = self._req("/api/presence/status", base=hub_url, token=None)
            self.assertEqual(c_ps2, 200)
            m0 = json.loads(b_ps2.decode("utf-8"))["members"][0]
            self.assertIsNotNone(m0["away_in_sec"])
            self.assertLessEqual(m0["away_in_sec"], 10)
        finally:
            hub_srv.shutdown()
            hub_srv.server_close()
            sec_srv.shutdown()
            sec_srv.server_close()
            shutil.rmtree(td, ignore_errors=True)

    def test_hub_one_click_server_updater(self):
        import subprocess
        hub = _load_module("hub_upd_test", REPO_ROOT / "hub" / "vickyhome-hub.py")
        td = Path(tempfile.mkdtemp(prefix="hub_upd_"))
        bare_repo = td / "origin.git"
        work_repo = td / "work"
        local_repo = td / "server_repo"
        try:
            subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "clone", str(bare_repo), str(work_repo)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "-C", str(work_repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(work_repo), "config", "user.email", "test@example.com"], check=True)
            (work_repo / "scripts").mkdir()
            (work_repo / "scripts" / "update.sh").write_text("#!/bin/bash\necho OK\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(work_repo), "commit", "-m", "Initial commit"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "-C", str(work_repo), "push", "origin", "HEAD:main"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "-C", str(bare_repo), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)

            # Server clones repo at commit 1
            subprocess.run(["git", "clone", str(bare_repo), str(local_repo)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            # Push commit 2 to origin so server is 1 commit behind
            (work_repo / "scripts" / "update.sh").write_text("#!/bin/bash\necho UPDATED\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work_repo), "commit", "-am", "Auto security update"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "-C", str(work_repo), "push", "origin", "HEAD:main"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            backend = hub.HubBackend(
                {"HOST": "127.0.0.1", "PORT": "0", "LAN_ONLY": "1"},
                repo_dir=str(local_repo),
                update_log_path=str(td / "upd.log"),
                update_state_path=str(td / "upd_state.json"),
            )
            srv = hub._ThreadingHubServer(("127.0.0.1", 0), hub.make_hub_handler(backend))
            hub_url = f"http://127.0.0.1:{srv.server_address[1]}"
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c_st, _, b_st = self._req("/api/update/status?fetch=1", base=hub_url, token=None)
                self.assertEqual(c_st, 200)
                st = json.loads(b_st.decode("utf-8"))
                self.assertTrue(st["repo_found"])
                self.assertTrue(st["update_available"])
                self.assertEqual(st["behind"], 1)
                self.assertIn("Auto security update", st["remote_msg"])
                self.assertIn("Auto security update", st["pending_features"])

                # Progress stage parser
                self.assertEqual(backend._parse_update_progress("[3/5] Backing up...", True)["pct"], 58)
                self.assertEqual(backend._parse_update_progress("Update complete!", False)["pct"], 100)

                # Simulate completed update -> just_updated & installed_features, then /api/update/ack
                pre_sha = st["local_sha"]
                subprocess.run(["git", "-C", str(local_repo), "pull", "--ff-only"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                (td / "upd.log").write_text("[1/5] Pulling...\nUpdate complete!\n", encoding="utf-8")
                backend._save_update_state({"pre_sha": pre_sha, "pending_ack": True, "started_at": int(time.time())})

                c_st2, _, b_st2 = self._req("/api/update/status", base=hub_url, token=None)
                self.assertEqual(c_st2, 200)
                st2 = json.loads(b_st2.decode("utf-8"))
                self.assertTrue(st2["just_updated"])
                self.assertEqual(st2["progress"]["pct"], 100)
                self.assertIn("Auto security update", st2["installed_features"])

                c_ack, _, b_ack = self._req("/api/update/ack", method="POST", body={}, base=hub_url, token=None)
                self.assertEqual(c_ack, 200)
                self.assertTrue(json.loads(b_ack.decode("utf-8"))["ok"])
                c_st3, _, b_st3 = self._req("/api/update/status", base=hub_url, token=None)
                self.assertFalse(json.loads(b_st3.decode("utf-8"))["just_updated"])

                # Missing repo returns clean 409 error on update run
                backend.repo_dir_override = str(td / "missing_repo")
                backend.find_repo_dir = lambda: ""
                with self.assertRaises(urllib.error.HTTPError) as ctx_miss:
                    self._req("/api/update/run", method="POST", body={}, base=hub_url, token=None)
                self.assertEqual(ctx_miss.exception.code, 409)
                ctx_miss.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_dashboard_wifi_and_bt_icon_detection(self):
        hub = _load_module("hub_wifibt_test", REPO_ROOT / "hub" / "vickyhome-hub.py")
        td = Path(tempfile.mkdtemp(prefix="dash_wifibt_"))
        try:
            sys_net = td / "net"
            wlan = sys_net / "wlp3s0"
            (wlan / "wireless").mkdir(parents=True)
            (wlan / "operstate").write_text("down\n", encoding="utf-8")
            (wlan / "carrier").write_text("0\n", encoding="utf-8")

            sys_bt = td / "bluetooth"
            (sys_bt / "hci0").mkdir(parents=True)

            proc_w = td / "wireless"
            proc_w.write_text("Inter-|\n face |\n", encoding="utf-8")

            prev_bt = self.dash.STATE.system.get("bt_connected", False)
            prev_wifi = self.dash.STATE.system.get("wifi_connected", False)
            self.dash.STATE.system["bt_connected"] = False
            self.dash.STATE.system["wifi_connected"] = False
            try:
                off_res = self.dash.detect_wifi_and_bt(sys_net=str(sys_net), proc_wireless=str(proc_w), sys_bt=str(sys_bt))
                self.assertFalse(off_res["wifi_connected"])
                self.assertFalse(off_res["bt_connected"])

                # Connect Wi-Fi and Bluetooth link (standard operstate=up)
                (wlan / "operstate").write_text("up\n", encoding="utf-8")
                (wlan / "carrier").write_text("1\n", encoding="utf-8")
                (sys_bt / "hci0:11").mkdir(parents=True)
                on_res = self.dash.detect_wifi_and_bt(sys_net=str(sys_net), proc_wireless=str(proc_w), sys_bt=str(sys_bt))
                self.assertTrue(on_res["wifi_connected"])
                self.assertEqual(on_res["wifi_iface"], "wlp3s0")
                self.assertTrue(on_res["bt_connected"])

                # Broadcom wl / Debian 10 quirk: operstate=unknown, carrier=1, DEVTYPE=wlan, empty /proc/net/wireless
                shutil.rmtree(wlan)
                wl2 = sys_net / "eth1"
                wl2.mkdir(parents=True)
                (wl2 / "uevent").write_text("DEVTYPE=wlan\nINTERFACE=eth1\n", encoding="utf-8")
                (wl2 / "operstate").write_text("unknown\n", encoding="utf-8")
                (wl2 / "carrier").write_text("1\n", encoding="utf-8")
                shutil.rmtree(sys_bt / "hci0:11")
                (sys_bt / "hci0:1a").mkdir(parents=True)
                wl_res = self.dash.detect_wifi_and_bt(sys_net=str(sys_net), proc_wireless=str(proc_w), sys_bt=str(sys_bt))
                self.assertTrue(wl_res["wifi_connected"])
                self.assertEqual(wl_res["wifi_iface"], "eth1")
                self.assertTrue(wl_res["bt_connected"])

                # Hub quick detector & Home Snapshot badges
                backend = hub.HubBackend({"HOST": "127.0.0.1", "PORT": "0", "LAN_ONLY": "1"})
                hub_res = backend.detect_wifi_bt_quick(sys_net=str(sys_net), proc_wireless=str(proc_w), sys_bt=str(sys_bt))
                self.assertTrue(hub_res["wifi_connected"])
                self.assertTrue(hub_res["bt_connected"])
                self.assertIn("wifiTopBadge", hub.HUB_HTML)
                self.assertIn("btTopBadge", hub.HUB_HTML)
            finally:
                self.dash.STATE.system["bt_connected"] = prev_bt
                self.dash.STATE.system["wifi_connected"] = prev_wifi
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_ironman_stark_hud_theme_across_all_uis(self):
        hub = _load_module("hub_ironman_test", REPO_ROOT / "hub" / "vickyhome-hub.py")
        # 1. Wall Display config + THEMES + Wall Remote HTML + /api/theme + Telegram /theme
        self.assertEqual(self.dash.DEFAULT_CONFIG["theme"], "ironman")
        self.assertIn("ironman", self.dash.THEMES)
        c_wr, _, b_wr = self._req("/")
        self.assertEqual(c_wr, 200)
        wr_html = b_wr.decode("utf-8")
        self.assertIn("toggleWallUiTheme", wr_html)
        self.assertIn("setTheme('ironman')", wr_html)
        self.assertIn("theme-classic", wr_html)

        c_th, _, b_th = self._req("/api/theme", method="POST", body={"theme": "ironman"})
        self.assertEqual(c_th, 200)
        self.assertIn("IRONMAN", json.loads(b_th.decode("utf-8"))["status"])

        bot_cfg = {"DASH_URL": self.base_url, "DASH_TOKEN": "TEST_SECRET_TOKEN_19"}
        self.assertIn("IRONMAN", self.bot.cmd_theme(bot_cfg, "ironman"))

        # 2. Projector Cinema Theater & Remote HTML
        c_ct, _, b_ct = self._req("/", base=self.cin_url, token=None)
        self.assertEqual(c_ct, 200)
        ct_html = b_ct.decode("utf-8")
        self.assertIn("toggleCinTheme", ct_html)
        self.assertIn("theme-classic", ct_html)

        c_cr, _, b_cr = self._req("/remote", base=self.cin_url, token=None)
        self.assertEqual(c_cr, 200)
        cr_html = b_cr.decode("utf-8")
        self.assertIn("toggleCinRemTheme", cr_html)
        self.assertIn("theme-classic", cr_html)

        # 3. VickyHome Hub HTML & SVG icon
        self.assertIn("toggleHubUiTheme", hub.HUB_HTML)
        self.assertIn("theme-classic", hub.HUB_HTML)
        self.assertIn("MK85", hub.HUB_HTML)
        self.assertIn("theme:'ironman'", hub.HUB_HTML)
        self.assertIn("<svg", hub.ICON_SVG)

    def test_hub_security_cam_live_snap_and_timeline(self):
        hub = _load_module("hub_snap_test", REPO_ROOT / "hub" / "vickyhome-hub.py")
        td = Path(tempfile.mkdtemp(prefix="hub_sec_snap_"))
        prev_work = self.bot.SECURITY_WORK_DIR
        prev_state = self.bot.SECURITY_STATE_PATH
        prev_log = self.bot.SECURITY_LOG_PATH
        prev_snap = self.bot.SECURITY_SNAP_DIR
        try:
            self.bot.SECURITY_WORK_DIR = str(td)
            self.bot.SECURITY_STATE_PATH = str(td / "security_state.json")
            self.bot.SECURITY_LOG_PATH = str(td / "security_events.log")
            self.bot.SECURITY_SNAP_DIR = str(td / "security_snaps")

            # Seed 14 alert event snapshots and verify retention prunes to 12
            saved_names = []
            for i in range(14):
                fn = f"evt_20261227_1200{i:02d}_000.jpg"
                saved = self.bot._save_security_snapshot_file(fn, f"JPEG_EVT_{i}".encode("ascii"), keep_events=12)
                self.assertEqual(saved, fn)
                saved_names.append(fn)
                self.bot._append_security_event(
                    "PERSON" if i % 2 == 0 else "MOTION",
                    f"test detail {i}",
                    snapshot_sent=True,
                    clip_sec=4.0,
                    snap_file=fn,
                )
            evt_on_disk = sorted(p.name for p in Path(self.bot.SECURITY_SNAP_DIR).glob("evt_*.jpg"))
            self.assertEqual(len(evt_on_disk), 12)
            self.assertNotIn(saved_names[0], evt_on_disk)
            self.assertIn(saved_names[-1], evt_on_disk)

            class _SnapMon(self.bot.SecurityMonitor):
                def __init__(self):
                    super().__init__()
                    self.fail_next = False
                    self.calls = 0

                def capture_instant_snapshot(self, _cfg):
                    self.calls += 1
                    if self.fail_next:
                        return None, "Webcam busy (test)"
                    return b"\xff\xd8\xff\xe0MANUAL_LIVE_SNAP", None

            mon = _SnapMon()
            sec_cfg = {"SEC_API_TOKEN": "SEC_SNAP_TOK"}
            sec_srv = self.bot._ThreadingSecServer(
                ("127.0.0.1", 0),
                self.bot.make_security_api_handler(sec_cfg, "", "", monitor=mon),
            )
            sec_port = sec_srv.server_address[1]
            threading.Thread(target=sec_srv.serve_forever, daemon=True).start()

            tg_conf_f = td / "tgbot.conf"
            tg_conf_f.write_text("SEC_API_TOKEN=SEC_SNAP_TOK\n", encoding="utf-8")
            dash_cfg_f = td / "dash.json"
            dash_cfg_f.write_text(json.dumps({"phone_control": {"token": "TEST_SECRET_TOKEN_19"}}), encoding="utf-8")

            backend = hub.HubBackend(
                {
                    "HOST": "127.0.0.1",
                    "PORT": "0",
                    "DASH_URL": self.base_url,
                    "CINEMA_URL": self.cin_url,
                    "ADGUARD_URL": "http://127.0.0.1:9",
                    "SEC_API_URL": f"http://127.0.0.1:{sec_port}",
                    "LAN_ONLY": "1",
                },
                dash_conf_path=str(dash_cfg_f),
                presence_path=str(td / "presence.json"),
                presence_settings_path=str(td / "presence_settings.json"),
                events_path=str(td / "events.json"),
                healer_conf_path=str(td / "no_healer.conf"),
                tgbot_conf_path=str(tg_conf_f),
            )
            hub_srv = hub._ThreadingHubServer(("127.0.0.1", 0), hub.make_hub_handler(backend))
            hub_url = f"http://127.0.0.1:{hub_srv.server_address[1]}"
            threading.Thread(target=hub_srv.serve_forever, daemon=True).start()
            try:
                # 1. Hub HTML contains Security Cam Live Snap & Timeline UI controls
                c_html, _, b_html = self._req("/", base=hub_url, token=None)
                self.assertEqual(c_html, 200)
                html_txt = b_html.decode("utf-8")
                self.assertIn("Security Cam Live Snap", html_txt)
                self.assertIn("Take Snapshot", html_txt)
                self.assertIn("secTimeline", html_txt)

                # 2. Status returns newest-first recent_events & pruned snap_file cleanup
                c_st, _, b_st = self._req("/api/security/status", base=hub_url, token=None)
                self.assertEqual(c_st, 200)
                st = json.loads(b_st.decode("utf-8"))
                self.assertEqual(len(st["recent_events"]), 12)
                self.assertEqual(st["recent_events"][0]["snap_file"], saved_names[-1])
                self.assertEqual(st["latest_snapshot"]["file"], saved_names[-1])

                # 3. 1-tap Take Snapshot triggers POST /api/security/snapshot and serves image/jpeg
                c_cap, _, b_cap = self._req("/api/security/snapshot", method="POST", body={}, base=hub_url, token=None)
                self.assertEqual(c_cap, 200)
                cap = json.loads(b_cap.decode("utf-8"))
                self.assertTrue(cap["ok"])
                self.assertEqual(cap["file"], "latest_manual.jpg")
                self.assertEqual(mon.calls, 1)

                c_img, h_img, b_img = self._req("/api/security/snap/latest_manual.jpg", base=hub_url, token=None)
                self.assertEqual(c_img, 200)
                self.assertEqual(h_img.get("Content-Type"), "image/jpeg")
                self.assertEqual(b_img, b"\xff\xd8\xff\xe0MANUAL_LIVE_SNAP")

                # Event thumbnail also reachable via Hub proxy
                c_ev, _, b_ev = self._req(f"/api/security/snap/{saved_names[-1]}", base=hub_url, token=None)
                self.assertEqual(c_ev, 200)
                self.assertEqual(b_ev, b"JPEG_EVT_13")

                # 4. Path traversal / bad filename rejected cleanly
                with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
                    self._req("/api/security/snap/..%2Fetc%2Fpasswd", base=hub_url, token=None)
                self.assertEqual(ctx_trav.exception.code, 400)
                ctx_trav.exception.close()

                with self.assertRaises(urllib.error.HTTPError) as ctx_badext:
                    self._req("/api/security/snap/evil.png", base=hub_url, token=None)
                self.assertEqual(ctx_badext.exception.code, 400)
                ctx_badext.exception.close()

                # Direct bot endpoint enforces auth + traversal rejection
                with self.assertRaises(urllib.error.HTTPError) as ctx_bot_auth:
                    self._req("/api/security/snap/latest_manual.jpg", base=f"http://127.0.0.1:{sec_port}", token="WRONG")
                self.assertEqual(ctx_bot_auth.exception.code, 403)
                ctx_bot_auth.exception.close()

                # 5. Camera failure surfaces 409 JSON error cleanly
                mon.fail_next = True
                with self.assertRaises(urllib.error.HTTPError) as ctx_fail:
                    self._req("/api/security/snapshot", method="POST", body={}, base=hub_url, token=None)
                self.assertEqual(ctx_fail.exception.code, 409)
                ctx_fail.exception.close()
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()
                sec_srv.shutdown()
                sec_srv.server_close()
        finally:
            self.bot.SECURITY_WORK_DIR = prev_work
            self.bot.SECURITY_STATE_PATH = prev_state
            self.bot.SECURITY_LOG_PATH = prev_log
            self.bot.SECURITY_SNAP_DIR = prev_snap
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
