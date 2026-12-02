#!/usr/bin/env python3
"""
vickyhome-cinema.py (v1.9) - Lightweight Netflix-Style Projector Media Server (:8096)
Engineered for 1 GB RAM / 32-bit Debian home servers (Lenovo S10e / Raspberry Pi).
Zero heavy dependencies (Python 3 stdlib + optional ffmpeg for cached thumbnails).

Features:
- 10-foot dark theater UI built for Smart / Android Projector browsers
- Full D-pad / arrow-key / remote-control navigation with high-contrast focus ring
- RFC 7233 HTTP Byte-Range (206 Partial Content) streaming in 128 KB chunks
- Server-side "Continue Watching" resume position persistence
- Automatic .srt / .vtt subtitle discovery & on-the-fly .srt -> WebVTT conversion
- Adjustable big-screen subtitle size (S / M / L / XL) & playback speed
- One-tap "Open in VLC" / "Open in MX Player" Android intents + .m3u playlist for MKV/HEVC
- Plug & Play USB Drive shelf (/home/shared/USB-Drive) + folder/series Auto-Next
- Optional Cinema Mode integration to dim the wall dashboard (:8765) during playback
"""

CINEMA_VERSION = "1.9"

import hashlib
import html
import json
import mimetypes
import os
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
STREAM_CHUNK_SIZE = 128 * 1024
THUMB_SEM = threading.Semaphore(1)
POSTER_NET_SEM = threading.Semaphore(2)
PROGRESS_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()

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
    # Also allow symlinks inside media_root pointing to USB mount (/media/usbdrive)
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
    # Strip common site prefixes like "isaiDub io - " or "Moviesda Mobi - "
    s = re.sub(
        r"^(?:isai\s*dub|moviesda|tamilrockers|tamilmv|tamilyogi|kuttymovies|filmyzilla|vegamovies)"
        r"(?:\s+(?:io|in|net|com|org|mobi|pro|cc|co|tv|me))?\s*[-:]\s*",
        "",
        s,
        flags=re.I,
    )
    # Remove common release/quality tags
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
    # Format trailing/embedded release year cleanly: "Sigma 2026" -> "Sigma (2026)"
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
    """Split 'Collision Course (2026)' into ('Collision Course', 2026)."""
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


