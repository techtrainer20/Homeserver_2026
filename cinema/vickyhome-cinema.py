#!/usr/bin/env python3
"""
vickyhome-cinema.py (v2.0) - Compact 10-Foot Projector Theater & Live Phone Remote (:8096)
Engineered for 1 GB RAM / 32-bit Debian home servers (Lenovo S10e / Raspberry Pi).
Zero heavy dependencies (Python 3 stdlib + optional ffmpeg for personal-clip thumbnails).

v2.0 Highlights:
- Compact 1-screen projector UI (Movies tab default; personal camera clips separated!)
- Full spatial D-pad / projector remote navigation across Top Bar -> Tabs -> Poster Grid -> Preview Modal
- Movie Info Spotlight Modal (Poster, Cast, Resume %, Favorite, Play, Start Over, VLC/MX Player)
- Live Phone-as-Projector Remote (/remote): Play, Pause, Seek, Volume, Audio Boost, Sleep Timer & Launch Movies!
- Favorites / Watchlist persistence, "Surprise Me" picker, WebAudio Dialogue Boost (up to 200%), Picture Presets
- Automatic IMDb/iTunes HD poster & cast lookup + RFC 7233 206 byte-range streaming + .srt -> WebVTT
"""

CINEMA_VERSION = "2.0"

import email.utils
import hashlib
import html
import json
import mimetypes
import os
import random
import re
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
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# Prefer IPv4 for outbound HTTPS (tailscale0 advertises IPv6 while ISP IPv6 may be unreachable)
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_first_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    res = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
    v4 = [r for r in res if r[0] == socket.AF_INET]
    return v4 if v4 else res


socket.getaddrinfo = _ipv4_first_getaddrinfo

CONF_PATH = "/etc/vickyhome-cinema.conf"
VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts"}
SUB_EXTS = {".srt", ".vtt"}
POSTER_NAMES = ("poster.jpg", "poster.png", "cover.jpg", "cover.png", "folder.jpg", "folder.png")
PERSONAL_CLIP_FOLDERS = (
    "oppo", "iphone", "vivo", "samsung", "pixel", "redmi", "xiaomi", "oneplus",
    "realme", "poco", "record", "photos", "camera", "dcim", "whatsapp", "ipad", "backups",
)
STREAM_CHUNK_SIZE = 512 * 1024
THUMB_SEM = threading.Semaphore(1)
POSTER_NET_SEM = threading.Semaphore(2)
PROGRESS_LOCK = threading.Lock()
FAV_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
REMOTE_LOCK = threading.Lock()

MIME_OVERRIDES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".ts": "video/mp2t",
    ".vtt": "text/vtt; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


def load_conf(conf_path=CONF_PATH):
    cfg = {
        "PORT": "8096",
        "HOST": "0.0.0.0",
        "MEDIA_ROOT": "/home/shared",
        "STATE_DIR": "/var/lib/vickyhome-cinema",
        "CACHE_DIR": "/var/cache/vickyhome-cinema",
        "DASH_URL": "http://127.0.0.1:8765",
        "DASH_TOKEN": "",
        "CINEMA_AUTO_DIM": "0",
        "MAX_THUMBS": "250",
        "POSTER_FETCH_ENABLED": "1",
    }
    if conf_path and os.path.exists(conf_path):
        try:
            with open(conf_path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
        except Exception as e:
            print(f"[cinema conf warning] {e}", file=sys.stderr, flush=True)
    return cfg


def safe_resolve_media_path(media_root, rel_path):
    """Resolve rel_path strictly inside media_root (prevents path traversal)."""
    root_real = os.path.realpath(media_root)
    cleaned = (rel_path or "").replace("\\", "/").lstrip("/")
    if not cleaned:
        return root_real
    candidate = os.path.realpath(os.path.join(root_real, cleaned))
    raw_joined = os.path.normpath(os.path.join(root_real, cleaned))
    if raw_joined.startswith(root_real + os.sep) or raw_joined == root_real:
        if os.path.exists(candidate):
            if candidate == root_real or candidate.startswith(root_real + os.sep):
                return candidate
            usb_real = os.path.realpath("/media/usbdrive")
            if candidate == usb_real or candidate.startswith(usb_real + os.sep):
                return candidate
    return None


def pretty_title(filename):
    stem = Path(filename).stem
    # Remove file-size tags like "(3.6_GB)" or "_1.5_GB_" BEFORE replacing dots with spaces
    s = re.sub(r"\(?(?<![a-z0-9])\d+(?:[._]\d+)?[_\s]*(?:gb|mb)(?![a-z0-9])\)?", "", stem, flags=re.I)
    s = re.sub(r"[._]+", " ", s)
    s = re.sub(
        r"^(?:isai\s*dub|moviesda|tamilrockers|tamilmv|tamilyogi|kuttymovies|filmyzilla|vegamovies)"
        r"(?:\s+(?:io|in|net|com|org|mobi|pro|cc|co|tv|me))?\s*[-:]\s*",
        "",
        s,
        flags=re.I,
    )
    s = re.sub(
        r"\b(?:original|1080p|720p|480p|2160p|4k|hd|uhd|hq|predvd|dvdrip|webrip|web-dl|webdl|bluray|brrip|hdrip|x264|x265|hevc|aac|esub|esubs)\b",
        "",
        s,
        flags=re.I,
    )
    s = re.sub(r"\(\s*v\d+\s*\)", "", s, flags=re.I)
    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r"\s*-\s*$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    if m_yr and f"({m_yr.group(1)})" not in s:
        yr = m_yr.group(1)
        before = s[: m_yr.start()].strip(" -")
        after = s[m_yr.end() :].strip(" -")
        joined = f"{before} {after}".strip()
        if joined:
            s = f"{joined} ({yr})"
    return s or filename


def split_title_and_year(clean_title):
    s = (clean_title or "").strip()
    m = re.search(r"\((\d{4})\)\s*$", s)
    if m:
        return s[: m.start()].strip(), int(m.group(1))
    m2 = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    if m2:
        yr = int(m2.group(1))
        base = (s[: m2.start()] + " " + s[m2.end() :]).strip(" -")
        return re.sub(r"\s+", " ", base), yr
    return s, None


def is_personal_clip_folder(folder_name, filename=""):
    fl = (folder_name or "").strip().lower()
    fn = (filename or "").strip().lower()
    if any(tok in fl for tok in PERSONAL_CLIP_FOLDERS):
        return True
    if re.match(r"^(?:vid|img|pxl|mov|win|dji|gopr|whatsapp|screen|camera_video|dsc)[_\-\s0-9]", fn):
        return True
    return False


def _http_get_bytes(url, timeout=6, max_bytes=2 * 1024 * 1024):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux i686) VickyHomeCinema/2.0",
            "Accept": "*/*",
            "Connection": "close",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        ctype = (r.headers.get("Content-Type") or "").lower()
        data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None, ctype
        return data, ctype