def _http_get_bytes(url, timeout=6, max_bytes=2 * 1024 * 1024):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux i686) VickyHomeCinema/1.9",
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
    """Zero-API-key movie poster lookup via IMDb Suggestion API (strong Indian + Hollywood coverage)."""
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
                want_words = set(want_norm.split())
                cand_words = set(cand_norm.split())
                overlap = len(want_words & cand_words)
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
                # Request lightweight 360px wide poster from Amazon CDN (fast on 1 GB RAM / 32-bit)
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
    """Zero-API-key fallback movie poster lookup via Apple iTunes Search API."""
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
    """Convert .srt subtitle text to valid WebVTT in pure Python."""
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
            # Strip unsafe script tags while preserving simple <i>/<b> styling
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
    """Parse HTTP Range header ('bytes=start-end'). Returns (start, end) or None."""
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
    """Find matching .srt / .vtt sidecar subtitles next to a video file."""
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
        self._progress = self._load_progress()

    def _load_progress(self):
        if not os.path.exists(self.progress_path):
            return {}
        try:
            with open(self.progress_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_progress(self):
        tmp = f"{self.progress_path}.tmp.{os.getpid()}"
        try:
            Path(self.state_dir).mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._progress, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.progress_path)
            return True
        except Exception as e:
            print(f"[cinema progress save err] {e}", file=sys.stderr, flush=True)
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
                # Completed -> mark watched & remove from Continue Watching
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
            # Cap history size to 500 items for tiny RAM/disk footprint
            if len(self._progress) > 500:
                oldest = sorted(self._progress.items(), key=lambda kv: kv[1].get("updated_at", 0))[:50]
                for k, _ in oldest:
                    self._progress.pop(k, None)
            return self._save_progress()

    def clear_progress(self, rel_path):
        rel = (rel_path or "").replace("\\", "/").lstrip("/")
        with PROGRESS_LOCK:
            self._progress.pop(rel, None)
            return self._save_progress()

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
        enriched = []
        folders = {}
        usb_items = []
        continue_items = []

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

            enriched.append(it)
            if it["is_usb"]:
                usb_items.append(it)
            fld = it["folder"]
            folders[fld] = folders.get(fld, 0) + 1

        continue_items.sort(key=lambda x: x["updated_at"], reverse=True)
        folder_list = [{"name": k, "count": v} for k, v in sorted(folders.items(), key=lambda kv: kv[0].lower())]

        return {
            "version": CINEMA_VERSION,
            "media_root": self.media_root,
            "total": len(enriched),
            "cinema_mode": self.cinema_mode_active,
            "continue_watching": continue_items[:12],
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
                subs = find_subtitles_for_video(abs_p, self.media_root)
                title = pretty_title(fname)
                meta = self.get_cached_meta(title)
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
        """Fetch and cache movie poster by title from IMDb / iTunes (zero API key)."""
        if not self.poster_fetch_enabled:
            return None, None
        base, yr = split_title_and_year(clean_title)
        norm_base = _normalize_match_str(base)
        if len(norm_base) < 2:
            return None, None
        # Skip obvious personal phone/camera clip names so they fall straight through to ffmpeg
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

        # Respect 24h negative cache so personal/non-movie clips don't hammer the network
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
                    # Invalidate scan cache so cast metadata appears on next refresh
                    with SCAN_LOCK:
                        self._scan_cache = None
                    return jpg_path, "image/jpeg"

            # Record negative miss so non-movie videos fall back instantly to ffmpeg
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
        # 1. Manual sidecar poster (poster.jpg / <movie>.jpg) always wins
        sidecar = find_sidecar_poster(video_abs)
        if sidecar and os.path.isfile(sidecar):
            ext = os.path.splitext(sidecar)[1].lower()
            return sidecar, MIME_OVERRIDES.get(ext, "image/jpeg")

        # 2. Automatic online movie poster by title (cached permanently on disk)
        clean_title = pretty_title(os.path.basename(video_abs))
        online_p, online_ct = self.fetch_online_poster(clean_title)
        if online_p and os.path.isfile(online_p):
            return online_p, online_ct

        # 3. Local ffmpeg video frame capture fallback (great for offline / personal videos)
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

        # Generate one lightweight thumbnail at a time so Atom CPU stays smooth during streaming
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
                # Retry near start for short clips (<90s)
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
            files = [
                os.path.join(self.thumb_dir, f)
                for f in os.listdir(self.thumb_dir)
                if f.endswith(".jpg")
            ]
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
    safe_t = html.escape((title or "Movie")[:28])
    safe_e = html.escape((ext or "VIDEO")[:6])
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#111827"/><stop offset="100%" stop-color="#1E293B"/>'
        '</linearGradient></defs>'
        '<rect width="320" height="180" fill="url(#g)"/>'
        '<circle cx="160" cy="78" r="30" fill="#E50914" fill-opacity="0.9"/>'
        '<polygon points="151,64 178,78 151,92" fill="#FFFFFF"/>'
        f'<rect x="14" y="14" width="54" height="22" rx="6" fill="#0F172A" stroke="#38BDF8" stroke-width="1"/>'
        f'<text x="41" y="29" text-anchor="middle" fill="#7DD3FC" font-family="sans-serif" font-size="11" font-weight="bold">{safe_e}</text>'
        f'<text x="160" y="148" text-anchor="middle" fill="#E2E8F0" font-family="sans-serif" font-size="14" font-weight="bold">{safe_t}</text>'
        '</svg>'
    ).encode("utf-8")