def _normalize_match_str(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _lookup_imdb_poster(base_title, year=None):
    queries = []
    if year:
        queries.append(f"{base_title} {year}")
    queries.append(base_title)

    want_norm = _normalize_match_str(base_title)
    best = None
    best_score = -1

    for q in queries:
        q_enc = urllib.parse.quote(q.strip())
        if not q_enc:
            continue
        url = f"https://v3.sg.media-imdb.com/suggestion/x/{q_enc}.json"
        try:
            raw, _ = _http_get_bytes(url, timeout=5, max_bytes=512 * 1024)
            if not raw:
                continue
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            continue

        for item in payload.get("d") or []:
            img = (item.get("i") or {}).get("imageUrl") or ""
            if not img:
                continue
            qid = (item.get("qid") or "").lower()
            if qid and qid not in ("movie", "tvseries", "tvminiseries", "tvmovie", "short", "video"):
                continue
            cand_title = item.get("l") or ""
            cand_norm = _normalize_match_str(cand_title)
            cand_year = item.get("y")
            score = 0
            if cand_norm == want_norm:
                score += 60
            elif want_norm and (want_norm in cand_norm or cand_norm in want_norm):
                score += 30
            else:
                overlap = len(set(want_norm.split()) & set(cand_norm.split()))
                if overlap == 0:
                    continue
                score += overlap * 12
            if year and cand_year:
                diff = abs(int(cand_year) - int(year))
                if diff == 0:
                    score += 40
                elif diff == 1:
                    score += 18
                else:
                    score -= 10
            if qid == "movie":
                score += 10
            if score > best_score:
                best_score = score
                sized_url = re.sub(r"\._V1_[^/]*\.jpg$", "._V1_UX360_.jpg", img, flags=re.I)
                best = {
                    "url": sized_url,
                    "title": cand_title,
                    "year": cand_year,
                    "cast": item.get("s") or "",
                    "source": "imdb",
                }
        if best_score >= 95:
            break

    return best if best_score >= 25 else None


def _lookup_itunes_poster(base_title, year=None):
    term = f"{base_title} {year}" if year else base_title
    q = urllib.parse.urlencode({"term": term, "media": "movie", "entity": "movie", "limit": 5})
    url = f"https://itunes.apple.com/search?{q}"
    try:
        raw, _ = _http_get_bytes(url, timeout=5, max_bytes=512 * 1024)
        if not raw:
            return None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return None

    want_norm = _normalize_match_str(base_title)
    best = None
    best_score = -1
    for item in payload.get("results") or []:
        art = item.get("artworkUrl100") or ""
        if not art:
            continue
        cname = item.get("trackName") or ""
        cnorm = _normalize_match_str(cname)
        score = 50 if cnorm == want_norm else (25 if want_norm in cnorm else 0)
        if score == 0:
            continue
        rel_date = str(item.get("releaseDate") or "")
        cyr = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        if year and cyr and abs(cyr - year) <= 1:
            score += 30
        if score > best_score:
            best_score = score
            hd_art = re.sub(r"100x100bb", "400x400bb", art)
            best = {
                "url": hd_art,
                "title": cname,
                "year": cyr,
                "cast": item.get("artistName") or "",
                "genre": item.get("primaryGenreName") or "",
                "source": "itunes",
            }
    return best


def format_size(num_bytes):
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit in ("GB", "TB") else f"{int(round(val))} {unit}"
        val /= 1024.0
    return "0 B"


def srt_to_vtt(srt_text):
    text = (srt_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if text.strip().upper().startswith("WEBVTT"):
        return text
    out = ["WEBVTT", ""]
    ts_re = re.compile(
        r"^(\d{1,2}:\d{2}:\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}:\d{2}:\d{2})[,.](\d{1,3})(.*)$"
    )
    for line in text.split("\n"):
        m = ts_re.match(line.strip())
        if m:
            t1 = f"{m.group(1)}.{m.group(2).ljust(3, '0')}"
            t2 = f"{m.group(3)}.{m.group(4).ljust(3, '0')}"
            if len(t1.split(":")[0]) == 1:
                t1 = "0" + t1
            if len(t2.split(":")[0]) == 1:
                t2 = "0" + t2
            out.append(f"{t1} --> {t2}{m.group(5)}")
        else:
            safe_line = re.sub(r"</?(?:script|iframe|object|embed)[^>]*>", "", line, flags=re.I)
            out.append(safe_line)
    return "\n".join(out) + "\n"


def read_text_with_fallback(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_range_header(range_hdr, file_size):
    if not range_hdr or not range_hdr.startswith("bytes="):
        return None
    spec = range_hdr[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
        if start < 0 or start >= file_size or end < start:
            return None
        return start, min(end, file_size - 1)
    except ValueError:
        return None


def find_subtitles_for_video(video_abs, media_root):
    vpath = Path(video_abs)
    parent = vpath.parent
    stem_low = vpath.stem.lower()
    subs = []
    try:
        for entry in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            ext = entry.suffix.lower()
            if ext not in SUB_EXTS:
                continue
            ename_low = entry.stem.lower()
            if ename_low == stem_low or ename_low.startswith(stem_low + ".") or ename_low.startswith(stem_low + "_"):
                rel = os.path.relpath(str(entry), media_root).replace("\\", "/")
                tag = entry.stem[len(vpath.stem):].lstrip("._- ").upper() or "Default"
                subs.append({"label": tag, "rel": rel, "ext": ext})
    except Exception:
        pass
    return subs


def find_sidecar_poster(video_abs):
    vpath = Path(video_abs)
    for ext in (".jpg", ".jpeg", ".png"):
        cand = vpath.with_suffix(ext)
        if cand.is_file():
            return str(cand)
    for pname in POSTER_NAMES:
        cand = vpath.parent / pname
        if cand.is_file():
            return str(cand)
    return None


class CinemaEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.media_root = os.path.realpath(cfg.get("MEDIA_ROOT", "/home/shared"))
        self.state_dir = cfg.get("STATE_DIR", "/var/lib/vickyhome-cinema")
        self.cache_dir = cfg.get("CACHE_DIR", "/var/cache/vickyhome-cinema")
        self.thumb_dir = os.path.join(self.cache_dir, "thumbs")
        self.poster_dir = os.path.join(self.cache_dir, "posters")
        self.progress_path = os.path.join(self.state_dir, "progress.json")
        self.favorites_path = os.path.join(self.state_dir, "favorites.json")
        self.max_thumbs = max(20, int(cfg.get("MAX_THUMBS", "250") or "250"))
        self.poster_fetch_enabled = str(cfg.get("POSTER_FETCH_ENABLED", "1")).strip() != "0"
        self.has_ffmpeg = bool(shutil.which("ffmpeg"))
        self.cinema_mode_active = False

        for d in (self.state_dir, self.thumb_dir, self.poster_dir):
            try:
                Path(d).mkdir(parents=True, exist_ok=True)
            except Exception:
                pass

        self._scan_cache = None
        self._scan_ts = 0.0
        self._progress = self._load_json(self.progress_path, {})
        fav_raw = self._load_json(self.favorites_path, [])
        self._favorites = set(fav_raw) if isinstance(fav_raw, list) else set()

        # Live Projector <-> Phone / Telegram Remote command queue & playback state
        self._cmd_seq = 0
        self._cmd_queue = []
        self._player_state = {
            "playing": False,
            "paused": False,
            "rel": "",
            "title": "",
            "position": 0.0,
            "duration": 0.0,
            "volume": 100,
            "muted": False,
            "boost": 1.0,
            "sleep_minutes": 0,
            "updated_at": 0.0,
        }

    def _load_json(self, path, default):
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def _save_json_atomic(self, path, data):
        tmp = f"{path}.tmp.{os.getpid()}"
        try:
            Path(self.state_dir).mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception as e:
            print(f"[cinema save err] {e}", file=sys.stderr, flush=True)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
            return False

    def get_progress_map(self):
        with PROGRESS_LOCK:
            return dict(self._progress)

    def update_progress(self, rel_path, position, duration):
        rel = (rel_path or "").replace("\\", "/").lstrip("/")
        if not rel:
            return False
        pos = max(0.0, float(position or 0.0))
        dur = max(0.0, float(duration or 0.0))
        with PROGRESS_LOCK:
            if dur > 0 and pos / dur >= 0.96:
                self._progress[rel] = {
                    "position": round(dur, 1),
                    "duration": round(dur, 1),
                    "watched": True,
                    "updated_at": int(time.time()),
                }
            else:
                self._progress[rel] = {
                    "position": round(pos, 1),
                    "duration": round(dur, 1),
                    "watched": False,
                    "updated_at": int(time.time()),
                }
            if len(self._progress) > 500:
                oldest = sorted(self._progress.items(), key=lambda kv: kv[1].get("updated_at", 0))[:50]
                for k, _ in oldest:
                    self._progress.pop(k, None)
            return self._save_json_atomic(self.progress_path, self._progress)

    def clear_progress(self, rel_path):
        rel = (rel_path or "").replace("\\", "/").lstrip("/")
        with PROGRESS_LOCK:
            self._progress.pop(rel, None)
            return self._save_json_atomic(self.progress_path, self._progress)

    def toggle_favorite(self, rel_path, force_val=None):
        rel = (rel_path or "").replace("\\", "/").lstrip("/")
        if not rel:
            return False
        with FAV_LOCK:
            if force_val is None:
                if rel in self._favorites:
                    self._favorites.remove(rel)
                    is_fav = False
                else:
                    self._favorites.add(rel)
                    is_fav = True
            else:
                if force_val:
                    self._favorites.add(rel)
                    is_fav = True
                else:
                    self._favorites.discard(rel)
                    is_fav = False
            self._save_json_atomic(self.favorites_path, sorted(self._favorites))
            return is_fav

    def get_favorites(self):
        with FAV_LOCK:
            return set(self._favorites)

    def enqueue_remote_cmd(self, action, payload=None):
        with REMOTE_LOCK:
            self._cmd_seq += 1
            cmd = {
                "id": self._cmd_seq,
                "action": str(action or "").strip().lower(),
                "payload": payload or {},
                "ts": time.time(),
            }
            self._cmd_queue.append(cmd)
            if len(self._cmd_queue) > 30:
                self._cmd_queue = self._cmd_queue[-30:]
            return cmd

    def poll_remote_cmds(self, after_id=0):
        cutoff = time.time() - 45.0
        with REMOTE_LOCK:
            self._cmd_queue = [c for c in self._cmd_queue if c["ts"] >= cutoff]
            pending = [c for c in self._cmd_queue if c["id"] > after_id]
            return pending, self._cmd_seq

    def update_player_state(self, data):
        if not isinstance(data, dict):
            return
        with REMOTE_LOCK:
            for k in ("playing", "paused", "rel", "title", "position", "duration", "volume", "muted", "boost", "sleep_minutes"):
                if k in data:
                    self._player_state[k] = data[k]
            self._player_state["updated_at"] = time.time()

    def get_player_state(self):
        with REMOTE_LOCK:
            st = dict(self._player_state)
            st["connected"] = (time.time() - st.get("updated_at", 0.0)) < 15.0
            st["cinema_mode"] = self.cinema_mode_active
            return st

    def scan_library(self, force=False):
        now = time.time()
        with SCAN_LOCK:
            if not force and self._scan_cache is not None and (now - self._scan_ts) < 25:
                items = list(self._scan_cache)
            else:
                items = self._do_scan()
                self._scan_cache = list(items)
                self._scan_ts = now

        prog = self.get_progress_map()
        favs = self.get_favorites()
        enriched = []
        movies = []
        clips = []
        folders = {}
        usb_items = []
        continue_items = []
        favorite_items = []

        for base in items:
            it = dict(base)
            pinfo = prog.get(it["rel"])
            if pinfo:
                pos = float(pinfo.get("position", 0.0))
                dur = float(pinfo.get("duration", 0.0))
                pct = int(round((pos / dur) * 100)) if dur > 0 else 0
                it["position"] = pos
                it["duration"] = dur
                it["percent"] = max(0, min(100, pct))
                it["watched"] = bool(pinfo.get("watched", False))
                it["updated_at"] = int(pinfo.get("updated_at", 0))
                if not it["watched"] and pos >= 15 and (dur <= 0 or pct < 95):
                    continue_items.append(it)
            else:
                it["position"] = 0.0
                it["duration"] = 0.0
                it["percent"] = 0
                it["watched"] = False
                it["updated_at"] = 0

            it["favorite"] = it["rel"] in favs
            enriched.append(it)
            if it["favorite"]:
                favorite_items.append(it)
            if it["is_usb"]:
                usb_items.append(it)
            if it["is_clip"]:
                clips.append(it)
            else:
                movies.append(it)
            fld = it["folder"]
            folders[fld] = folders.get(fld, 0) + 1

        continue_items.sort(key=lambda x: x["updated_at"], reverse=True)
        folder_list = [{"name": k, "count": v} for k, v in sorted(folders.items(), key=lambda kv: kv[0].lower())]

        return {
            "version": CINEMA_VERSION,
            "media_root": self.media_root,
            "total": len(enriched),
            "movies_count": len(movies),
            "clips_count": len(clips),
            "favorites_count": len(favorite_items),
            "cinema_mode": self.cinema_mode_active,
            "player": self.get_player_state(),
            "continue_watching": continue_items[:12],
            "favorites": favorite_items,
            "usb_movies": usb_items,
            "folders": folder_list,
            "items": enriched,
        }

    def _do_scan(self):
        found = []
        if not os.path.isdir(self.media_root):
            return found

        skip_dirs = {".recycle", ".git", "dashboard_photos", "@eaDir", "lost+found"}
        visited_real = set()

        for dirpath, dirnames, filenames in os.walk(self.media_root, followlinks=True):
            real_dir = os.path.realpath(dirpath)
            if real_dir in visited_real:
                dirnames[:] = []
                continue
            visited_real.add(real_dir)

            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(".") and d not in skip_dirs
            )
            for fname in sorted(filenames, key=lambda s: s.lower()):
                if fname.startswith("."):
                    continue
                ext = os.path.splitext(fname)[1].lower()
                if ext not in VIDEO_EXTS:
                    continue
                abs_p = os.path.join(dirpath, fname)
                try:
                    st = os.stat(abs_p)
                except OSError:
                    continue
                rel = os.path.relpath(abs_p, self.media_root).replace("\\", "/")
                parts = rel.split("/")
                folder = parts[0] if len(parts) > 1 else "Root"
                usb_real = os.path.realpath("/media/usbdrive")
                real_abs = os.path.realpath(abs_p)
                is_usb = (
                    (parts and (parts[0].lower() == "usb-drive" or parts[0].lower().startswith("usb-")))
                    or real_abs.startswith(usb_real + os.sep)
                )
                is_clip = (not is_usb) and is_personal_clip_folder(folder, fname)
                subs = find_subtitles_for_video(abs_p, self.media_root)
                title = pretty_title(fname)
                meta = self.get_cached_meta(title) if not is_clip else {}
                found.append({
                    "id": hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12],
                    "rel": rel,
                    "title": title,
                    "cast": meta.get("cast", ""),
                    "genre": meta.get("genre", ""),
                    "filename": fname,
                    "folder": folder,
                    "ext": ext.lstrip(".").upper(),
                    "size_bytes": st.st_size,
                    "size_str": format_size(st.st_size),
                    "mtime": int(st.st_mtime),
                    "is_usb": is_usb,
                    "is_clip": is_clip,
                    "subtitles": subs,
                    "browser_friendly": ext in (".mp4", ".m4v", ".webm"),
                })

        return found

    def _poster_key(self, clean_title):
        base, yr = split_title_and_year(clean_title)
        norm = _normalize_match_str(base)
        raw_k = f"{norm}:{yr or ''}"
        return hashlib.sha1(raw_k.encode("utf-8")).hexdigest()[:16]

    def get_cached_meta(self, clean_title):
        key = self._poster_key(clean_title)
        mp = os.path.join(self.poster_dir, f"{key}.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {}

    def clear_poster_misses(self):
        removed = 0
        try:
            for fname in os.listdir(self.poster_dir):
                if fname.endswith(".miss"):
                    try:
                        os.remove(os.path.join(self.poster_dir, fname))
                        removed += 1
                    except OSError:
                        pass
        except Exception:
            pass
        return removed

    def fetch_online_poster(self, clean_title):
        if not self.poster_fetch_enabled:
            return None, None
        base, yr = split_title_and_year(clean_title)
        norm_base = _normalize_match_str(base)
        if len(norm_base) < 2:
            return None, None
        if re.match(r"^(?:vid|img|pxl|mov|win|dji|gopr|whatsapp\s+video|screen\s*record|camera\s*video|dsc)\b", norm_base):
            return None, None
        if re.fullmatch(r"[\d\s]+", norm_base):
            return None, None

        key = self._poster_key(clean_title)
        jpg_path = os.path.join(self.poster_dir, f"{key}.jpg")
        meta_path = os.path.join(self.poster_dir, f"{key}.json")
        miss_path = os.path.join(self.poster_dir, f"{key}.miss")

        if os.path.isfile(jpg_path) and os.path.getsize(jpg_path) > 1024:
            return jpg_path, "image/jpeg"

        if os.path.isfile(miss_path):
            try:
                if (time.time() - os.path.getmtime(miss_path)) < 86400:
                    return None, None
            except OSError:
                pass

        if not POSTER_NET_SEM.acquire(timeout=4):
            return None, None
        try:
            if os.path.isfile(jpg_path) and os.path.getsize(jpg_path) > 1024:
                return jpg_path, "image/jpeg"

            info = _lookup_imdb_poster(base, yr) or _lookup_itunes_poster(base, yr)
            if info and info.get("url"):
                img_bytes, ctype = _http_get_bytes(info["url"], timeout=7, max_bytes=2 * 1024 * 1024)
                if img_bytes and len(img_bytes) > 1024 and ("image" in ctype or img_bytes[:2] in (b"\xff\xd8", b"\x89P")):
                    Path(self.poster_dir).mkdir(parents=True, exist_ok=True)
                    tmp_p = f"{jpg_path}.tmp.{os.getpid()}"
                    with open(tmp_p, "wb") as f:
                        f.write(img_bytes)
                    os.replace(tmp_p, jpg_path)
                    try:
                        with open(meta_path, "w", encoding="utf-8") as mf:
                            json.dump(
                                {
                                    "title": info.get("title") or base,
                                    "year": info.get("year") or yr,
                                    "cast": info.get("cast") or "",
                                    "genre": info.get("genre") or "",
                                    "source": info.get("source") or "online",
                                },
                                mf,
                            )
                    except Exception:
                        pass
                    if os.path.exists(miss_path):
                        try:
                            os.remove(miss_path)
                        except OSError:
                            pass
                    with SCAN_LOCK:
                        self._scan_cache = None
                    return jpg_path, "image/jpeg"

            try:
                Path(self.poster_dir).mkdir(parents=True, exist_ok=True)
                Path(miss_path).write_text(str(int(time.time())), encoding="utf-8")
            except Exception:
                pass
        except Exception:
            pass
        finally:
            POSTER_NET_SEM.release()
        return None, None

    def get_or_generate_thumb(self, video_abs):
        sidecar = find_sidecar_poster(video_abs)
        if sidecar and os.path.isfile(sidecar):
            ext = os.path.splitext(sidecar)[1].lower()
            return sidecar, MIME_OVERRIDES.get(ext, "image/jpeg")

        rel = os.path.relpath(video_abs, self.media_root).replace("\\", "/")
        folder = rel.split("/")[0] if "/" in rel else "Root"
        if not is_personal_clip_folder(folder, os.path.basename(video_abs)):
            clean_title = pretty_title(os.path.basename(video_abs))
            online_p, online_ct = self.fetch_online_poster(clean_title)
            if online_p and os.path.isfile(online_p):
                return online_p, online_ct

        if not self.has_ffmpeg:
            return None, None

        try:
            st = os.stat(video_abs)
            key = hashlib.sha1(f"{video_abs}:{st.st_mtime}:{st.st_size}".encode("utf-8")).hexdigest()[:16]
        except OSError:
            return None, None

        out_jpg = os.path.join(self.thumb_dir, f"{key}.jpg")
        if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 512:
            return out_jpg, "image/jpeg"

        if not THUMB_SEM.acquire(timeout=3):
            return None, None
        try:
            if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 512:
                return out_jpg, "image/jpeg"
            Path(self.thumb_dir).mkdir(parents=True, exist_ok=True)
            cmd = [
                "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
                "-ss", "00:01:30", "-i", video_abs,
                "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "6",
                out_jpg,
            ]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if res.returncode != 0 or not os.path.isfile(out_jpg) or os.path.getsize(out_jpg) < 512:
                cmd[6] = "00:00:05"
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 512:
                self._prune_thumbs()
                return out_jpg, "image/jpeg"
        except Exception:
            pass
        finally:
            THUMB_SEM.release()
        return None, None

    def _prune_thumbs(self):
        try:
            files = [os.path.join(self.thumb_dir, f) for f in os.listdir(self.thumb_dir) if f.endswith(".jpg")]
            if len(files) > self.max_thumbs:
                files.sort(key=lambda p: os.path.getmtime(p))
                for old in files[: len(files) - self.max_thumbs]:
                    try:
                        os.remove(old)
                    except OSError:
                        pass
        except Exception:
            pass

    def toggle_cinema_mode(self, enabled, movie_title=""):
        want = bool(enabled)
        self.cinema_mode_active = want
        dash_url = self.cfg.get("DASH_URL", "").rstrip("/")
        dash_tok = self.cfg.get("DASH_TOKEN", "")
        if not dash_url or not dash_tok:
            return True, "Cinema Mode toggled locally (wall dashboard token not linked)"

        def _post(path, payload):
            q = urllib.parse.urlencode({"token": dash_tok})
            req = urllib.request.Request(
                f"{dash_url}{path}?{q}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Dash-Token": dash_tok, "Connection": "close"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3):
                pass

        try:
            if want:
                _post("/api/night_sleep", {"enabled": True})
                _post("/api/brightness", {"level": 0.25})
                if movie_title:
                    _post("/api/message", {"text": f"Now Playing on Projector: {movie_title[:80]}", "duration": 60, "priority": "info"})
                return True, "Cinema Mode ON (wall screen dimmed)"
            else:
                _post("/api/night_sleep", {"enabled": False})
                _post("/api/brightness", {"level": 1.0})
                return True, "Cinema Mode OFF (wall screen restored)"
        except Exception as e:
            return True, f"Cinema Mode updated locally (wall dashboard unreachable: {e})"


def _fallback_poster_svg(title, ext="MP4"):
    safe_t = html.escape((title or "Movie")[:24])
    safe_e = html.escape((ext or "VIDEO")[:6])
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 360">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#0F172A"/><stop offset="100%" stop-color="#1E293B"/>'
        '</linearGradient></defs>'
        '<rect width="240" height="360" fill="url(#g)"/>'
        '<circle cx="120" cy="155" r="34" fill="#E50914" fill-opacity="0.92"/>'
        '<polygon points="110,139 140,155 110,171" fill="#FFFFFF"/>'
        f'<rect x="14" y="14" width="54" height="24" rx="6" fill="#070C16" stroke="#38BDF8" stroke-width="1"/>'
        f'<text x="41" y="30" text-anchor="middle" fill="#7DD3FC" font-family="sans-serif" font-size="11" font-weight="bold">{safe_e}</text>'
        f'<text x="120" y="255" text-anchor="middle" fill="#F8FAFC" font-family="sans-serif" font-size="14" font-weight="bold">{safe_t}</text>'
        '</svg>'
    ).encode("utf-8")


THEATER_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#080406">
<title>VickyHome Cinema v__VERSION__</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  :root {
    --bg: #080406; --panel: #12090D; --card: #1A0D13; --border: rgba(245, 158, 11, 0.35);
    --fg: #FEFCE8; --sub: #D6C7B2; --red: #DC2626; --gold: #FACC15; --cyan: #38BDF8; --green: #10B981; --amber: #F59E0B;
  }
  body {
    background: radial-gradient(circle at 15% 0%, rgba(185, 28, 28, 0.24), transparent 44%), radial-gradient(circle at 88% 8%, rgba(56, 189, 248, 0.14), transparent 36%), var(--bg);
    color: var(--fg); min-height: 100vh; overflow-x: hidden;
  }
  body.theme-classic {
    --bg: #05070B; --panel: #0C121E; --card: #121B2B; --border: #1F2D45;
    --fg: #F8FAFC; --sub: #94A3B8; --red: #E50914; --gold: #F8FAFC;
    background: var(--bg);
  }
  header {
    position: sticky; top: 0; z-index: 30; background: rgba(12, 5, 8, 0.94); backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border); padding: 10px 20px;
    display: flex; flex-wrap: wrap; align-items: center; gap: 10px; justify-content: space-between;
  }
  body.theme-classic header { background: rgba(5, 7, 11, 0.96); }
  .brand { display: flex; align-items: center; gap: 10px; }
  .logo-dot {
    width: 14px; height: 14px; border-radius: 50%; background: var(--cyan); border: 2px solid #FACC15;
    box-shadow: 0 0 12px var(--cyan), 0 0 6px var(--red);
  }
  body.theme-classic .logo-dot { width: 12px; height: 12px; border: none; background: var(--red); box-shadow: 0 0 12px var(--red); }
  .brand h1 { font-size: 1.25rem; font-weight: 800; letter-spacing: 0.3px; color: #FEF08A; }
  body.theme-classic .brand h1 { color: var(--fg); }
  .ver-pill { font-size: 0.72rem; color: #FDE047; background: #450D14; border: 1px solid #D97706; border-radius: 999px; padding: 2px 8px; font-weight: 700; }
  body.theme-classic .ver-pill { color: var(--cyan); background: #0C1F38; border-color: #1D4ED8; }
  .toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; flex: 1; justify-content: flex-end; }
  .search-in {
    background: var(--panel); color: var(--fg); border: 2px solid var(--border); border-radius: 9px;
    padding: 7px 12px; font-size: 0.92rem; min-width: 170px; max-width: 240px;
  }
  .search-in:focus { outline: none; border-color: var(--cyan); }
  .btn {
    background: var(--card); color: var(--fg); border: 2px solid var(--border); border-radius: 9px;
    padding: 7px 13px; font-size: 0.88rem; font-weight: 700; cursor: pointer;
    transition: transform 0.12s, border-color 0.12s, box-shadow 0.12s; text-decoration: none; display: inline-flex; align-items: center; gap: 5px;
  }
  .btn:hover, .btn:focus { outline: none; border-color: var(--cyan); box-shadow: 0 0 0 2px rgba(56,189,248,0.4); transform: scale(1.04); }
  .btn-red { background: var(--red); border-color: #F87171; color: #FFF; }
  .btn-cinema-on { background: #064E3B; border-color: var(--green); color: #A7F3D0; }
  .btn-amber { background: #78350F; border-color: var(--amber); color: #FEF3C7; }
  .btn-purple { background: #3B0764; border-color: #C084FC; color: #F3E8FF; }

  .nav-bar {
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
    padding: 10px 20px 6px; max-width: 1520px; margin: 0 auto;
  }
  .tabs-row { display: flex; flex-wrap: wrap; gap: 8px; }
  .tab-chip {
    background: var(--panel); color: var(--sub); border: 2px solid var(--border); border-radius: 999px;
    padding: 6px 15px; font-size: 0.9rem; font-weight: 700; cursor: pointer;
    transition: transform 0.12s, border-color 0.12s;
  }
  .tab-chip.active { background: var(--red); border-color: #FCA5A5; color: #FFF; }
  .tab-chip:focus { outline: none; border-color: var(--cyan); box-shadow: 0 0 0 3px rgba(56,189,248,0.45); transform: scale(1.06); }
  .sort-row { display: flex; gap: 6px; align-items: center; }
  .sort-btn {
    background: transparent; color: var(--sub); border: 1px solid var(--border); border-radius: 7px;
    padding: 5px 10px; font-size: 0.78rem; font-weight: 700; cursor: pointer;
  }
  .sort-btn.active { background: #172554; color: #7DD3FC; border-color: #38BDF8; }
  .sort-btn:focus { outline: none; border-color: var(--cyan); }

  main { padding: 8px 20px 36px; max-width: 1520px; margin: 0 auto; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(156px, 1fr)); gap: 14px; }
  .grid-clips { grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); }
  .card {
    background: var(--card); border: 3px solid transparent; border-radius: 12px; overflow: hidden;
    cursor: pointer; transition: transform 0.14s, border-color 0.14s, box-shadow 0.14s;
    display: flex; flex-direction: column; text-align: left; color: inherit; position: relative;
  }
  .card:hover, .card:focus {
    outline: none; transform: scale(1.055); border-color: var(--cyan);
    box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.35), 0 12px 28px rgba(0, 0, 0, 0.75); z-index: 5;
  }
  .thumb-wrap { position: relative; width: 100%; aspect-ratio: 2/3; background: #090D16; overflow: hidden; }
  .card.is-clip .thumb-wrap { aspect-ratio: 16/9; }
  .thumb-wrap img { width: 100%; height: 100%; object-fit: cover; object-position: center top; display: block; }
  .tag-row { position: absolute; top: 6px; left: 6px; right: 6px; display: flex; justify-content: space-between; gap: 4px; pointer-events: none; }
  .tag { background: rgba(5, 7, 11, 0.88); border: 1px solid #334155; color: #E2E8F0; font-size: 0.68rem; font-weight: 800; padding: 2px 6px; border-radius: 5px; }
  .tag-sub { color: #34D399; border-color: #065F46; }
  .tag-fav { color: #FBBF24; border-color: #B45309; background: rgba(69, 26, 3, 0.9); }
  .tag-mkv { color: #FBBF24; border-color: #92400E; }
  .prog-track { position: absolute; left: 0; right: 0; bottom: 0; height: 5px; background: rgba(255,255,255,0.22); }
  .prog-fill { height: 100%; background: var(--red); }
  .card-body { padding: 8px 10px 9px; flex: 1; display: flex; flex-direction: column; justify-content: space-between; }
  .card-title { font-size: 0.9rem; font-weight: 700; line-height: 1.25; margin-bottom: 3px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .card-cast { font-size: 0.71rem; color: #7DD3FC; margin-bottom: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .card-meta { font-size: 0.72rem; color: var(--sub); display: flex; justify-content: space-between; gap: 6px; }
  .empty-msg { padding: 32px; text-align: center; color: var(--sub); background: var(--panel); border-radius: 14px; border: 1px solid var(--border); font-size: 1rem; grid-column: 1 / -1; }
  .hint-foot { margin-top: 16px; text-align: center; font-size: 0.78rem; color: #64748B; }

  /* Movie Spotlight Detail Modal (1-screen, projector-remote friendly) */
  #detailModal, #remoteHelpModal {
    position: fixed; inset: 0; z-index: 60; background: rgba(2, 6, 14, 0.9);
    display: none; align-items: center; justify-content: center; padding: 20px;
  }
  #detailModal.open, #remoteHelpModal.open { display: flex; }
  .detail-box {
    background: #0D1526; border: 2px solid #263B61; border-radius: 18px;
    max-width: 780px; width: 100%; padding: 20px; display: flex; gap: 20px; align-items: flex-start;
    box-shadow: 0 24px 60px rgba(0,0,0,0.85);
  }
  .detail-poster { width: 190px; aspect-ratio: 2/3; border-radius: 12px; object-fit: cover; background: #05070B; flex-shrink: 0; border: 1px solid #334155; }
  .detail-info { flex: 1; min-width: 0; }
  .detail-title { font-size: 1.55rem; font-weight: 800; margin-bottom: 6px; }
  .detail-cast { font-size: 0.95rem; color: #7DD3FC; margin-bottom: 8px; }
  .detail-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 14px; }
  .detail-actions { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 10px; }
  .detail-actions .btn { padding: 10px 16px; font-size: 0.96rem; }

  /* Fullscreen Theater Player + 4K Clarity Engine Stage */
  #playerModal {
    position: fixed; inset: 0; z-index: 80; background: #000000; display: none;
    flex-direction: column; justify-content: space-between;
  }
  #playerModal.open { display: flex; }
  .video-stage {
    position: relative; width: 100%; height: 100%; background: #000;
    display: flex; align-items: center; justify-content: center; overflow: hidden;
  }
  #videoEl {
    width: 100%; height: 100%; background: #000; object-fit: contain;
    transition: filter 0.2s; image-rendering: -webkit-optimize-contrast;
  }
  #videoEl.gl-hidden { opacity: 0.001; pointer-events: none; }
  #glCanvas {
    position: absolute; inset: 0; margin: auto; display: none; pointer-events: none;
    background: #000; image-rendering: -webkit-optimize-contrast;
  }
  #glCanvas.active { display: block; }
  body.pic-4kultra #videoEl:not(.gl-hidden) { filter: contrast(1.09) saturate(1.14) brightness(1.01); }
  body.pic-4kdark #videoEl:not(.gl-hidden) { filter: contrast(1.14) saturate(1.10) brightness(0.97); }
  body.pic-bright #videoEl:not(.gl-hidden) { filter: brightness(1.14) contrast(1.08) saturate(1.16); }
  body.pic-vivid #videoEl:not(.gl-hidden) { filter: contrast(1.14) saturate(1.24); }
  /* Crisp Subtitle Overlay when WebGL 4K Canvas is active */
  #subOverlay {
    position: absolute; left: 5%; right: 5%; bottom: 11%; z-index: 84;
    text-align: center; pointer-events: none; display: none;
  }
  #subOverlay.active { display: block; }
  #subOverlay span {
    display: inline-block; background: rgba(0, 0, 0, 0.76); color: #FFFFFF;
    padding: 5px 14px; border-radius: 8px; font-weight: 700; line-height: 1.35;
    text-shadow: 0 2px 6px #000, 0 0 2px #000; white-space: pre-line;
  }
  body.sub-sm #subOverlay span { font-size: 1.05rem; }
  body.sub-md #subOverlay span { font-size: 1.45rem; }
  body.sub-lg #subOverlay span { font-size: 1.95rem; }
  body.sub-xl #subOverlay span { font-size: 2.5rem; }
  /* Split-screen Before/After badges */
  .split-tag {
    position: absolute; top: 76px; z-index: 86; display: none; pointer-events: none;
    padding: 5px 12px; border-radius: 999px; font-size: 0.78rem; font-weight: 800; letter-spacing: 0.06em;
    background: rgba(5, 7, 11, 0.82); border: 1.5px solid #38BDF8; color: #E2E8F0;
  }
  .split-tag.show { display: block; }
  #splitTagL { left: 22px; border-color: #94A3B8; color: #CBD5E1; }
  #splitTagR { right: 22px; border-color: #38BDF8; color: #7DD3FC; }
  /* Live Playback / Decode / Buffer Stats HUD */
  #statsHud {
    position: absolute; left: 22px; top: 74px; z-index: 87; display: none;
    background: rgba(5, 7, 11, 0.88); border: 1.5px solid #334155; border-radius: 10px;
    padding: 9px 13px; font-size: 0.8rem; line-height: 1.5; color: #CBD5E1;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; pointer-events: none;
  }
  #statsHud.show { display: block; }
  #statsHud b { color: #38BDF8; }
  /* Compact 4K Clarity Tune Drawer */
  #tunePanel {
    position: absolute; right: 22px; bottom: 118px; z-index: 89; display: none;
    width: 310px; max-width: 92vw; background: rgba(11, 16, 28, 0.96);
    border: 2px solid #38BDF8; border-radius: 14px; padding: 14px 16px;
    box-shadow: 0 18px 44px rgba(0,0,0,0.8);
  }
  #tunePanel.open { display: block; }
  .tune-hdr { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
  .tune-hdr h3 { font-size: 0.98rem; color: #38BDF8; font-weight: 800; }
  .tune-row { margin-bottom: 8px; }
  .tune-lbl { display: flex; justify-content: space-between; font-size: 0.8rem; color: #CBD5E1; margin-bottom: 3px; }
  .tune-row input[type="range"] { width: 100%; accent-color: #38BDF8; cursor: pointer; }
  .tune-btns { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
  .tune-btns .btn { padding: 6px 10px; font-size: 0.8rem; }
  .btn-4k-on { border-color: #38BDF8 !important; color: #7DD3FC !important; background: #0C253A !important; }
  .p-top, .p-bottom { position: absolute; left: 0; right: 0; z-index: 85; padding: 14px 22px; transition: opacity 0.25s; }
  .p-top { top: 0; background: linear-gradient(180deg, rgba(0,0,0,0.92), transparent); display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
  .p-bottom { bottom: 0; background: linear-gradient(0deg, rgba(0,0,0,0.96), transparent); }
  #playerModal.idle .p-top, #playerModal.idle .p-bottom { opacity: 0; pointer-events: none; }
  .p-title { font-size: 1.3rem; font-weight: 800; }
  .p-sub-meta { font-size: 0.84rem; color: #CBD5E1; margin-top: 2px; }
  .p-actions { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; }
  .seek-row { display: flex; align-items: center; gap: 12px; margin-bottom: 10px; }
  .seek-bar { flex: 1; height: 10px; accent-color: var(--red); cursor: pointer; }
  .time-lbl { font-size: 0.94rem; font-weight: 700; min-width: 108px; text-align: center; font-variant-numeric: tabular-nums; }
  .ctrl-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
  .ctrl-group { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }
  .mkv-banner {
    position: absolute; top: 72px; left: 50%; transform: translateX(-50%); z-index: 88;
    background: rgba(120, 53, 15, 0.95); border: 2px solid var(--amber); color: #FEF3C7;
    padding: 9px 16px; border-radius: 12px; font-size: 0.9rem; display: none; align-items: center; gap: 10px; max-width: 92%;
  }
  .mkv-banner.show { display: flex; flex-wrap: wrap; }
  .next-up {
    position: absolute; right: 24px; bottom: 128px; z-index: 88;
    background: rgba(14, 20, 32, 0.96); border: 2px solid var(--cyan); border-radius: 14px;
    padding: 13px 16px; display: none; max-width: 340px;
  }
  .next-up.show { display: block; }
  #toast {
    position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%); z-index: 99;
    background: #0F172A; color: var(--cyan); border: 2px solid var(--cyan);
    padding: 9px 18px; border-radius: 999px; font-size: 0.92rem; font-weight: 700;
    opacity: 0; pointer-events: none; transition: opacity 0.2s;
  }
  #toast.show { opacity: 1; }
  video::cue { background: rgba(0, 0, 0, 0.74); color: #FFFFFF; text-shadow: 0 2px 4px #000; }
  body.sub-sm video::cue { font-size: 1.05rem; }
  body.sub-md video::cue { font-size: 1.45rem; }
  body.sub-lg video::cue { font-size: 1.95rem; }
  body.sub-xl video::cue { font-size: 2.5rem; }
  @media (max-width: 640px) {
    .detail-box { flex-direction: column; align-items: center; text-align: center; }
    .detail-poster { width: 150px; }
  }
</style>
</head>
<body class="sub-lg">
  <header>
    <div class="brand">
      <div class="logo-dot"></div>
      <h1>VickyHome Cinema</h1>
      <span class="ver-pill">v__VERSION__</span>
    </div>
    <div class="toolbar" id="topBar">
      <input type="text" id="searchBox" class="search-in" placeholder="Search..." oninput="renderGrid()" />
      <button class="btn" id="btnCinTheme" onclick="toggleCinTheme()">&#9889; Stark HUD</button>
      <button class="btn btn-purple" onclick="surpriseMe()">Surprise Me</button>
      <button class="btn" onclick="openRemoteHelp()">Phone Remote</button>
      <button id="btnCinemaMode" class="btn" onclick="toggleCinemaMode()">Cinema Mode: OFF</button>
      <button class="btn" onclick="refreshPosters()">Posters</button>
      <button class="btn" onclick="loadLibrary(true)">Refresh</button>
      <a class="btn" id="lnkFiles" target="_blank">Files</a>
    </div>
  </header>

  <div class="nav-bar">
    <div class="tabs-row" id="tabsRow"></div>
    <div class="sort-row" id="sortRow">
      <button class="sort-btn active" id="st-default" onclick="setSort('default')">Default</button>
      <button class="sort-btn" id="st-az" onclick="setSort('az')">A-Z</button>
      <button class="sort-btn" id="st-new" onclick="setSort('new')">Newest</button>
      <button class="sort-btn" id="st-unwatched" onclick="setSort('unwatched')">Unwatched</button>
    </div>
  </div>

  <main>
    <div class="grid" id="mainGrid"></div>
    <div class="hint-foot">Remote D-Pad: Arrows Navigate &bull; OK/Enter Select &bull; Back/Esc Close &bull; Phone Remote: <b id="remoteUrlFoot"></b></div>
  </main>

  <!-- Movie Preview Modal -->
  <div id="detailModal" onclick="if(event.target===this) closeDetail()">
    <div class="detail-box">
      <img id="dtPoster" class="detail-poster" src="" alt="" />
      <div class="detail-info">
        <div class="detail-title" id="dtTitle">Movie</div>
        <div class="detail-cast" id="dtCast"></div>
        <div class="detail-pills" id="dtPills"></div>
        <div class="detail-actions">
          <button class="btn btn-red" id="dtPlayBtn" onclick="playDetailMovie(false)">Play Now</button>
          <button class="btn" id="dtRestartBtn" style="display:none;" onclick="playDetailMovie(true)">Start Over</button>
          <button class="btn btn-amber" id="dtFavBtn" onclick="toggleDetailFavorite()">Favorite</button>
          <button class="btn btn-purple" id="dtRollBtn" style="display:none;" onclick="surpriseMe()">Roll Again</button>
          <a class="btn" id="dtVlcBtn">Open in VLC</a>
          <a class="btn" id="dtMxBtn">MX Player</a>
          <button class="btn" onclick="closeDetail()">Back</button>
        </div>
      </div>
    </div>
  </div>

  <!-- Phone Remote Info Modal -->
  <div id="remoteHelpModal" onclick="if(event.target===this) closeRemoteHelp()">
    <div class="detail-box" style="max-width:520px;flex-direction:column;text-align:center;align-items:center;">
      <div class="detail-title" style="color:#38BDF8;">Phone-as-Projector Remote</div>
      <p style="color:#CBD5E1;font-size:0.98rem;line-height:1.5;">Open this address on your phone browser to pick movies, Play/Pause, Seek, Boost Audio, or set a Sleep Timer wirelessly:</p>
      <div id="remoteUrlBig" style="background:#05070B;border:2px solid #38BDF8;border-radius:12px;padding:12px 18px;font-size:1.15rem;font-weight:800;color:#7DD3FC;margin:8px 0;word-break:break-all;"></div>
      <p style="color:#94A3B8;font-size:0.86rem;">Tip: You can also control Cinema from Telegram using <b>/cinema</b> or <b>/menu</b>!</p>
      <div class="detail-actions" style="justify-content:center;">
        <a class="btn btn-red" id="openRemoteSelf" target="_blank">Open Remote Here</a>
        <button class="btn" onclick="closeRemoteHelp()">Close</button>
      </div>
    </div>
  </div>

  <!-- Fullscreen Theater Player -->
  <div id="playerModal" onmousemove="wakeControls()" onclick="wakeControls()">
    <div class="p-top">
      <div>
        <div class="p-title" id="pTitle">Movie</div>
        <div class="p-sub-meta" id="pMeta">--</div>
      </div>
      <div class="p-actions">
        <a class="btn btn-amber" id="btnVlc">VLC</a>
        <a class="btn btn-amber" id="btnMx">MX Player</a>
        <a class="btn" id="btnM3u">.m3u</a>
        <button class="btn" onclick="copyStreamUrl()">Copy URL</button>
        <button class="btn btn-red" onclick="closePlayer()">Back (Esc)</button>
      </div>
    </div>

    <div class="mkv-banner" id="mkvBanner">
      <span>Browser can't decode MKV/AC3? Tap <b>VLC</b> or <b>MX Player</b> above for smooth hardware playback!</span>
      <button class="btn" onclick="document.getElementById('mkvBanner').classList.remove('show')">OK</button>
    </div>

    <div class="video-stage" id="videoStage">
      <video id="videoEl" playsinline preload="auto" decoding="async" crossorigin="anonymous"></video>
      <canvas id="glCanvas"></canvas>
      <div id="subOverlay"><span id="subOverlayText"></span></div>
      <div class="split-tag" id="splitTagL">ORIGINAL 1080P</div>
      <div class="split-tag" id="splitTagR">4K CLARITY (GPU CAS)</div>
      <div id="statsHud"></div>
    </div>

    <div id="tunePanel" onclick="event.stopPropagation()">
      <div class="tune-hdr">
        <h3>4K Clarity Engine</h3>
        <button class="btn" style="padding:4px 9px;font-size:0.78rem;" onclick="toggleTunePanel(false)">Done</button>
      </div>
      <div class="tune-row">
        <div class="tune-lbl"><span>CAS 4K Sharpness</span><b id="vSharp">78%</b></div>
        <input type="range" id="slSharp" min="0" max="100" value="78" oninput="onTuneSlider()" />
      </div>
      <div class="tune-row">
        <div class="tune-lbl"><span>Micro-Contrast</span><b id="vCont">109%</b></div>
        <input type="range" id="slCont" min="85" max="135" value="109" oninput="onTuneSlider()" />
      </div>
      <div class="tune-row">
        <div class="tune-lbl"><span>Projector Black Depth</span><b id="vBlack">-1.5%</b></div>
        <input type="range" id="slBlack" min="-60" max="40" value="-15" oninput="onTuneSlider()" />
      </div>
      <div class="tune-row">
        <div class="tune-lbl"><span>HDR Vibrance</span><b id="vVib">18%</b></div>
        <input type="range" id="slVib" min="0" max="50" value="18" oninput="onTuneSlider()" />
      </div>
      <div class="tune-row">
        <div class="tune-lbl"><span>Brightness</span><b id="vBright">0%</b></div>
        <input type="range" id="slBright" min="-20" max="25" value="0" oninput="onTuneSlider()" />
      </div>
      <div class="tune-btns">
        <button class="btn" id="btnSplit" onclick="toggleSplitCompare()">Split A/B (B)</button>
        <button class="btn" id="btnStats" onclick="toggleStatsHud()">Stats (I)</button>
        <button class="btn" onclick="resetTunePreset()">Reset</button>
      </div>
    </div>

    <div class="next-up" id="nextUpBox">
      <div style="font-size:0.78rem;color:#38BDF8;font-weight:800;margin-bottom:4px;">NEXT IN FOLDER</div>
      <div id="nextUpTitle" style="font-size:0.98rem;font-weight:700;margin-bottom:9px;">--</div>
      <button class="btn btn-red" onclick="playNextInFolder()">Play Next</button>
    </div>

    <div class="p-bottom">
      <div class="seek-row">
        <span class="time-lbl" id="tCur">00:00</span>
        <input type="range" id="seekBar" class="seek-bar" min="0" max="1000" value="0" oninput="onSeekInput(this.value)" />
        <span class="time-lbl" id="tDur">00:00</span>
      </div>
      <div class="ctrl-row">
        <div class="ctrl-group">
          <button class="btn btn-red" id="btnPlay" onclick="playVideo()">Play</button>
          <button class="btn" id="btnPause" onclick="pauseVideo()">Pause</button>
          <button class="btn" onclick="seekBy(-15)">-15s</button>
          <button class="btn" onclick="seekBy(15)">+15s</button>
          <button class="btn" onclick="seekBy(60)">+1m</button>
          <button class="btn" id="btnNextEp" style="display:none;" onclick="playNextInFolder()">Next &gt;&gt;</button>
        </div>
        <div class="ctrl-group">
          <button class="btn" id="btnBoost" onclick="cycleAudioBoost()">Audio: 100%</button>
          <button class="btn btn-4k-on" id="btnPic" onclick="cyclePicture()">4K: Ultra</button>
          <button class="btn" id="btnTune" onclick="toggleTunePanel()">4K Tune</button>
          <button class="btn" id="btnSleep" onclick="cycleSleepTimer()">Sleep: Off</button>
          <button class="btn" id="btnSub" onclick="cycleSubtitles()">Sub: Off</button>
          <button class="btn" id="btnSubSz" onclick="cycleSubSize()">Size: L</button>
          <button class="btn" id="btnSpeed" onclick="cycleSpeed()">1.0x</button>
          <button class="btn" onclick="toggleFullscreen()">Full (F)</button>
        </div>
      </div>
    </div>
  </div>

  <div id="toast"></div>

<script>
  const host = window.location.hostname || "192.168.1.100";
  const remoteUrl = window.location.origin + "/remote";
  document.getElementById("lnkFiles").href = "http://" + host + ":8080/";
  document.getElementById("remoteUrlFoot").textContent = remoteUrl;
  document.getElementById("remoteUrlBig").textContent = remoteUrl;
  document.getElementById("openRemoteSelf").href = remoteUrl;

  let libData = { items: [], continue_watching: [], favorites: [], usb_movies: [], folders: [], cinema_mode: false };
  let activeTab = "movies";
  let sortMode = "default";
  let detailItem = null;
  let detailFromSurprise = false;
  let currentItem = null;
  let nextItem = null;
  let progressTimer = null;
  let idleTimer = null;
  let toastTimer = null;
  let posterBust = "&p=20";
  let lastCmdId = 0;

  // Audio Boost (WebAudio GainNode up to 200% for quiet projector speakers)
  const boostLevels = [1.0, 1.5, 2.0];
  let boostIdx = 0;
  let audioCtx = null, gainNode = null, srcNode = null;

  // 4K Clarity Engine & Picture Presets (WebGL FidelityFX CAS + Projector Optics + Auto-Fallback)
  const picPresets = [
    { key: "4kultra",  cls: "pic-4kultra", label: "4K: Ultra",  gl: true,  sharp: 0.78, cont: 1.09, black: -0.015, vib: 0.18, bright: 0.00 },
    { key: "4kdark",   cls: "pic-4kdark",  label: "4K: Dark",   gl: true,  sharp: 0.86, cont: 1.14, black: -0.025, vib: 0.14, bright: -0.01 },
    { key: "4kbright", cls: "pic-bright",  label: "4K: Bright", gl: true,  sharp: 0.72, cont: 1.08, black: -0.005, vib: 0.22, bright: 0.09 },
    { key: "vivid",    cls: "pic-vivid",   label: "4K: Vivid",  gl: true,  sharp: 0.62, cont: 1.12, black: -0.010, vib: 0.32, bright: 0.02 },
    { key: "normal",   cls: "",            label: "Pic: Normal", gl: false, sharp: 0.00, cont: 1.00, black: 0.000,  vib: 0.00, bright: 0.00 }
  ];
  let picIdx = 0;
  try {
    const savedPic = parseInt(localStorage.getItem("vh_pic_idx") || "0", 10);
    if (!isNaN(savedPic) && savedPic >= 0 && savedPic < picPresets.length) picIdx = savedPic;
  } catch (e) {}
  let clarityParams = Object.assign({}, picPresets[picIdx]);
  let splitCompare = false;
  let statsVisible = false;
  let statsTimer = null;

  // WebGL GPU 4K Clarity Engine State
  const glCanvas = document.getElementById("glCanvas");
  const subOverlay = document.getElementById("subOverlay");
  const subOverlayText = document.getElementById("subOverlayText");
  const tunePanel = document.getElementById("tunePanel");
  const statsHud = document.getElementById("statsHud");
  let gl = null, glProg = null, glTex = null, glLoc = {}, glFailed = false, glActive = false;
  let glLoopHandle = null, glUsingVFC = false, glLastVideoTime = -1;
  let glEmaMs = 1.5, glSlowFrames = 0;

  function initClarityGL() {
    if (gl || glFailed) return !!gl;
    try {
      const opts = { alpha: false, antialias: false, depth: false, stencil: false, powerPreference: "high-performance", preserveDrawingBuffer: false };
      gl = glCanvas.getContext("webgl", opts) || glCanvas.getContext("experimental-webgl", opts);
      if (!gl) { glFailed = true; return false; }

      const vsSrc = `
        attribute vec2 aPos;
        varying vec2 vUv;
        void main() {
          vUv = vec2(aPos.x * 0.5 + 0.5, 0.5 - aPos.y * 0.5);
          gl_Position = vec4(aPos, 0.0, 1.0);
        }`;
      const fsSrc = `
        precision mediump float;
        uniform sampler2D uTex;
        uniform vec2 uTexel;
        uniform float uSharp;
        uniform float uCont;
        uniform float uBlack;
        uniform float uVib;
        uniform float uBright;
        uniform float uSplit;
        varying vec2 vUv;

        float luma(vec3 c) { return dot(c, vec3(0.299, 0.587, 0.114)); }

        void main() {
          vec3 e = texture2D(uTex, vUv).rgb;
          if (uSplit > 0.5) {
            if (abs(vUv.x - 0.5) < uTexel.x * 1.5) {
              gl_FragColor = vec4(0.22, 0.74, 0.97, 1.0);
              return;
            }
            if (vUv.x < 0.5) {
              gl_FragColor = vec4(e, 1.0);
              return;
            }
          }

          // 1) AMD FidelityFX CAS-inspired Contrast-Adaptive Sharpening (zero white-halo ringing)
          vec3 b = texture2D(uTex, vUv + vec2(0.0, -uTexel.y)).rgb;
          vec3 d = texture2D(uTex, vUv + vec2(-uTexel.x, 0.0)).rgb;
          vec3 f = texture2D(uTex, vUv + vec2( uTexel.x, 0.0)).rgb;
          vec3 h = texture2D(uTex, vUv + vec2(0.0,  uTexel.y)).rgb;

          vec3 mnRGB = min(min(min(d, e), min(f, b)), h);
          vec3 mxRGB = max(max(max(d, e), max(f, b)), h);
          vec3 rcpMx = 1.0 / max(mxRGB, vec3(0.001));
          vec3 amp = clamp(min(mnRGB, 1.0 - mxRGB) * rcpMx, 0.0, 1.0);
          amp = sqrt(amp);
          float peak = -1.0 / mix(8.0, 4.6, clamp(uSharp, 0.0, 1.0));
          vec3 w = amp * peak;
          vec3 sharp = clamp(((b + d + f + h) * w + e) / (1.0 + 4.0 * w), 0.0, 1.0);

          // Subtle halo-clamped micro-detail boost for 100"+ 1080p projector clarity
          vec3 avg4 = 0.25 * (b + d + f + h);
          float detail = clamp(luma(e - avg4), -0.075, 0.075) * (uSharp * 0.42);
          vec3 col = clamp(sharp + vec3(detail), 0.0, 1.0);

          // 2) Projector Black-Level Anchor + Filmic S-Curve Micro-Contrast
          col = clamp(col + vec3(uBright), 0.0, 1.0);
          col = clamp((col + uBlack) / max(0.05, 1.0 + uBlack), 0.0, 1.0);
          vec3 mid = (col - 0.5) * uCont + 0.5;
          // Smooth highlight & shadow rolloff so dark details and bright skies never clip
          col = clamp(mix(col, smoothstep(0.0, 1.0, clamp(mid, 0.0, 1.0)), clamp((uCont - 1.0) * 1.4, 0.0, 0.65)), 0.0, 1.0);
          if (uCont < 1.0) col = clamp(mid, 0.0, 1.0);

          // 3) Selective HDR-like Vibrance (protects skin tones)
          float mxC = max(col.r, max(col.g, col.b));
          float mnC = min(col.r, min(col.g, col.b));
          float sat = mxC - mnC;
          float vibAmt = (1.0 - sat) * uVib;
          float lum = luma(col);
          col = clamp(mix(vec3(lum), col, 1.0 + vibAmt), 0.0, 1.0);

          // 4) Subtle 8-bit Anti-Banding Triangular Dither for projector dark gradients
          float n = fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453);
          col = clamp(col + (n - 0.5) / 255.0, 0.0, 1.0);

          gl_FragColor = vec4(col, 1.0);
        }`;

      const compile = (type, src) => {
        const sh = gl.createShader(type);
        gl.shaderSource(sh, src);
        gl.compileShader(sh);
        if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(sh));
        return sh;
      };
      glProg = gl.createProgram();
      gl.attachShader(glProg, compile(gl.VERTEX_SHADER, vsSrc));
      gl.attachShader(glProg, compile(gl.FRAGMENT_SHADER, fsSrc));
      gl.linkProgram(glProg);
      if (!gl.getProgramParameter(glProg, gl.LINK_STATUS)) throw new Error("GL link failed");
      gl.useProgram(glProg);

      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, 1,1]), gl.STATIC_DRAW);
      const aPos = gl.getAttribLocation(glProg, "aPos");
      gl.enableVertexAttribArray(aPos);
      gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 0, 0);

      glTex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, glTex);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);

      ["uTex","uTexel","uSharp","uCont","uBlack","uVib","uBright","uSplit"].forEach(k => {
        glLoc[k] = gl.getUniformLocation(glProg, k);
      });
      gl.uniform1i(glLoc.uTex, 0);
      glCanvas.addEventListener("webglcontextlost", e => { e.preventDefault(); glFailed = true; stopClarityGL(); });
      return true;
    } catch (err) {
      gl = null;
      glFailed = true;
      return false;
    }
  }

  function resizeClarityCanvas() {
    if (!glActive || !videoEl.videoWidth || !videoEl.videoHeight) return;
    const stage = document.getElementById("videoStage");
    const sw = stage.clientWidth || window.innerWidth;
    const sh = stage.clientHeight || window.innerHeight;
    const va = videoEl.videoWidth / videoEl.videoHeight;
    const sa = sw / sh;
    let cssW = sw, cssH = sh;
    if (va > sa) { cssH = Math.round(sw / va); } else { cssW = Math.round(sh * va); }
    glCanvas.style.width = cssW + "px";
    glCanvas.style.height = cssH + "px";
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    let pxW = Math.min(1920, Math.max(videoEl.videoWidth, Math.round(cssW * dpr)));
    let pxH = Math.min(1080, Math.round(pxW / va));
    if (pxH > 1080) { pxH = 1080; pxW = Math.round(pxH * va); }
    if (glCanvas.width !== pxW || glCanvas.height !== pxH) {
      glCanvas.width = pxW;
      glCanvas.height = pxH;
    }
    if (gl) gl.viewport(0, 0, glCanvas.width, glCanvas.height);
  }
  window.addEventListener("resize", resizeClarityCanvas);

  function syncSubtitleOverlay() {
    if (!glActive) {
      subOverlay.classList.remove("active");
      return;
    }
    const tracks = videoEl.textTracks;
    let lines = [];
    if (tracks) {
      for (let i = 0; i < tracks.length; i++) {
        if (tracks[i].mode === "showing" && tracks[i].activeCues) {
          for (let j = 0; j < tracks[i].activeCues.length; j++) {
            const txt = (tracks[i].activeCues[j].text || "").replace(/<[^>]+>/g, "").trim();
            if (txt) lines.push(txt);
          }
        }
      }
    }
    if (lines.length) {
      subOverlayText.textContent = lines.join("\n");
      subOverlay.classList.add("active");
    } else {
      subOverlay.classList.remove("active");
    }
  }

  function renderClarityFrame(forceDraw) {
    if (!glActive || !gl || !videoEl.videoWidth || videoEl.readyState < 2) return;
    if (!forceDraw && videoEl.currentTime === glLastVideoTime && !videoEl.paused) return;
    glLastVideoTime = videoEl.currentTime;
    const t0 = performance.now();
    try {
      resizeClarityCanvas();
      gl.bindTexture(gl.TEXTURE_2D, glTex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, videoEl);
      gl.uniform2f(glLoc.uTexel, 1.0 / videoEl.videoWidth, 1.0 / videoEl.videoHeight);
      gl.uniform1f(glLoc.uSharp, clarityParams.sharp);
      gl.uniform1f(glLoc.uCont, clarityParams.cont);
      gl.uniform1f(glLoc.uBlack, clarityParams.black);
      gl.uniform1f(glLoc.uVib, clarityParams.vib);
      gl.uniform1f(glLoc.uBright, clarityParams.bright);
      gl.uniform1f(glLoc.uSplit, splitCompare ? 1.0 : 0.0);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      const dt = performance.now() - t0;
      glEmaMs = glEmaMs * 0.85 + dt * 0.15;
      // Zero-stutter protection: if slow embedded GPU takes >22ms repeatedly, auto-fallback to CSS
      if (dt > 22.0) {
        glSlowFrames++;
        if (glSlowFrames >= 20) {
          glFailed = true;
          stopClarityGL();
          showToast("Auto-switched to fast hardware mode for smooth playback");
        }
      } else {
        glSlowFrames = Math.max(0, glSlowFrames - 1);
      }
    } catch (e) {
      glFailed = true;
      stopClarityGL();
    }
    syncSubtitleOverlay();
  }

  function scheduleNextClarityFrame() {
    if (!glActive) return;
    if (typeof videoEl.requestVideoFrameCallback === "function") {
      glUsingVFC = true;
      glLoopHandle = videoEl.requestVideoFrameCallback(() => {
        renderClarityFrame(true);
        scheduleNextClarityFrame();
      });
    } else {
      glUsingVFC = false;
      glLoopHandle = requestAnimationFrame(() => {
        renderClarityFrame(false);
        scheduleNextClarityFrame();
      });
    }
  }

  function startClarityGL() {
    if (!playerModal.classList.contains("open") || !clarityParams.gl || glFailed) {
      stopClarityGL();
      return;
    }
    if (!initClarityGL()) { stopClarityGL(); return; }
    if (!glActive) {
      glActive = true;
      glSlowFrames = 0;
      glCanvas.classList.add("active");
      videoEl.classList.add("gl-hidden");
      resizeClarityCanvas();
      renderClarityFrame(true);
      scheduleNextClarityFrame();
    } else {
      renderClarityFrame(true);
    }
    updateSplitTags();
  }

  function stopClarityGL() {
    glActive = false;
    if (glLoopHandle !== null) {
      try {
        if (glUsingVFC && typeof videoEl.cancelVideoFrameCallback === "function") videoEl.cancelVideoFrameCallback(glLoopHandle);
        else cancelAnimationFrame(glLoopHandle);
      } catch (e) {}
      glLoopHandle = null;
    }
    glCanvas.classList.remove("active");
    videoEl.classList.remove("gl-hidden");
    subOverlay.classList.remove("active");
    updateSplitTags();
  }

  function updateSplitTags() {
    const show = splitCompare && glActive && playerModal.classList.contains("open");
    document.getElementById("splitTagL").classList.toggle("show", show);
    document.getElementById("splitTagR").classList.toggle("show", show);
    const b = document.getElementById("btnSplit");
    if (b) b.classList.toggle("btn-4k-on", splitCompare);
  }

  function syncTuneSliders() {
    document.getElementById("slSharp").value = Math.round(clarityParams.sharp * 100);
    document.getElementById("vSharp").textContent = Math.round(clarityParams.sharp * 100) + "%";
    document.getElementById("slCont").value = Math.round(clarityParams.cont * 100);
    document.getElementById("vCont").textContent = Math.round(clarityParams.cont * 100) + "%";
    document.getElementById("slBlack").value = Math.round(clarityParams.black * 1000);
    document.getElementById("vBlack").textContent = (clarityParams.black * 100).toFixed(1) + "%";
    document.getElementById("slVib").value = Math.round(clarityParams.vib * 100);
    document.getElementById("vVib").textContent = Math.round(clarityParams.vib * 100) + "%";
    document.getElementById("slBright").value = Math.round(clarityParams.bright * 100);
    document.getElementById("vBright").textContent = (clarityParams.bright >= 0 ? "+" : "") + Math.round(clarityParams.bright * 100) + "%";
  }

  function onTuneSlider() {
    clarityParams.gl = true;
    clarityParams.sharp = parseInt(document.getElementById("slSharp").value, 10) / 100.0;
    clarityParams.cont = parseInt(document.getElementById("slCont").value, 10) / 100.0;
    clarityParams.black = parseInt(document.getElementById("slBlack").value, 10) / 1000.0;
    clarityParams.vib = parseInt(document.getElementById("slVib").value, 10) / 100.0;
    clarityParams.bright = parseInt(document.getElementById("slBright").value, 10) / 100.0;
    syncTuneSliders();
    if (!glActive) startClarityGL();
    else renderClarityFrame(true);
  }

  function toggleTunePanel(forceOpen) {
    const open = (typeof forceOpen === "boolean") ? forceOpen : !tunePanel.classList.contains("open");
    tunePanel.classList.toggle("open", open);
    if (open) { syncTuneSliders(); wakeControls(); }
  }

  function toggleSplitCompare() {
    if (!clarityParams.gl) {
      applyPicturePreset(0, false);
    }
    splitCompare = !splitCompare;
    updateSplitTags();
    renderClarityFrame(true);
    showToast(splitCompare ? "Split A/B Compare ON (Original | 4K Clarity)" : "Split A/B Compare OFF");
  }

  function updateStatsHud() {
    if (!statsVisible || !playerModal.classList.contains("open")) return;
    let bufAhead = 0;
    try {
      const b = videoEl.buffered, ct = videoEl.currentTime || 0;
      for (let i = 0; i < b.length; i++) {
        if (b.start(i) <= ct + 0.5 && b.end(i) >= ct) { bufAhead = Math.max(0, b.end(i) - ct); break; }
      }
    } catch (e) {}
    let dropped = 0, total = 0;
    try {
      if (videoEl.getVideoPlaybackQuality) {
        const q = videoEl.getVideoPlaybackQuality();
        dropped = q.droppedVideoFrames || 0;
        total = q.totalVideoFrames || 0;
      }
    } catch (e) {}
    const eng = glActive ? ("WebGL CAS 4K (" + glEmaMs.toFixed(1) + "ms)") : (clarityParams.gl ? "CSS Clarity (Fast)" : "Native Direct");
    const outRes = glActive ? (glCanvas.width + "x" + glCanvas.height) : ((videoEl.videoWidth || 0) + "x" + (videoEl.videoHeight || 0));
    statsHud.innerHTML =
      "Source: <b>" + (videoEl.videoWidth || 0) + "x" + (videoEl.videoHeight || 0) + "</b> &rarr; Out: <b>" + outRes + "</b><br>" +
      "Engine: <b>" + eng + "</b> &bull; Mode: <b>" + picPresets[picIdx].label + "</b><br>" +
      "Buffer: <b>" + bufAhead.toFixed(1) + "s</b> &bull; Dropped: <b>" + dropped + "</b>" + (total ? (" / " + total) : "");
  }

  function toggleStatsHud(forceVal) {
    statsVisible = (typeof forceVal === "boolean") ? forceVal : !statsVisible;
    statsHud.classList.toggle("show", statsVisible);
    const b = document.getElementById("btnStats");
    if (b) b.classList.toggle("btn-4k-on", statsVisible);
    clearInterval(statsTimer);
    if (statsVisible) {
      updateStatsHud();
      statsTimer = setInterval(updateStatsHud, 1000);
    }
  }

  function resetTunePreset() {
    applyPicturePreset(picIdx, true);
  }

  function applyPicturePreset(idx, showMsg) {
    picPresets.forEach(p => { if (p.cls) document.body.classList.remove(p.cls); });
    picIdx = ((idx % picPresets.length) + picPresets.length) % picPresets.length;
    const p = picPresets[picIdx];
    clarityParams = Object.assign({}, p);
    if (p.cls) document.body.classList.add(p.cls);
    try { localStorage.setItem("vh_pic_idx", String(picIdx)); } catch (e) {}
    const btn = document.getElementById("btnPic");
    if (btn) {
      btn.textContent = p.label;
      btn.classList.toggle("btn-4k-on", p.gl);
    }
    syncTuneSliders();
    if (p.gl && playerModal.classList.contains("open")) startClarityGL();
    else stopClarityGL();
    if (showMsg) showToast("Picture: " + p.label + (p.gl && !glFailed ? " (WebGL CAS)" : ""));
    reportPlayerState();
  }

  // Sleep Timer
  const sleepOpts = [0, 30, 60, 90];
  let sleepIdx = 0;
  let sleepEndsAt = 0;

  const subSizes = ["sub-sm", "sub-md", "sub-lg", "sub-xl"];
  const subSizeLabels = ["S", "M", "L", "XL"];
  let subSizeIdx = 2;
  const speeds = [0.75, 1.0, 1.25, 1.5];
  let speedIdx = 1;

  const videoEl = document.getElementById("videoEl");
  const playerModal = document.getElementById("playerModal");
  const detailModal = document.getElementById("detailModal");
  const remoteHelpModal = document.getElementById("remoteHelpModal");

  function esc(s) { return String(s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
  function fmtTime(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return h > 0 ? (h + ":" + String(m).padStart(2,"0") + ":" + String(s).padStart(2,"0")) : (String(m).padStart(2,"0") + ":" + String(s).padStart(2,"0"));
  }
  function showToast(msg) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2400);
  }
  function updateCinemaBtn() {
    const b = document.getElementById("btnCinemaMode");
    b.textContent = libData.cinema_mode ? "Cinema Mode: ON" : "Cinema Mode: OFF";
    b.className = "btn " + (libData.cinema_mode ? "btn-cinema-on" : "");
  }
  function toggleCinemaMode(forceVal) {
    const want = (typeof forceVal === "boolean") ? forceVal : !libData.cinema_mode;
    fetch("/api/cinema_mode", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({enabled: want, title: currentItem ? currentItem.title : ""})
    }).then(r => r.json()).then(res => {
      libData.cinema_mode = !!res.cinema_mode;
      updateCinemaBtn();
      showToast(res.status || "Cinema Mode updated");
    }).catch(() => showToast("Could not update Cinema Mode"));
  }
  function refreshPosters() {
    fetch("/api/posters/refresh", { method: "POST" }).then(r => r.json()).then(res => {
      posterBust = "&p=" + Date.now();
      showToast(res.status || "Refreshing posters...");
      loadLibrary(true);
    }).catch(() => showToast("Poster refresh failed"));
  }
  function openRemoteHelp() { remoteHelpModal.classList.add("open"); }
  function closeRemoteHelp() { remoteHelpModal.classList.remove("open"); }

  function loadLibrary(force) {
    fetch("/api/library" + (force ? "?refresh=1" : "")).then(r => r.json()).then(d => {
      libData = d;
      if (activeTab === "movies" && !(d.movies_count > 0) && (d.total > 0)) activeTab = "all";
      updateCinemaBtn();
      renderTabs();
      renderGrid();
      if (force) showToast("Loaded " + (d.movies_count || 0) + " movies");
    }).catch(() => showToast("Failed to load library"));
  }

  function renderTabs() {
    const moviesCnt = libData.movies_count || 0;
    const contCnt = (libData.continue_watching || []).length;
    const favCnt = (libData.favorites || []).length;
    const usbCnt = (libData.usb_movies || []).length;
    const clipsCnt = libData.clips_count || 0;
    const tabs = [{ id: "movies", label: "Movies (" + moviesCnt + ")" }];
    if (contCnt > 0) tabs.push({ id: "continue", label: "Continue (" + contCnt + ")" });
    tabs.push({ id: "favorites", label: "Favorites (" + favCnt + ")" });
    if (usbCnt > 0) tabs.push({ id: "usb", label: "USB Drive (" + usbCnt + ")" });
    if (clipsCnt > 0) tabs.push({ id: "clips", label: "Personal Clips (" + clipsCnt + ")" });
    tabs.push({ id: "all", label: "All (" + (libData.total || 0) + ")" });

    document.getElementById("tabsRow").innerHTML = tabs.map(t =>
      '<button class="tab-chip ' + (activeTab === t.id ? 'active' : '') + '" data-tab="' + t.id + '" onclick="selectTab(\'' + t.id + '\')">' + esc(t.label) + '</button>'
    ).join("");
  }
  function selectTab(id) {
    activeTab = id;
    renderTabs();
    renderGrid();
  }
  function setSort(mode) {
    sortMode = mode;
    ["default", "az", "new", "unwatched"].forEach(m => {
      document.getElementById("st-" + m).classList.toggle("active", m === mode);
    });
    renderGrid();
  }

  function getVisibleItems() {
    const q = (document.getElementById("searchBox").value || "").trim().toLowerCase();
    let list = [];
    if (activeTab === "continue") list = list.concat(libData.continue_watching || []);
    else if (activeTab === "favorites") list = list.concat(libData.favorites || []);
    else if (activeTab === "usb") list = list.concat(libData.usb_movies || []);
    else if (activeTab === "clips") list = (libData.items || []).filter(i => i.is_clip);
    else if (activeTab === "movies") list = (libData.items || []).filter(i => !i.is_clip);
    else list = list.concat(libData.items || []);

    if (q) list = list.filter(i => i.title.toLowerCase().includes(q) || (i.cast || "").toLowerCase().includes(q) || i.folder.toLowerCase().includes(q));
    if (sortMode === "az") list.sort((a, b) => a.title.localeCompare(b.title));
    else if (sortMode === "new") list.sort((a, b) => (b.mtime || 0) - (a.mtime || 0));
    else if (sortMode === "unwatched") list = list.filter(i => !i.watched);
    return list;
  }

  function cardHtml(it) {
    const thumb = "/thumb?path=" + encodeURIComponent(it.rel) + posterBust;
    const rightTags = (it.favorite ? '<span class="tag tag-fav">FAV</span>' : '') +
      ((it.subtitles && it.subtitles.length) ? '<span class="tag tag-sub">CC</span>' : '');
    const extCls = it.browser_friendly ? '' : ' tag-mkv';
    const prog = it.percent > 0 ? '<div class="prog-track"><div class="prog-fill" style="width:' + it.percent + '%"></div></div>' : '';
    const resTxt = it.position >= 15 && !it.watched ? ('Resume ' + fmtTime(it.position)) : (it.watched ? 'Watched' : it.size_str);
    const castHtml = it.cast ? '<div class="card-cast">' + esc(it.cast) + '</div>' : '';
    return '<button class="card ' + (it.is_clip ? 'is-clip' : '') + '" data-rel="' + esc(it.rel) + '" onclick="openDetailByRel(this.dataset.rel)">' +
      '<div class="thumb-wrap"><img loading="lazy" src="' + thumb + '" alt="" />' +
      '<div class="tag-row"><span class="tag' + extCls + '">' + esc(it.ext) + '</span><span style="display:flex;gap:4px;">' + rightTags + '</span></div>' + prog + '</div>' +
      '<div class="card-body"><div class="card-title">' + esc(it.title) + '</div>' + castHtml +
      '<div class="card-meta"><span>' + esc(it.folder) + '</span><span>' + esc(resTxt) + '</span></div></div></button>';
  }

  function renderGrid() {
    const items = getVisibleItems();
    const grid = document.getElementById("mainGrid");
    grid.className = "grid" + (activeTab === "clips" ? " grid-clips" : "");
    if (!items.length) {
      grid.innerHTML = '<div class="empty-msg">No videos in this view. Try another tab or upload to /home/shared/Movies!</div>';
      return;
    }
    grid.innerHTML = items.map(cardHtml).join("");
  }

  function openDetailByRel(rel, fromSurprise) {
    const it = (libData.items || []).find(x => x.rel === rel);
    if (!it) return;
    detailItem = it;
    detailFromSurprise = !!fromSurprise;
    document.getElementById("dtPoster").src = "/thumb?path=" + encodeURIComponent(it.rel) + posterBust;
    document.getElementById("dtTitle").textContent = it.title;
    document.getElementById("dtCast").textContent = it.cast || (it.folder + " • " + it.filename);
    const pills = [it.folder, it.ext, it.size_str];
    if (it.subtitles && it.subtitles.length) pills.push(it.subtitles.length + " Subtitle(s)");
    if (it.watched) pills.push("Watched");
    document.getElementById("dtPills").innerHTML = pills.map(p => '<span class="tag">' + esc(p) + '</span>').join("");

    const hasResume = it.position >= 15 && !it.watched;
    document.getElementById("dtPlayBtn").textContent = hasResume ? ("Resume (" + fmtTime(it.position) + ")") : "Play Now";
    document.getElementById("dtRestartBtn").style.display = hasResume ? "inline-flex" : "none";
    document.getElementById("dtFavBtn").textContent = it.favorite ? "Unfavorite" : "Favorite";
    document.getElementById("dtRollBtn").style.display = detailFromSurprise ? "inline-flex" : "none";

    const fullUrl = window.location.origin + "/stream?path=" + encodeURIComponent(it.rel);
    const stripped = fullUrl.replace(/^https?:\/\//, "");
    document.getElementById("dtVlcBtn").href = "intent://" + stripped + "#Intent;scheme=http;type=video/*;package=org.videolan.vlc;end";
    document.getElementById("dtMxBtn").href = "intent://" + stripped + "#Intent;scheme=http;type=video/*;package=com.mxtech.videoplayer.ad;S.title=" + encodeURIComponent(it.title) + ";end";

    detailModal.classList.add("open");
    setTimeout(() => document.getElementById("dtPlayBtn").focus(), 40);
  }
  function closeDetail() { detailModal.classList.remove("open"); }
  function playDetailMovie(fromStart) {
    if (!detailItem) return;
    const target = detailItem;
    closeDetail();
    openPlayer(target, fromStart);
  }
  function toggleDetailFavorite() {
    if (!detailItem) return;
    fetch("/api/favorites", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ path: detailItem.rel })
    }).then(r => r.json()).then(res => {
      detailItem.favorite = !!res.favorite;
      document.getElementById("dtFavBtn").textContent = detailItem.favorite ? "Unfavorite" : "Favorite";
      showToast(detailItem.favorite ? "Added to Favorites" : "Removed from Favorites");
      loadLibrary(false);
    }).catch(() => {});
  }
  function surpriseMe() {
    const movies = (libData.items || []).filter(i => !i.is_clip);
    const pool = movies.filter(i => !i.watched);
    const src = pool.length ? pool : (movies.length ? movies : (libData.items || []));
    if (!src.length) { showToast("No movies found"); return; }
    const pick = src[Math.floor(Math.random() * src.length)];
    openDetailByRel(pick.rel, true);
  }

  function findNextInFolder(it) {
    const same = (libData.items || []).filter(x => x.folder === it.folder);
    const idx = same.findIndex(x => x.rel === it.rel);
    return (idx >= 0 && idx + 1 < same.length) ? same[idx + 1] : null;
  }

  function ensureAudioBoostGraph() {
    if (audioCtx) return;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    try {
      audioCtx = new AC();
      srcNode = audioCtx.createMediaElementSource(videoEl);
      gainNode = audioCtx.createGain();
      gainNode.gain.value = boostLevels[boostIdx];
      srcNode.connect(gainNode);
      gainNode.connect(audioCtx.destination);
    } catch (e) { audioCtx = null; }
  }
  function setAudioBoost(val) {
    const idx = boostLevels.indexOf(val);
    if (idx >= 0) boostIdx = idx;
    if (boostLevels[boostIdx] > 1.0) ensureAudioBoostGraph();
    if (audioCtx && audioCtx.state === "suspended") audioCtx.resume().catch(() => {});
    if (gainNode) gainNode.gain.value = boostLevels[boostIdx];
    const pct = Math.round(boostLevels[boostIdx] * 100);
    document.getElementById("btnBoost").textContent = "Audio: " + pct + "%";
    showToast("Dialogue Boost: " + pct + "%");
  }
  function cycleAudioBoost() {
    boostIdx = (boostIdx + 1) % boostLevels.length;
    setAudioBoost(boostLevels[boostIdx]);
  }

  function cyclePicture() {
    applyPicturePreset(picIdx + 1, true);
  }

  function setSleepMinutes(mins) {
    mins = parseInt(mins || 0, 10);
    sleepEndsAt = mins > 0 ? (Date.now() + mins * 60000) : 0;
    document.getElementById("btnSleep").textContent = mins > 0 ? ("Sleep: " + mins + "m") : "Sleep: Off";
    showToast(mins > 0 ? ("Sleep timer set: " + mins + " mins") : "Sleep timer off");
  }
  function cycleSleepTimer() {
    sleepIdx = (sleepIdx + 1) % sleepOpts.length;
    setSleepMinutes(sleepOpts[sleepIdx]);
  }

  function openPlayer(it, fromStart) {
    currentItem = it;
    nextItem = findNextInFolder(it);
    const streamPath = "/stream?path=" + encodeURIComponent(it.rel);
    const fullUrl = window.location.origin + streamPath;
    const castPart = it.cast ? ("  •  " + it.cast) : "";

    document.getElementById("pTitle").textContent = it.title;
    document.getElementById("pMeta").textContent = it.folder + "  •  " + it.ext + "  •  " + it.size_str + castPart;
    document.getElementById("btnM3u").href = "/playlist.m3u?path=" + encodeURIComponent(it.rel);

    const stripped = fullUrl.replace(/^https?:\/\//, "");
    document.getElementById("btnVlc").href = "intent://" + stripped + "#Intent;scheme=http;type=video/*;package=org.videolan.vlc;end";
    document.getElementById("btnMx").href = "intent://" + stripped + "#Intent;scheme=http;type=video/*;package=com.mxtech.videoplayer.ad;S.title=" + encodeURIComponent(it.title) + ";end";

    document.getElementById("mkvBanner").classList.toggle("show", !it.browser_friendly);
    document.getElementById("btnNextEp").style.display = nextItem ? "inline-flex" : "none";
    document.getElementById("nextUpBox").classList.remove("show");

    videoEl.pause();
    videoEl.innerHTML = "";
    videoEl.src = streamPath;
    (it.subtitles || []).forEach((s, idx) => {
      const tr = document.createElement("track");
      tr.kind = "subtitles"; tr.label = s.label || ("Sub " + (idx + 1)); tr.srclang = "en";
      tr.src = "/subtitle?path=" + encodeURIComponent(s.rel);
      if (idx === 0) tr.default = true;
      videoEl.appendChild(tr);
    });

    videoEl.playbackRate = speeds[speedIdx];
    playerModal.classList.add("open");
    wakeControls();

    const resumePos = (!fromStart && it.position >= 15 && !it.watched) ? it.position : 0;
    videoEl.onloadedmetadata = () => {
      document.getElementById("tDur").textContent = fmtTime(videoEl.duration);
      if (resumePos > 0 && resumePos < (videoEl.duration - 10)) {
        videoEl.currentTime = resumePos;
        showToast("Resumed at " + fmtTime(resumePos));
      }
      if (videoEl.textTracks && videoEl.textTracks.length > 0) videoEl.textTracks[0].mode = "showing";
      updateSubButton();
      applyPicturePreset(picIdx, false);
      playVideo();
    };
    videoEl.onerror = () => {
      document.getElementById("mkvBanner").classList.add("show");
      showToast("Use VLC or MX Player for this codec");
    };
    videoEl.onended = () => {
      saveProgressNow();
      if (nextItem) {
        document.getElementById("nextUpTitle").textContent = nextItem.title;
        document.getElementById("nextUpBox").classList.add("show");
      }
    };

    clearInterval(progressTimer);
    progressTimer = setInterval(saveProgressNow, 10000);
    reportPlayerState();
  }

  function closePlayer() {
    saveProgressNow();
    clearInterval(progressTimer);
    clearInterval(statsTimer);
    stopClarityGL();
    tunePanel.classList.remove("open");
    videoEl.pause();
    videoEl.removeAttribute("src");
    videoEl.load();
    playerModal.classList.remove("open", "idle");
    if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen().catch(() => {});
    currentItem = null;
    sleepEndsAt = 0;
    reportPlayerState();
    loadLibrary(false);
  }
  function playNextInFolder() { if (nextItem) openPlayer(nextItem, true); }
  function playVideo() {
    if (audioCtx && audioCtx.state === "suspended") audioCtx.resume().catch(() => {});
    videoEl.play().catch(() => {});
    reportPlayerState();
  }
  function pauseVideo() {
    videoEl.pause();
    reportPlayerState();
  }
  function togglePlay() { if (videoEl.paused) playVideo(); else pauseVideo(); }
  function seekBy(delta) {
    if (!videoEl.duration) return;
    videoEl.currentTime = Math.max(0, Math.min(videoEl.duration, (videoEl.currentTime || 0) + delta));
    wakeControls();
    reportPlayerState();
  }
  function onSeekInput(v) { if (videoEl.duration) videoEl.currentTime = (v / 1000.0) * videoEl.duration; }
  function toggleFullscreen() {
    if (!document.fullscreenElement) (playerModal.requestFullscreen || videoEl.requestFullscreen || (() => {})).call(playerModal);
    else if (document.exitFullscreen) document.exitFullscreen();
  }
  function saveProgressNow() {
    if (!currentItem || !videoEl.duration || isNaN(videoEl.duration)) return;
    fetch("/api/progress", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ path: currentItem.rel, position: videoEl.currentTime || 0, duration: videoEl.duration || 0 })
    }).catch(() => {});
  }
  function updateSubButton() {
    const tracks = videoEl.textTracks, btn = document.getElementById("btnSub");
    if (!tracks || !tracks.length) { btn.textContent = "Sub: None"; return; }
    for (let i = 0; i < tracks.length; i++) {
      if (tracks[i].mode === "showing") { btn.textContent = "Sub: " + (tracks[i].label || "On"); return; }
    }
    btn.textContent = "Sub: Off";
  }
  function cycleSubtitles() {
    const tracks = videoEl.textTracks;
    if (!tracks || !tracks.length) { showToast("No .srt/.vtt subtitles"); return; }
    let active = -1;
    for (let i = 0; i < tracks.length; i++) { if (tracks[i].mode === "showing") active = i; tracks[i].mode = "disabled"; }
    if (active + 1 < tracks.length) tracks[active + 1].mode = "showing";
    updateSubButton();
  }
  function cycleSubSize() {
    document.body.classList.remove(subSizes[subSizeIdx]);
    subSizeIdx = (subSizeIdx + 1) % subSizes.length;
    document.body.classList.add(subSizes[subSizeIdx]);
    document.getElementById("btnSubSz").textContent = "Size: " + subSizeLabels[subSizeIdx];
  }
  function cycleSpeed() {
    speedIdx = (speedIdx + 1) % speeds.length;
    videoEl.playbackRate = speeds[speedIdx];
    document.getElementById("btnSpeed").textContent = speeds[speedIdx].toFixed(2).replace(/0$/, "") + "x";
  }
  function copyStreamUrl() {
    if (!currentItem) return;
    const u = window.location.origin + "/stream?path=" + encodeURIComponent(currentItem.rel);
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(u).then(() => showToast("Direct stream URL copied!")).catch(() => showToast(u));
    else showToast(u);
  }
  function wakeControls() {
    playerModal.classList.remove("idle");
    clearTimeout(idleTimer);
    if (!videoEl.paused) idleTimer = setTimeout(() => { if (!videoEl.paused && playerModal.classList.contains("open")) playerModal.classList.add("idle"); }, 4000);
  }

  videoEl.addEventListener("timeupdate", () => {
    document.getElementById("tCur").textContent = fmtTime(videoEl.currentTime);
    if (videoEl.duration) {
      document.getElementById("seekBar").value = Math.round((videoEl.currentTime / videoEl.duration) * 1000);
      if (nextItem && (videoEl.duration - videoEl.currentTime) <= 20 && (videoEl.duration - videoEl.currentTime) > 1) {
        document.getElementById("nextUpTitle").textContent = nextItem.title;
        document.getElementById("nextUpBox").classList.add("show");
      }
    }
    if (sleepEndsAt > 0 && Date.now() >= sleepEndsAt) {
      sleepEndsAt = 0;
      pauseVideo();
      saveProgressNow();
      document.getElementById("btnSleep").textContent = "Sleep: Off";
      showToast("Sleep timer finished — paused");
    }
  });
  videoEl.addEventListener("play", () => { wakeControls(); if (clarityParams.gl) startClarityGL(); reportPlayerState(); });
  videoEl.addEventListener("pause", () => { playerModal.classList.remove("idle"); renderClarityFrame(true); saveProgressNow(); reportPlayerState(); });
  videoEl.addEventListener("seeked", () => { renderClarityFrame(true); syncSubtitleOverlay(); });
  videoEl.addEventListener("timeupdate", () => { if (glActive) syncSubtitleOverlay(); });

  // Live Phone/Telegram Remote Sync (lightweight 1.5s poll, zero WebSocket overhead)
  function reportPlayerState() {
    const remSleep = sleepEndsAt > 0 ? Math.max(0, Math.ceil((sleepEndsAt - Date.now()) / 60000)) : 0;
    fetch("/api/remote/state", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        playing: !!currentItem && !videoEl.paused,
        paused: !!currentItem && videoEl.paused,
        rel: currentItem ? currentItem.rel : "",
        title: currentItem ? currentItem.title : "",
        position: currentItem ? (videoEl.currentTime || 0) : 0,
        duration: currentItem ? (videoEl.duration || 0) : 0,
        volume: Math.round((videoEl.volume || 1) * 100),
        muted: !!videoEl.muted,
        boost: boostLevels[boostIdx],
        picture: picPresets[picIdx].label,
        sleep_minutes: remSleep
      })
    }).catch(() => {});
  }
  function handleRemoteCommand(cmd) {
    const act = cmd.action, pl = cmd.payload || {};
    if (act === "play") { if (currentItem) playVideo(); }
    else if (act === "pause") { if (currentItem) pauseVideo(); }
    else if (act === "toggle") { if (currentItem) togglePlay(); }
    else if (act === "seek") { seekBy(parseInt(pl.delta || 15, 10)); }
    else if (act === "volume") {
      videoEl.muted = false;
      videoEl.volume = Math.max(0, Math.min(1, (videoEl.volume || 1) + parseFloat(pl.delta || 0.1)));
      showToast("Vol " + Math.round(videoEl.volume * 100) + "%");
      reportPlayerState();
    } else if (act === "mute") { videoEl.muted = !videoEl.muted; showToast(videoEl.muted ? "Muted" : "Unmuted"); reportPlayerState(); }
    else if (act === "sub_cycle") { cycleSubtitles(); }
    else if (act === "sub_size") { cycleSubSize(); }
    else if (act === "audio_boost") { cycleAudioBoost(); }
    else if (act === "pic_cycle") { cyclePicture(); }
    else if (act === "split_compare") { toggleSplitCompare(); }
    else if (act === "stats_hud") { toggleStatsHud(); }
    else if (act === "sleep") { setSleepMinutes(pl.minutes || 0); }
    else if (act === "stop") { if (currentItem) closePlayer(); }
    else if (act === "surprise") { closePlayer(); surpriseMe(); }
    else if (act === "play_movie" && pl.rel) {
      const it = (libData.items || []).find(x => x.rel === pl.rel);
      if (it) { closeDetail(); openPlayer(it, !!pl.from_start); }
    }
  }
  function pollRemote() {
    fetch("/api/remote/poll?after=" + lastCmdId).then(r => r.json()).then(d => {
      if (d.seq > lastCmdId) lastCmdId = d.seq;
      (d.commands || []).forEach(handleRemoteCommand);
    }).catch(() => {});
  }
  setInterval(pollRemote, 1500);
  setInterval(reportPlayerState, 5000);

  // Full Spatial D-Pad / Projector Remote Navigation (Top Bar <-> Tabs <-> Poster Grid <-> Modals)
  function getFocusables(container) {
    return Array.from((container || document).querySelectorAll("button:not([style*='display: none']), a.btn, .card, .tab-chip"))
      .filter(el => el.offsetParent !== null);
  }
  function moveSpatial(els, dir) {
    if (!els.length) return;
    const cur = document.activeElement;
    const idx = els.indexOf(cur);
    if (idx === -1) { els[0].focus(); els[0].scrollIntoView({behavior: "smooth", block: "nearest"}); return; }
    const cr = cur.getBoundingClientRect();
    const cx = cr.left + cr.width / 2, cy = cr.top + cr.height / 2;
    let best = null, bestScore = 1e12;
    for (const el of els) {
      if (el === cur) continue;
      const r = el.getBoundingClientRect();
      const ex = r.left + r.width / 2, ey = r.top + r.height / 2;
      const dx = ex - cx, dy = ey - cy;
      if (dir === "ArrowRight" && dx <= 8) continue;
      if (dir === "ArrowLeft" && dx >= -8) continue;
      if (dir === "ArrowDown" && dy <= 10) continue;
      if (dir === "ArrowUp" && dy >= -10) continue;
      const primary = (dir === "ArrowLeft" || dir === "ArrowRight") ? Math.abs(dx) : Math.abs(dy);
      const cross = (dir === "ArrowLeft" || dir === "ArrowRight") ? Math.abs(dy) : Math.abs(dx);
      const score = primary + cross * 2.8;
      if (score < bestScore) { bestScore = score; best = el; }
    }
    if (best) {
      best.focus();
      best.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
    }
  }

  document.addEventListener("keydown", e => {
    if (playerModal.classList.contains("open")) {
      wakeControls();
      if (e.key === "Escape" || e.key === "Backspace" || e.key === "BrowserBack") {
        e.preventDefault();
        if (tunePanel.classList.contains("open")) { toggleTunePanel(false); return; }
        closePlayer();
      }
      else if (e.key === " " || e.key === "MediaPlayPause") { e.preventDefault(); togglePlay(); }
      else if (e.key === "ArrowRight") { e.preventDefault(); seekBy(15); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); seekBy(-15); }
      else if (e.key === "ArrowUp") { e.preventDefault(); videoEl.volume = Math.min(1, videoEl.volume + 0.1); showToast("Vol " + Math.round(videoEl.volume * 100) + "%"); }
      else if (e.key === "ArrowDown") { e.preventDefault(); videoEl.volume = Math.max(0, videoEl.volume - 0.1); showToast("Vol " + Math.round(videoEl.volume * 100) + "%"); }
      else if (e.key.toLowerCase() === "f") { e.preventDefault(); toggleFullscreen(); }
      else if (e.key.toLowerCase() === "p") { e.preventDefault(); cyclePicture(); }
      else if (e.key.toLowerCase() === "b") { e.preventDefault(); toggleSplitCompare(); }
      else if (e.key.toLowerCase() === "i") { e.preventDefault(); toggleStatsHud(); }
      else if (e.key.toLowerCase() === "c") { e.preventDefault(); cycleSubtitles(); }
      else if (e.key === "+" || e.key === "=") { e.preventDefault(); cycleSubSize(); }
      else if (e.key.toLowerCase() === "n") { e.preventDefault(); playNextInFolder(); }
      return;
    }
    if (remoteHelpModal.classList.contains("open")) {
      if (e.key === "Escape" || e.key === "Backspace") { e.preventDefault(); closeRemoteHelp(); }
      return;
    }
    if (detailModal.classList.contains("open")) {
      if (e.key === "Escape" || e.key === "Backspace") { e.preventDefault(); closeDetail(); return; }
      if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) {
        e.preventDefault();
        moveSpatial(getFocusables(detailModal), e.key);
      }
      return;
    }
    if (document.activeElement && document.activeElement.tagName === "INPUT") {
      if (e.key === "Escape") document.activeElement.blur();
      return;
    }
    if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) {
      e.preventDefault();
      moveSpatial(getFocusables(document), e.key);
    }
  });

  function applyCinTheme(mode) {
    const isClassic = (mode === "classic");
    document.body.classList.toggle("theme-classic", isClassic);
    const b = document.getElementById("btnCinTheme");
    if (b) b.innerHTML = isClassic ? "&#9889; Iron Man" : "&#9889; Stark HUD";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", isClassic ? "#05070B" : "#080406");
  }
  function toggleCinTheme() {
    const next = document.body.classList.contains("theme-classic") ? "ironman" : "classic";
    try { localStorage.setItem("vh_cin_ui_theme", next); } catch (e) {}
    applyCinTheme(next);
    showToast(next === "classic" ? "Classic Cinema UI" : "Stark Theater HUD");
  }
  applyCinTheme((function () { try { return localStorage.getItem("vh_cin_ui_theme") || "ironman"; } catch (e) { return "ironman"; } })());

  loadLibrary(false);
</script>
</body>
</html>
"""


PHONE_REMOTE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#080406">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>Projector Cinema Remote v__VERSION__</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { background: radial-gradient(circle at 12% 0%, rgba(185, 28, 28, 0.24), transparent 46%), #080406; color: #FEFCE8; padding: 14px 14px 70px; max-width: 520px; margin: 0 auto; }
  body.theme-classic { background: #05070B; color: #F8FAFC; }
  .hdr { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; gap: 6px; flex-wrap: wrap; }
  h1 { font-size: 1.2rem; color: #FACC15; }
  body.theme-classic h1 { color: #F87171; }
  .pill { font-size: 0.74rem; padding: 3px 10px; border-radius: 999px; background: #450D14; border: 1px solid #D97706; color: #FDE047; font-weight: 700; }
  body.theme-classic .pill { background: #0C1F38; border-color: #1D4ED8; color: #7DD3FC; }
  .ui-pill { flex: 0 0 auto; font-size: 0.72rem; padding: 4px 9px; border-radius: 999px; background: #0C2A44; border: 1px solid #38BDF8; color: #7DD3FC; font-weight: 700; cursor: pointer; }
  body.theme-classic .ui-pill { background: #1B2840; border-color: #2A3F63; color: #CBD5E1; }
  .card { background: linear-gradient(160deg, #160A0F, #0E070B); border: 1px solid rgba(245, 158, 11, 0.34); border-radius: 14px; padding: 13px; margin-bottom: 12px; }
  body.theme-classic .card { background: #101827; border-color: #1F2D45; }
  .card h2 { font-size: 0.76rem; color: #FACC15; text-transform: uppercase; letter-spacing: 0.7px; margin-bottom: 10px; display: flex; justify-content: space-between; }
  body.theme-classic .card h2 { color: #94A3B8; }
  .now-title { font-size: 1.05rem; font-weight: 800; color: #FEFCE8; margin-bottom: 4px; }
  .now-meta { font-size: 0.82rem; color: #7DD3FC; }
  .row { display: flex; gap: 8px; margin-top: 8px; }
  button, input { border-radius: 10px; border: none; font-size: 0.92rem; font-weight: 700; }
  button { flex: 1; padding: 11px 8px; background: #210F16; color: #FEFCE8; border: 1px solid rgba(245, 158, 11, 0.34); cursor: pointer; }
  body.theme-classic button { background: #1B2840; color: #F8FAFC; border-color: #2A3F63; }
  button:active { transform: scale(0.96); }
  .b-play { background: #059669; border-color: #34D399; }
  .b-pause { background: #D97706; border-color: #FBBF24; }
  .b-red { background: #DC2626; border-color: #FACC15; }
  .b-cyan { background: #0C2A44; border-color: #38BDF8; color: #7DD3FC; }
  input { width: 100%; padding: 9px 12px; background: #0B0508; color: #FFF; border: 1px solid rgba(245, 158, 11, 0.34); font-weight: 500; margin-bottom: 8px; }
  body.theme-classic input { background: #070C16; border-color: #334155; }
  .movie-list { max-height: 360px; overflow-y: auto; display: flex; flex-direction: column; gap: 7px; }
  .m-item { display: flex; align-items: center; gap: 10px; background: #14090D; border: 1px solid rgba(245, 158, 11, 0.28); border-radius: 10px; padding: 7px; }
  body.theme-classic .m-item { background: #090F1C; border-color: #1E2E4A; }
  .m-item img { width: 42px; height: 62px; border-radius: 6px; object-fit: cover; flex-shrink: 0; }
  .m-info { flex: 1; min-width: 0; }
  .m-t { font-size: 0.9rem; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .m-s { font-size: 0.74rem; color: #D6C7B2; margin-top: 2px; }
  .m-go { flex: 0 0 auto; padding: 8px 12px; font-size: 0.82rem; }
  #toast { position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%); background: #14090D; color: #38BDF8; border: 1px solid #FACC15; padding: 8px 16px; border-radius: 999px; font-size: 0.84rem; font-weight: 700; opacity: 0; transition: opacity 0.2s; pointer-events: none; }
  body.theme-classic #toast { background: #0F172A; border-color: #38BDF8; }
  #toast.show { opacity: 1; }
</style>
</head>
<body>
  <div class="hdr">
    <h1>Projector Remote</h1>
    <div style="display:flex;gap:6px;align-items:center;">
      <button type="button" id="cinRemUiBtn" class="ui-pill" onclick="toggleCinRemTheme()">&#9889; Stark HUD</button>
      <span class="pill" id="connPill">Connecting...</span>
    </div>
  </div>

  <div class="card">
    <h2>Now Playing on Projector <span id="stTime" style="color:#FBBF24;"></span></h2>
    <div class="now-title" id="stTitle">Idle — pick a movie below</div>
    <div class="now-meta" id="stMeta">Open http://&lt;server&gt;:8096 on your projector</div>
    <div class="row">
      <button class="b-play" onclick="sendCmd('play')">&#9654; Play</button>
      <button class="b-pause" onclick="sendCmd('pause')">&#10074;&#10074; Pause</button>
      <button class="b-red" onclick="sendCmd('stop')">Stop</button>
    </div>
    <div class="row">
      <button onclick="sendCmd('seek',{delta:-30})">-30s</button>
      <button onclick="sendCmd('seek',{delta:-15})">-15s</button>
      <button onclick="sendCmd('seek',{delta:15})">+15s</button>
      <button onclick="sendCmd('seek',{delta:60})">+1m</button>
    </div>
    <div class="row">
      <button onclick="sendCmd('volume',{delta:-0.1})">Vol -</button>
      <button onclick="sendCmd('mute')">Mute</button>
      <button onclick="sendCmd('volume',{delta:0.1})">Vol +</button>
      <button class="b-cyan" onclick="sendCmd('audio_boost')">Boost</button>
    </div>
    <div class="row">
      <button onclick="sendCmd('sub_cycle')">Subtitles</button>
      <button onclick="sendCmd('sub_size')">Sub Size</button>
      <button onclick="sendCmd('sleep',{minutes:30})">Sleep 30m</button>
      <button onclick="sendCmd('sleep',{minutes:60})">Sleep 60m</button>
    </div>
    <div class="row">
      <button class="b-cyan" onclick="sendCmd('pic_cycle')">4K Clarity Mode</button>
      <button onclick="sendCmd('split_compare')">Split A/B</button>
      <button onclick="sendCmd('stats_hud')">Stats HUD</button>
    </div>
    <div class="row">
      <button class="b-cyan" id="btnCm" onclick="toggleCinemaMode()">Cinema Mode</button>
      <button onclick="sendCmd('surprise')">Surprise Me</button>
    </div>
  </div>

  <div class="card">
    <h2>Launch Movie on Projector</h2>
    <input type="text" id="qBox" placeholder="Search movies..." oninput="renderMovies()" />
    <div class="movie-list" id="mList"></div>
  </div>

  <div id="toast"></div>

<script>
  let movies = [];
  let cmOn = false;
  let toastT = null;
  function esc(s) { return String(s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
  function fmt(sec) { sec = Math.max(0, Math.floor(sec || 0)); const m = Math.floor(sec/60), s = sec%60; return String(m).padStart(2,"0") + ":" + String(s).padStart(2,"0"); }
  function toast(msg) { const e = document.getElementById("toast"); e.textContent = msg; e.classList.add("show"); clearTimeout(toastT); toastT = setTimeout(() => e.classList.remove("show"), 2000); }

  function sendCmd(action, payload) {
    fetch("/api/remote/cmd", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ action: action, payload: payload || {} })
    }).then(r => r.json()).then(res => toast(res.status || ("Sent: " + action))).catch(() => toast("Connection error"));
  }
  function toggleCinemaMode() {
    fetch("/api/cinema_mode", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ enabled: !cmOn })
    }).then(r => r.json()).then(res => { cmOn = !!res.cinema_mode; toast(res.status || "Updated"); refreshState(); }).catch(() => {});
  }
  function renderMovies() {
    const q = (document.getElementById("qBox").value || "").trim().toLowerCase();
    const list = movies.filter(m => !m.is_clip && (!q || m.title.toLowerCase().includes(q)));
    document.getElementById("mList").innerHTML = list.map(m =>
      '<div class="m-item"><img src="/thumb?path=' + encodeURIComponent(m.rel) + '&p=20" />' +
      '<div class="m-info"><div class="m-t">' + esc(m.title) + '</div><div class="m-s">' + esc(m.cast || m.size_str) + '</div></div>' +
      '<button class="b-play m-go" onclick="sendCmd(\'play_movie\',{rel:' + JSON.stringify(m.rel) + '})">&#9654;</button></div>'
    ).join("") || '<div class="m-s">No movies found.</div>';
  }
  function refreshState() {
    fetch("/api/remote/state").then(r => r.json()).then(st => {
      cmOn = !!st.cinema_mode;
      document.getElementById("btnCm").textContent = cmOn ? "Cinema Mode: ON" : "Cinema Mode: OFF";
      document.getElementById("connPill").textContent = st.connected ? "Projector Live" : "Projector Standby";
      if (st.title) {
        document.getElementById("stTitle").textContent = st.title + (st.paused ? " [PAUSED]" : " [PLAYING]");
        document.getElementById("stTime").textContent = fmt(st.position) + " / " + fmt(st.duration);
        document.getElementById("stMeta").textContent = "Vol " + st.volume + "% | Boost " + Math.round((st.boost || 1)*100) + "%" + (st.sleep_minutes ? (" | Sleep " + st.sleep_minutes + "m") : "");
      } else {
        document.getElementById("stTitle").textContent = "Idle — tap a movie below to launch";
        document.getElementById("stTime").textContent = "";
        document.getElementById("stMeta").textContent = st.connected ? "Projector screen is ready" : "Open :8096 on your projector browser";
      }
    }).catch(() => {});
  }
  function applyCinRemTheme(mode) {
    const isClassic = (mode === "classic");
    document.body.classList.toggle("theme-classic", isClassic);
    const b = document.getElementById("cinRemUiBtn");
    if (b) b.innerHTML = isClassic ? "&#9889; Iron Man" : "&#9889; Stark HUD";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", isClassic ? "#05070B" : "#080406");
  }
  function toggleCinRemTheme() {
    const next = document.body.classList.contains("theme-classic") ? "ironman" : "classic";
    try { localStorage.setItem("vh_cin_ui_theme", next); } catch (e) {}
    applyCinRemTheme(next);
    showToast(next === "classic" ? "Classic Remote" : "Stark HUD Remote");
  }
  applyCinRemTheme((function () { try { return localStorage.getItem("vh_cin_ui_theme") || "ironman"; } catch (e) { return "ironman"; } })());
  fetch("/api/library").then(r => r.json()).then(d => { movies = d.items || []; renderMovies(); });
  refreshState();
  setInterval(refreshState, 3000);
</script>
</body>
</html>
"""