THEATER_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#05070B">
<title>VickyHome Cinema v__VERSION__</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  :root {
    --bg: #05070B; --panel: #0E1420; --card: #131B2B; --border: #1F2D45;
    --fg: #F8FAFC; --sub: #94A3B8; --red: #E50914; --cyan: #38BDF8; --green: #10B981; --amber: #F59E0B;
  }
  body { background: var(--bg); color: var(--fg); min-height: 100vh; overflow-x: hidden; }
  header {
    position: sticky; top: 0; z-index: 30; background: rgba(5, 7, 11, 0.94);
    border-bottom: 1px solid var(--border); padding: 14px 24px;
    display: flex; flex-wrap: wrap; align-items: center; gap: 14px; justify-content: space-between;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo-dot { width: 14px; height: 14px; border-radius: 50%; background: var(--red); box-shadow: 0 0 14px var(--red); }
  .brand h1 { font-size: 1.45rem; font-weight: 800; letter-spacing: 0.4px; }
  .brand span { font-size: 0.78rem; color: var(--cyan); background: #0C1F38; border: 1px solid #1D4ED8; border-radius: 999px; padding: 3px 9px; font-weight: 700; }
  .toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; flex: 1; justify-content: flex-end; }
  .search-in {
    background: var(--panel); color: var(--fg); border: 2px solid var(--border); border-radius: 10px;
    padding: 9px 14px; font-size: 1rem; min-width: 220px; max-width: 340px; flex: 1;
  }
  .search-in:focus { outline: none; border-color: var(--cyan); }
  .btn {
    background: var(--card); color: var(--fg); border: 2px solid var(--border); border-radius: 10px;
    padding: 9px 16px; font-size: 0.95rem; font-weight: 700; cursor: pointer; transition: transform 0.12s, border-color 0.12s, background 0.12s;
  }
  .btn:hover, .btn:focus { outline: none; border-color: var(--cyan); transform: scale(1.04); }
  .btn-red { background: var(--red); border-color: #F87171; color: #FFF; }
  .btn-cinema-on { background: #064E3B; border-color: var(--green); color: #A7F3D0; }
  .btn-amber { background: #78350F; border-color: var(--amber); color: #FEF3C7; }
  main { padding: 18px 24px 60px; max-width: 1500px; margin: 0 auto; }
  .folder-bar { display: flex; flex-wrap: wrap; gap: 9px; margin-bottom: 20px; }
  .chip {
    background: var(--panel); color: var(--sub); border: 2px solid var(--border); border-radius: 999px;
    padding: 7px 16px; font-size: 0.92rem; font-weight: 700; cursor: pointer;
  }
  .chip.active, .chip:focus { outline: none; background: var(--red); border-color: #FCA5A5; color: #FFF; }
  section { margin-bottom: 28px; }
  .sec-title { font-size: 1.2rem; font-weight: 800; margin-bottom: 12px; display: flex; align-items: center; gap: 10px; color: #E2E8F0; }
  .sec-badge { font-size: 0.78rem; color: var(--cyan); background: #0C1F38; border-radius: 999px; padding: 2px 10px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(195px, 1fr)); gap: 18px; }
  .card {
    background: var(--card); border: 3px solid transparent; border-radius: 14px; overflow: hidden;
    cursor: pointer; transition: transform 0.15s, border-color 0.15s, box-shadow 0.15s; position: relative;
    display: flex; flex-direction: column; text-align: left; color: inherit;
  }
  .card:hover, .card:focus {
    outline: none; transform: scale(1.045); border-color: var(--cyan);
    box-shadow: 0 12px 32px rgba(56, 189, 248, 0.28); z-index: 4;
  }
  .thumb-wrap { position: relative; width: 100%; aspect-ratio: 2/3; background: #090D16; overflow: hidden; }
  .thumb-wrap img { width: 100%; height: 100%; object-fit: cover; object-position: center top; display: block; }
  .card-cast { font-size: 0.76rem; color: #7DD3FC; margin-bottom: 5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .tag-row { position: absolute; top: 8px; left: 8px; right: 8px; display: flex; justify-content: space-between; gap: 6px; pointer-events: none; }
  .tag { background: rgba(5, 7, 11, 0.86); border: 1px solid #334155; color: #E2E8F0; font-size: 0.72rem; font-weight: 800; padding: 2px 7px; border-radius: 6px; }
  .tag-sub { color: #34D399; border-color: #065F46; }
  .tag-mkv { color: #FBBF24; border-color: #92400E; }
  .prog-track { position: absolute; left: 0; right: 0; bottom: 0; height: 5px; background: rgba(255,255,255,0.2); }
  .prog-fill { height: 100%; background: var(--red); }
  .card-body { padding: 12px 14px; flex: 1; display: flex; flex-direction: column; justify-content: space-between; }
  .card-title { font-size: 1.02rem; font-weight: 700; line-height: 1.3; margin-bottom: 6px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .card-meta { font-size: 0.8rem; color: var(--sub); display: flex; justify-content: space-between; gap: 8px; }
  .empty-msg { padding: 28px; text-align: center; color: var(--sub); background: var(--panel); border-radius: 14px; border: 1px solid var(--border); font-size: 1.05rem; }

  /* Fullscreen Theater Player */
  #playerModal {
    position: fixed; inset: 0; z-index: 80; background: #000000; display: none;
    flex-direction: column; justify-content: space-between;
  }
  #playerModal.open { display: flex; }
  #videoEl { width: 100%; height: 100%; background: #000; object-fit: contain; }
  .p-top, .p-bottom {
    position: absolute; left: 0; right: 0; z-index: 85; padding: 16px 24px;
    transition: opacity 0.25s;
  }
  .p-top { top: 0; background: linear-gradient(180deg, rgba(0,0,0,0.92), transparent); display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; }
  .p-bottom { bottom: 0; background: linear-gradient(0deg, rgba(0,0,0,0.95), transparent); }
  #playerModal.idle .p-top, #playerModal.idle .p-bottom { opacity: 0; pointer-events: none; }
  .p-title { font-size: 1.35rem; font-weight: 800; }
  .p-sub-meta { font-size: 0.86rem; color: #CBD5E1; margin-top: 2px; }
  .p-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .seek-row { display: flex; align-items: center; gap: 12px; margin-bottom: 10px; }
  .seek-bar { flex: 1; height: 10px; accent-color: var(--red); cursor: pointer; }
  .time-lbl { font-size: 0.95rem; font-weight: 700; min-width: 118px; text-align: center; font-variant-numeric: tabular-nums; }
  .ctrl-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
  .ctrl-group { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .mkv-banner {
    position: absolute; top: 76px; left: 50%; transform: translateX(-50%); z-index: 88;
    background: rgba(120, 53, 15, 0.94); border: 2px solid var(--amber); color: #FEF3C7;
    padding: 10px 18px; border-radius: 12px; font-size: 0.94rem; display: none; align-items: center; gap: 12px; max-width: 92%;
  }
  .mkv-banner.show { display: flex; flex-wrap: wrap; }
  .next-up {
    position: absolute; right: 26px; bottom: 132px; z-index: 88;
    background: rgba(14, 20, 32, 0.95); border: 2px solid var(--cyan); border-radius: 14px;
    padding: 14px 18px; display: none; max-width: 360px;
  }
  .next-up.show { display: block; }
  #toast {
    position: fixed; bottom: 22px; left: 50%; transform: translateX(-50%); z-index: 99;
    background: #0F172A; color: var(--cyan); border: 2px solid var(--cyan);
    padding: 10px 20px; border-radius: 999px; font-size: 0.95rem; font-weight: 700;
    opacity: 0; pointer-events: none; transition: opacity 0.2s;
  }
  #toast.show { opacity: 1; }

  /* Adjustable big-screen projector subtitle sizes */
  video::cue { background: rgba(0, 0, 0, 0.72); color: #FFFFFF; text-shadow: 0 2px 4px #000; }
  body.sub-sm video::cue { font-size: 1.05rem; }
  body.sub-md video::cue { font-size: 1.45rem; }
  body.sub-lg video::cue { font-size: 1.95rem; }
  body.sub-xl video::cue { font-size: 2.5rem; }
</style>
</head>
<body class="sub-lg">
  <header>
    <div class="brand">
      <div class="logo-dot"></div>
      <h1>VickyHome Cinema</h1>
      <span>v__VERSION__</span>
    </div>
    <div class="toolbar">
      <input type="text" id="searchBox" class="search-in" placeholder="Search movies & shows..." oninput="renderLibrary()" />
      <button id="btnCinemaMode" class="btn" onclick="toggleCinemaMode()">Cinema Mode: OFF</button>
      <button class="btn" onclick="refreshPosters()">Posters</button>
      <button class="btn" onclick="loadLibrary(true)">Refresh</button>
      <a class="btn" id="lnkFiles" style="text-decoration:none;" target="_blank">FileBrowser</a>
    </div>
  </header>

  <main>
    <div class="folder-bar" id="folderBar"></div>

    <section id="secContinue" style="display:none;">
      <div class="sec-title">Continue Watching <span class="sec-badge" id="cntContinue">0</span></div>
      <div class="grid" id="gridContinue"></div>
    </section>

    <section id="secUsb" style="display:none;">
      <div class="sec-title">USB Drive Movies <span class="sec-badge" id="cntUsb">0</span></div>
      <div class="grid" id="gridUsb"></div>
    </section>

    <section>
      <div class="sec-title"><span id="libHeading">All Movies &amp; Videos</span> <span class="sec-badge" id="cntAll">0</span></div>
      <div class="grid" id="gridAll"></div>
    </section>
  </main>

  <div id="playerModal" onmousemove="wakeControls()" onclick="wakeControls()">
    <div class="p-top">
      <div>
        <div class="p-title" id="pTitle">Movie</div>
        <div class="p-sub-meta" id="pMeta">--</div>
      </div>
      <div class="p-actions">
        <a class="btn btn-amber" id="btnVlc" style="text-decoration:none;">Open in VLC</a>
        <a class="btn btn-amber" id="btnMx" style="text-decoration:none;">MX Player</a>
        <a class="btn" id="btnM3u" style="text-decoration:none;">.m3u</a>
        <button class="btn" onclick="copyStreamUrl()">Copy URL</button>
        <button class="btn btn-red" onclick="closePlayer()">Back (Esc)</button>
      </div>
    </div>

    <div class="mkv-banner" id="mkvBanner">
      <span>No video or audio in browser? This file may use MKV/HEVC/AC3 — tap <b>Open in VLC</b> or <b>MX Player</b> above for smooth hardware playback!</span>
      <button class="btn" onclick="document.getElementById('mkvBanner').classList.remove('show')">OK</button>
    </div>

    <video id="videoEl" playsinline preload="metadata" crossorigin="anonymous"></video>

    <div class="next-up" id="nextUpBox">
      <div style="font-size:0.8rem;color:#38BDF8;font-weight:800;margin-bottom:4px;">NEXT IN FOLDER</div>
      <div id="nextUpTitle" style="font-size:1rem;font-weight:700;margin-bottom:10px;">--</div>
      <button class="btn btn-red" onclick="playNextInFolder()">Play Next Now</button>
    </div>

    <div class="p-bottom">
      <div class="seek-row">
        <span class="time-lbl" id="tCur">00:00</span>
        <input type="range" id="seekBar" class="seek-bar" min="0" max="1000" value="0" oninput="onSeekInput(this.value)" />
        <span class="time-lbl" id="tDur">00:00</span>
      </div>
      <div class="ctrl-row">
        <div class="ctrl-group">
          <button class="btn btn-red" id="btnPlay" onclick="togglePlay()">Pause</button>
          <button class="btn" onclick="seekBy(-15)">-15s</button>
          <button class="btn" onclick="seekBy(15)">+15s</button>
          <button class="btn" onclick="seekBy(60)">+1m</button>
          <button class="btn" id="btnNextEp" style="display:none;" onclick="playNextInFolder()">Next &gt;&gt;</button>
        </div>
        <div class="ctrl-group">
          <button class="btn" id="btnSub" onclick="cycleSubtitles()">Sub: Off</button>
          <button class="btn" id="btnSubSz" onclick="cycleSubSize()">Size: L</button>
          <button class="btn" id="btnSpeed" onclick="cycleSpeed()">1.0x</button>
          <button class="btn" onclick="clearCurrentProgress()">Reset Resume</button>
          <button class="btn" onclick="toggleFullscreen()">Fullscreen (F)</button>
        </div>
      </div>
    </div>
  </div>

  <div id="toast"></div>

<script>
  const host = window.location.hostname || "192.168.1.100";
  document.getElementById("lnkFiles").href = "http://" + host + ":8080/";

  let libData = { items: [], continue_watching: [], usb_movies: [], folders: [], cinema_mode: false };
  let activeFolder = "ALL";
  let currentItem = null;
  let nextItem = null;
  let progressTimer = null;
  let idleTimer = null;
  let toastTimer = null;
  const subSizes = ["sub-sm", "sub-md", "sub-lg", "sub-xl"];
  const subSizeLabels = ["S", "M", "L", "XL"];
  let subSizeIdx = 2;
  const speeds = [0.75, 1.0, 1.25, 1.5];
  let speedIdx = 1;

  const videoEl = document.getElementById("videoEl");
  const playerModal = document.getElementById("playerModal");

  function esc(s) {
    return String(s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  }
  function fmtTime(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (h > 0) return h + ":" + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
    return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
  }
  function showToast(msg) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2500);
  }
  function updateCinemaBtn() {
    const b = document.getElementById("btnCinemaMode");
    b.textContent = libData.cinema_mode ? "Cinema Mode: ON" : "Cinema Mode: OFF";
    b.className = "btn " + (libData.cinema_mode ? "btn-cinema-on" : "");
  }
  function toggleCinemaMode(forceVal) {
    const want = (typeof forceVal === "boolean") ? forceVal : !libData.cinema_mode;
    fetch("/api/cinema_mode", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({enabled: want, title: currentItem ? currentItem.title : ""})
    }).then(r => r.json()).then(res => {
      libData.cinema_mode = !!res.cinema_mode;
      updateCinemaBtn();
      showToast(res.status || "Cinema Mode updated");
    }).catch(() => showToast("Could not update Cinema Mode"));
  }

  function loadLibrary(force) {
    fetch("/api/library" + (force ? "?refresh=1" : ""))
      .then(r => r.json())
      .then(d => {
        libData = d;
        updateCinemaBtn();
        renderFolders();
        renderLibrary();
        if (force) showToast("Library refreshed (" + (d.total || 0) + " videos)");
      }).catch(() => showToast("Failed to load library"));
  }

  function renderFolders() {
    const bar = document.getElementById("folderBar");
    const chips = [{ name: "ALL", label: "All (" + (libData.total || 0) + ")" }];
    (libData.folders || []).forEach(f => chips.push({ name: f.name, label: f.name + " (" + f.count + ")" }));
    bar.innerHTML = chips.map(c =>
      '<button class="chip ' + (activeFolder === c.name ? 'active' : '') + '" onclick="selectFolder(' + JSON.stringify(c.name) + ')">' + esc(c.label) + '</button>'
    ).join("");
  }
  function selectFolder(name) {
    activeFolder = name;
    renderFolders();
    renderLibrary();
  }

  let posterBust = "&p=2";
  function refreshPosters() {
    fetch("/api/posters/refresh", { method: "POST" })
      .then(r => r.json())
      .then(res => {
        posterBust = "&p=" + Date.now();
        showToast(res.status || "Refreshing posters...");
        loadLibrary(true);
      }).catch(() => showToast("Poster refresh failed"));
  }
  function cardHtml(it) {
    const thumb = "/thumb?path=" + encodeURIComponent(it.rel) + posterBust;
    const subTag = (it.subtitles && it.subtitles.length) ? '<span class="tag tag-sub">CC ' + it.subtitles.length + '</span>' : '';
    const extCls = it.browser_friendly ? '' : ' tag-mkv';
    const prog = it.percent > 0 ? '<div class="prog-track"><div class="prog-fill" style="width:' + it.percent + '%"></div></div>' : '';
    const resTxt = it.position >= 15 && !it.watched ? ('Resume ' + fmtTime(it.position)) : (it.watched ? 'Watched' : it.size_str);
    const castHtml = it.cast ? '<div class="card-cast">' + esc(it.cast) + '</div>' : '';
    return '<button class="card" data-rel="' + esc(it.rel) + '" onclick="openItemByRel(this.dataset.rel)">' +
      '<div class="thumb-wrap"><img loading="lazy" src="' + thumb + '" alt="" />' +
      '<div class="tag-row"><span class="tag' + extCls + '">' + esc(it.ext) + '</span>' + subTag + '</div>' + prog + '</div>' +
      '<div class="card-body"><div class="card-title">' + esc(it.title) + '</div>' + castHtml +
      '<div class="card-meta"><span>' + esc(it.folder) + '</span><span>' + esc(resTxt) + '</span></div></div></button>';
  }

  function renderLibrary() {
    const q = (document.getElementById("searchBox").value || "").trim().toLowerCase();
    const cont = (libData.continue_watching || []).filter(i => !q || i.title.toLowerCase().includes(q));
    const secC = document.getElementById("secContinue");
    if (cont.length && activeFolder === "ALL" && !q) {
      secC.style.display = "block";
      document.getElementById("cntContinue").textContent = cont.length;
      document.getElementById("gridContinue").innerHTML = cont.map(cardHtml).join("");
    } else {
      secC.style.display = "none";
    }

    const usb = (libData.usb_movies || []).filter(i => !q || i.title.toLowerCase().includes(q));
    const secU = document.getElementById("secUsb");
    if (usb.length && activeFolder === "ALL" && !q) {
      secU.style.display = "block";
      document.getElementById("cntUsb").textContent = usb.length;
      document.getElementById("gridUsb").innerHTML = usb.map(cardHtml).join("");
    } else {
      secU.style.display = "none";
    }

    let items = (libData.items || []).filter(i => {
      if (activeFolder !== "ALL" && i.folder !== activeFolder) return false;
      if (q && !i.title.toLowerCase().includes(q) && !i.folder.toLowerCase().includes(q)) return false;
      return true;
    });
    document.getElementById("libHeading").textContent = activeFolder === "ALL" ? "All Movies & Videos" : activeFolder;
    document.getElementById("cntAll").textContent = items.length;
    const grid = document.getElementById("gridAll");
    if (!items.length) {
      grid.innerHTML = '<div class="empty-msg" style="grid-column:1/-1;">No videos found in ' + esc(libData.media_root || "/home/shared") + '. Upload movies via FileBrowser (:8080), Copyparty (:3923), Samba, or plug in a USB drive!</div>';
    } else {
      grid.innerHTML = items.map(cardHtml).join("");
    }
  }

  function openItemByRel(rel) {
    const it = (libData.items || []).find(x => x.rel === rel);
    if (it) openPlayer(it);
  }

  function findNextInFolder(it) {
    const same = (libData.items || []).filter(x => x.folder === it.folder);
    const idx = same.findIndex(x => x.rel === it.rel);
    return (idx >= 0 && idx + 1 < same.length) ? same[idx + 1] : null;
  }

  function openPlayer(it) {
    currentItem = it;
    nextItem = findNextInFolder(it);
    const streamPath = "/stream?path=" + encodeURIComponent(it.rel);
    const fullUrl = window.location.origin + streamPath;

    document.getElementById("pTitle").textContent = it.title;
    const castPart = it.cast ? ("  •  " + it.cast) : "";
    document.getElementById("pMeta").textContent = it.folder + "  •  " + it.ext + "  •  " + it.size_str + castPart;
    document.getElementById("btnM3u").href = "/playlist.m3u?path=" + encodeURIComponent(it.rel);

    // Android Projector / TV hardware player deep-links (zero server CPU transcoding!)
    const stripped = fullUrl.replace(/^https?:\/\//, "");
    document.getElementById("btnVlc").href = "intent://" + stripped + "#Intent;scheme=http;type=video/*;package=org.videolan.vlc;end";
    document.getElementById("btnMx").href = "intent://" + stripped + "#Intent;scheme=http;type=video/*;package=com.mxtech.videoplayer.ad;S.title=" + encodeURIComponent(it.title) + ";end";

    const mkvBan = document.getElementById("mkvBanner");
    mkvBan.classList.toggle("show", !it.browser_friendly);

    const btnNext = document.getElementById("btnNextEp");
    btnNext.style.display = nextItem ? "inline-block" : "none";
    document.getElementById("nextUpBox").classList.remove("show");

    // Clear old tracks and load video + .srt/.vtt subtitles
    videoEl.pause();
    videoEl.innerHTML = "";
    videoEl.src = streamPath;
    (it.subtitles || []).forEach((s, idx) => {
      const tr = document.createElement("track");
      tr.kind = "subtitles";
      tr.label = s.label || ("Sub " + (idx + 1));
      tr.srclang = "en";
      tr.src = "/subtitle?path=" + encodeURIComponent(s.rel);
      if (idx === 0) tr.default = true;
      videoEl.appendChild(tr);
    });

    videoEl.playbackRate = speeds[speedIdx];
    playerModal.classList.add("open");
    wakeControls();

    const resumePos = (it.position >= 15 && !it.watched) ? it.position : 0;
    videoEl.onloadedmetadata = () => {
      document.getElementById("tDur").textContent = fmtTime(videoEl.duration);
      if (resumePos > 0 && resumePos < (videoEl.duration - 10)) {
        videoEl.currentTime = resumePos;
        showToast("Resumed at " + fmtTime(resumePos));
      }
      if (videoEl.textTracks && videoEl.textTracks.length > 0) {
        videoEl.textTracks[0].mode = "showing";
      }
      updateSubButton();
      videoEl.play().catch(() => {});
    };
    videoEl.onerror = () => {
      mkvBan.classList.add("show");
      showToast("Browser could not decode this video — use Open in VLC or MX Player");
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
  }

  function closePlayer() {
    saveProgressNow();
    clearInterval(progressTimer);
    videoEl.pause();
    videoEl.removeAttribute("src");
    videoEl.load();
    playerModal.classList.remove("open", "idle");
    if (document.fullscreenElement && document.exitFullscreen) {
      document.exitFullscreen().catch(() => {});
    }
    currentItem = null;
    loadLibrary(false);
  }

  function playNextInFolder() {
    if (nextItem) openPlayer(nextItem);
  }

  function saveProgressNow() {
    if (!currentItem || !videoEl.duration || isNaN(videoEl.duration)) return;
    fetch("/api/progress", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ path: currentItem.rel, position: videoEl.currentTime || 0, duration: videoEl.duration || 0 })
    }).catch(() => {});
  }

  function clearCurrentProgress() {
    if (!currentItem) return;
    fetch("/api/progress/clear", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ path: currentItem.rel })
    }).then(() => {
      videoEl.currentTime = 0;
      showToast("Resume position reset");
    }).catch(() => {});
  }

  function togglePlay() {
    if (videoEl.paused) videoEl.play().catch(() => {});
    else videoEl.pause();
  }
  function seekBy(delta) {
    if (!videoEl.duration) return;
    videoEl.currentTime = Math.max(0, Math.min(videoEl.duration, (videoEl.currentTime || 0) + delta));
    wakeControls();
  }
  function onSeekInput(v) {
    if (!videoEl.duration) return;
    videoEl.currentTime = (v / 1000.0) * videoEl.duration;
  }
  function toggleFullscreen() {
    if (!document.fullscreenElement) {
      (playerModal.requestFullscreen || videoEl.requestFullscreen || (() => {})).call(playerModal);
    } else if (document.exitFullscreen) {
      document.exitFullscreen();
    }
  }
  function updateSubButton() {
    const tracks = videoEl.textTracks;
    const btn = document.getElementById("btnSub");
    if (!tracks || !tracks.length) { btn.textContent = "Sub: None"; return; }
    for (let i = 0; i < tracks.length; i++) {
      if (tracks[i].mode === "showing") {
        btn.textContent = "Sub: " + (tracks[i].label || "On");
        return;
      }
    }
    btn.textContent = "Sub: Off";
  }
  function cycleSubtitles() {
    const tracks = videoEl.textTracks;
    if (!tracks || !tracks.length) { showToast("No .srt/.vtt subtitles found"); return; }
    let active = -1;
    for (let i = 0; i < tracks.length; i++) {
      if (tracks[i].mode === "showing") active = i;
      tracks[i].mode = "disabled";
    }
    const nxt = active + 1;
    if (nxt < tracks.length) tracks[nxt].mode = "showing";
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
    const fullUrl = window.location.origin + "/stream?path=" + encodeURIComponent(currentItem.rel);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(fullUrl).then(() => showToast("Direct stream URL copied!")).catch(() => showToast(fullUrl));
    } else {
      showToast(fullUrl);
    }
  }
  function wakeControls() {
    playerModal.classList.remove("idle");
    clearTimeout(idleTimer);
    if (!videoEl.paused) {
      idleTimer = setTimeout(() => {
        if (!videoEl.paused && playerModal.classList.contains("open")) playerModal.classList.add("idle");
      }, 4200);
    }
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
  });
  videoEl.addEventListener("play", () => { document.getElementById("btnPlay").textContent = "Pause"; wakeControls(); });
  videoEl.addEventListener("pause", () => { document.getElementById("btnPlay").textContent = "Play"; playerModal.classList.remove("idle"); saveProgressNow(); });

  // Smart Projector Remote D-pad & Keyboard Navigation
  document.addEventListener("keydown", e => {
    const inPlayer = playerModal.classList.contains("open");
    if (inPlayer) {
      wakeControls();
      if (e.key === "Escape" || e.key === "Backspace" || e.key === "BrowserBack") { e.preventDefault(); closePlayer(); }
      else if (e.key === " " || e.key === "MediaPlayPause") { e.preventDefault(); togglePlay(); }
      else if (e.key === "ArrowRight") { e.preventDefault(); seekBy(15); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); seekBy(-15); }
      else if (e.key === "ArrowUp") { e.preventDefault(); videoEl.volume = Math.min(1, videoEl.volume + 0.1); showToast("Vol " + Math.round(videoEl.volume * 100) + "%"); }
      else if (e.key === "ArrowDown") { e.preventDefault(); videoEl.volume = Math.max(0, videoEl.volume - 0.1); showToast("Vol " + Math.round(videoEl.volume * 100) + "%"); }
      else if (e.key.toLowerCase() === "f") { e.preventDefault(); toggleFullscreen(); }
      else if (e.key.toLowerCase() === "c") { e.preventDefault(); cycleSubtitles(); }
      else if (e.key === "+" || e.key === "=") { e.preventDefault(); cycleSubSize(); }
      else if (e.key.toLowerCase() === "n") { e.preventDefault(); playNextInFolder(); }
      return;
    }
    // Library D-pad spatial navigation across movie cards
    if (document.activeElement && document.activeElement.tagName === "INPUT") return;
    if (["ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp"].includes(e.key)) {
      const cards = Array.from(document.querySelectorAll(".card"));
      if (!cards.length) return;
      const idx = cards.indexOf(document.activeElement);
      if (idx === -1) { e.preventDefault(); cards[0].focus(); return; }
      e.preventDefault();
      if (e.key === "ArrowRight") cards[Math.min(cards.length - 1, idx + 1)].focus();
      else if (e.key === "ArrowLeft") cards[Math.max(0, idx - 1)].focus();
      else {
        const curRect = cards[idx].getBoundingClientRect();
        const wantDown = e.key === "ArrowDown";
        let best = null, bestDist = 1e9;
        cards.forEach(c => {
          const r = c.getBoundingClientRect();
          if (wantDown ? r.top > curRect.top + 10 : r.top < curRect.top - 10) {
            const dist = Math.abs(r.left - curRect.left) * 2 + Math.abs(r.top - curRect.top);
            if (dist < bestDist) { bestDist = dist; best = c; }
          }
        });
        if (best) best.focus();
      }
    }
  });

  loadLibrary(false);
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
                    self.send_header("Cache-Control", "public, max-age=86400")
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

                file_size = os.path.getsize(abs_p)
                ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(abs_p)[0] or "application/octet-stream"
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
                    self.end_headers()
                else:
                    start, end = 0, file_size - 1
                    length = file_size
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()

                if head_only:
                    return

                try:
                    with open(abs_p, "rb") as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = f.read(min(STREAM_CHUNK_SIZE, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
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
                if engine.poster_fetch_enabled:
                    engine.fetch_online_poster(it.get("title", ""))
        except Exception:
            pass

    threading.Thread(target=_prewarm_posters, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