class _ThreadingCinemaServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_cinema_handler(engine):
    class CinemaHandler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(15.0)
            super().setup()

        def log_message(self, format, *args):
            pass

        def _send_json(self, obj, status=200):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_HEAD(self):
            self._handle_get(head_only=True)

        def do_GET(self):
            self._handle_get(head_only=False)

        def _handle_get(self, head_only=False):
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)

            if parsed.path in ("/", "/index.html"):
                body = THEATER_HTML.replace("__VERSION__", CINEMA_VERSION).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
                return

            if parsed.path in ("/remote", "/remote/"):
                body = PHONE_REMOTE_HTML.replace("__VERSION__", CINEMA_VERSION).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
                return

            if parsed.path == "/api/health":
                self._send_json({
                    "service": "vickyhome-cinema",
                    "version": CINEMA_VERSION,
                    "media_root": engine.media_root,
                    "cinema_mode": engine.cinema_mode_active,
                    "ffmpeg": engine.has_ffmpeg,
                })
                return

            if parsed.path == "/api/library":
                force = params.get("refresh", ["0"])[0] == "1"
                self._send_json(engine.scan_library(force=force))
                return

            if parsed.path == "/api/progress":
                self._send_json({"progress": engine.get_progress_map()})
                return

            if parsed.path == "/api/favorites":
                self._send_json({"favorites": sorted(engine.get_favorites())})
                return

            if parsed.path == "/api/remote/poll":
                try:
                    after_id = int(params.get("after", ["0"])[0])
                except ValueError:
                    after_id = 0
                cmds, seq = engine.poll_remote_cmds(after_id)
                self._send_json({"commands": cmds, "seq": seq})
                return

            if parsed.path == "/api/remote/state":
                self._send_json(engine.get_player_state())
                return

            if parsed.path == "/playlist.m3u":
                rel = params.get("path", [""])[0]
                abs_p = safe_resolve_media_path(engine.media_root, rel)
                if not abs_p or not os.path.isfile(abs_p):
                    self.send_error(404, "Video not found")
                    return
                host_hdr = self.headers.get("Host") or f"127.0.0.1:{engine.cfg.get('PORT', '8096')}"
                stream_url = f"http://{host_hdr}/stream?path={urllib.parse.quote(rel)}"
                title = pretty_title(os.path.basename(abs_p))
                m3u = f"#EXTM3U\n#EXTINF:-1,{title}\n{stream_url}\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{Path(abs_p).stem}.m3u"')
                self.send_header("Content-Length", str(len(m3u)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(m3u)
                return

            if parsed.path == "/thumb":
                rel = params.get("path", [""])[0]
                abs_p = safe_resolve_media_path(engine.media_root, rel)
                if not abs_p or not os.path.isfile(abs_p):
                    svg = _fallback_poster_svg("Video")
                    self.send_response(200)
                    self.send_header("Content-Type", "image/svg+xml")
                    self.send_header("Content-Length", str(len(svg)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(svg)
                    return
                thumb_p, ctype = engine.get_or_generate_thumb(abs_p)
                if thumb_p and os.path.isfile(thumb_p):
                    data = Path(thumb_p).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype or "image/jpeg")
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(data)
                else:
                    ext = os.path.splitext(abs_p)[1].lstrip(".").upper()
                    svg = _fallback_poster_svg(pretty_title(os.path.basename(abs_p)), ext)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/svg+xml")
                    self.send_header("Cache-Control", "public, max-age=300")
                    self.send_header("Content-Length", str(len(svg)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(svg)
                return

            if parsed.path == "/subtitle":
                rel = params.get("path", [""])[0]
                abs_p = safe_resolve_media_path(engine.media_root, rel)
                if not abs_p or not os.path.isfile(abs_p) or os.path.splitext(abs_p)[1].lower() not in SUB_EXTS:
                    self.send_error(404, "Subtitle not found")
                    return
                raw_txt = read_text_with_fallback(abs_p)
                vtt = srt_to_vtt(raw_txt).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/vtt; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(vtt)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(vtt)
                return

            if parsed.path == "/stream":
                rel = params.get("path", [""])[0]
                abs_p = safe_resolve_media_path(engine.media_root, rel)
                if not abs_p or not os.path.isfile(abs_p):
                    self.send_error(404, "Video not found")
                    return
                ext = os.path.splitext(abs_p)[1].lower()
                if ext not in VIDEO_EXTS:
                    self.send_error(403, "Unsupported media type")
                    return

                st_f = os.stat(abs_p)
                file_size = st_f.st_size
                etag = f'"{st_f.st_mtime_ns}-{file_size}"'
                last_mod = email.utils.formatdate(st_f.st_mtime, usegmt=True)
                ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(abs_p)[0] or "application/octet-stream"

                # Optimize TCP socket for smooth, low-latency, buffer-free 1080p/4K streaming
                try:
                    self.connection.settimeout(30.0)
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1048576)
                except OSError:
                    pass

                range_hdr = self.headers.get("Range")
                if range_hdr:
                    rng = parse_range_header(range_hdr, file_size)
                    if rng is None:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.end_headers()
                        return
                    start, end = rng
                    length = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Cache-Control", "private, max-age=3600")
                    self.send_header("ETag", etag)
                    self.send_header("Last-Modified", last_mod)
                    self.end_headers()
                else:
                    start, end = 0, file_size - 1
                    length = file_size
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Cache-Control", "private, max-age=3600")
                    self.send_header("ETag", etag)
                    self.send_header("Last-Modified", last_mod)
                    self.end_headers()

                if head_only:
                    return

                # Zero-allocation reusable buffer prevents Python GC pauses during long movies
                buf = bytearray(min(STREAM_CHUNK_SIZE, max(65536, length)))
                mv = memoryview(buf)
                try:
                    with open(abs_p, "rb", buffering=0) as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            want = min(len(buf), remaining)
                            n = f.readinto(mv[:want])
                            if not n:
                                break
                            self.wfile.write(mv[:n])
                            remaining -= n
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    pass
                return

            self.send_error(404, "Not found")

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            content_len = min(32768, max(0, int(self.headers.get("Content-Length", 0))))
            raw = self.rfile.read(content_len) if content_len else b""
            data = {}
            if raw:
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    data = {}

            if parsed.path == "/api/progress":
                ok = engine.update_progress(data.get("path", ""), data.get("position", 0), data.get("duration", 0))
                self._send_json({"ok": ok})
                return

            if parsed.path == "/api/progress/clear":
                ok = engine.clear_progress(data.get("path", ""))
                self._send_json({"ok": ok})
                return

            if parsed.path == "/api/favorites":
                is_fav = engine.toggle_favorite(data.get("path", ""), data.get("favorite"))
                self._send_json({"ok": True, "favorite": is_fav})
                return

            if parsed.path == "/api/cinema_mode":
                want = bool(data.get("enabled", not engine.cinema_mode_active))
                _, msg = engine.toggle_cinema_mode(want, data.get("title", ""))
                self._send_json({"cinema_mode": engine.cinema_mode_active, "status": msg})
                return

            if parsed.path == "/api/posters/refresh":
                cleared = engine.clear_poster_misses()
                with SCAN_LOCK:
                    engine._scan_cache = None
                self._send_json({"ok": True, "cleared": cleared, "status": f"Poster cache refreshed ({cleared} retries queued)"})
                return

            if parsed.path == "/api/remote/cmd":
                action = str(data.get("action", "")).strip().lower()
                if not action:
                    self._send_json({"error": "Missing action"}, status=400)
                    return
                cmd = engine.enqueue_remote_cmd(action, data.get("payload") or {})
                labels = {
                    "play": "Projector: Play sent",
                    "pause": "Projector: Pause sent",
                    "toggle": "Projector: Play/Pause toggled",
                    "stop": "Projector: Playback stopped",
                    "seek": f"Projector: Seek {(data.get('payload') or {}).get('delta', 15)}s",
                    "mute": "Projector: Mute toggled",
                    "audio_boost": "Projector: Audio boost cycled",
                    "pic_cycle": "Projector: 4K Clarity mode cycled",
                    "split_compare": "Projector: Split A/B compare toggled",
                    "stats_hud": "Projector: Stats HUD toggled",
                    "sub_cycle": "Projector: Subtitles toggled",
                    "sub_size": "Projector: Subtitle size changed",
                    "sleep": f"Projector: Sleep timer {(data.get('payload') or {}).get('minutes', 0)}m",
                    "play_movie": "Projector: Launching movie...",
                    "surprise": "Projector: Picking surprise movie!",
                }
                self._send_json({"ok": True, "id": cmd["id"], "status": labels.get(action, f"Sent: {action}")})
                return

            if parsed.path == "/api/remote/state":
                engine.update_player_state(data)
                self._send_json({"ok": True})
                return

            self._send_json({"error": "Unknown endpoint"}, status=404)

    return CinemaHandler


def main():
    cfg = load_conf()
    host = cfg.get("HOST", "0.0.0.0")
    port = int(cfg.get("PORT", "8096"))
    engine = CinemaEngine(cfg)
    handler_cls = make_cinema_handler(engine)
    server = _ThreadingCinemaServer((host, port), handler_cls)

    def _shutdown(_sig, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    for _sn in ("SIGTERM", "SIGINT"):
        _sv = getattr(signal, _sn, None)
        if _sv is not None:
            try:
                signal.signal(_sv, _shutdown)
            except Exception:
                pass

    print(f"VickyHome Cinema v{CINEMA_VERSION} serving {engine.media_root} on http://{host}:{port}", flush=True)

    def _prewarm_posters():
        time.sleep(1.5)
        try:
            lib = engine.scan_library(force=True)
            for it in lib.get("items") or []:
                if engine.poster_fetch_enabled and not it.get("is_clip"):
                    engine.fetch_online_poster(it.get("title", ""))
        except Exception:
            pass

    threading.Thread(target=_prewarm_posters, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
