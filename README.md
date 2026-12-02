# All-in-One Low-RAM Home Server Suite (`homeserver_2026`)

Turn an old **1 GB RAM / 32-bit laptop** (like a Lenovo IdeaPad S10e running Debian) or a **Raspberry Pi** into a complete, self-hosted home server & smart wall display:

- **Network-Wide Ad Blocker** (AdGuard Home DNS)
- **Private Cloud & LAN File Server** (FileBrowser + Copyparty + Samba SMB with Recycle Bin + Safe USB Auto-Mount)
- **Zero-Config Remote Access** (Tailscale VPN + UFW Firewall + Cockpit Admin HUD)
- **Projector Home Cinema (`:8096`)** (Netflix-Style 10-Foot Dark Theater UI, D-Pad/Remote Navigation, Resume Watching, `.srt` Subtitles, USB Movie Shelf & VLC/MX Player Links — only ~18 MB RAM!)
- **7-Slide Fullscreen Wall Dashboard** (Clock, Weather, System/AdGuard Stats, All-Sky ISS Dome & ISRO Launches, 10 km Auto-Popup Flight Radar, and File-Server Photo Frame)
- **Hardened 2-Way Telegram Ops Bot** (On-demand OpenCV USB Security Camera with JPEG + 8s MP4 alerts, Daily Briefings, Overhead Flight Alerts, ISS Alerts, Gemini AI, and Real-Time SSH/`sudo` Intrusion Alerts)

---

## Live Wall Dashboard Screenshots (`1024x576` — `v1.9`)

| Main Dashboard (Clock, Weather, Events & Online Photos) | System Health Slide (Health Score, Bandwidth, Services & Security) |
| :---: | :---: |
| ![Main Slide](docs/screenshots/main-slide.png) | ![System Health](docs/screenshots/system-v12.png) |

| Full-Screen All-Sky ISS Dome & ISRO Manifest | Full-Screen 10 km Local Flight Radar (Auto-Popup) |
| :---: | :---: |
| ![Sky Dome Slide](docs/screenshots/sky-dome.png) | ![Flight Radar Slide](docs/screenshots/flight-radar.png) |

| Full-Screen File-Server Photo Gallery (Blurred Backdrop) |
| :---: |
| ![Server Photos Slide](docs/screenshots/server-photos.png) |

### What's New in `homeserver_2026` v1.9 — Projector Home Cinema (`:8096`)
- **Netflix-Style 10-Foot Projector Theater ([cinema/vickyhome-cinema.py](cinema/vickyhome-cinema.py)):** Pure Python stdlib media server (~15–18 MB RAM, 0% idle CPU — built for 1 GB / 32-bit hardware where Plex/Jellyfin cannot run). Open `http://<server-ip>:8096` in your Smart / Android Projector browser instead of raw FileBrowser!
- **Automatic Movie Posters & Cast by Title (Zero API Key):** Automatically cleans release filenames (e.g. `isaiDub.io_-_The_Odyssey_2026_1080p_HD.mp4` → `The Odyssey (2026)`), fetches & caches lightweight `360px` official HD movie posters + cast from **IMDb** / **Apple iTunes** in `/var/cache/vickyhome-cinema/posters/` (pre-warmed on startup, 2:3 vertical Netflix-style cards), while personal phone/camera clips automatically use `ffmpeg` frame thumbnails.
- **Projector Remote D-Pad & Keyboard Controls:** Navigate poster cards with arrow keys (`←`/`→`/`↑`/`↓` + `Enter`), and control playback with `Space` (play/pause), `←`/`→` (`±15s`), `↑`/`↓` (volume), `F` (fullscreen), `C` (subtitles), `+` (subtitle size `S/M/L/XL`), and `Esc`/`Back`.
- **Continue Watching + Instant Seeking:** RFC 7233 HTTP `206 Partial Content` byte-range streaming for smooth multi-GB seeking + server-side watch-position memory (`/var/lib/vickyhome-cinema/progress.json`).
- **Auto `.srt` / `.vtt` Subtitles & MKV Hardware Escape Hatch:** Automatically finds sidecar `.srt`/`.vtt` subtitles and converts `.srt` → WebVTT on the fly; includes one-tap **Open in VLC**, **MX Player**, **`.m3u` playlist**, and **Copy URL** buttons for `.mkv`/HEVC/AC3 files that projector browsers can't decode natively.
- **USB Drive Movie Shelf & Cinema Mode:** Plug in any USB drive (`/home/shared/USB-*` or `/media/usbdrive`) and movies appear instantly under **USB Drive Movies**; toggle **Cinema Mode** (in the Cinema UI or via Telegram `/cinema on`) to dim the Lenovo S10e wall display during movie night!
- **Fresh Non-Repeating Wall Photos & Disk Optimizer:** Upgraded `newdash25.py` to continuously rotate fresh Bing Daily (4 markets) + Picsum photos pre-resized once on download (~45 KB each) with a no-repeat shuffle deck, plus added safe [scripts/disk_optimize.sh](scripts/disk_optimize.sh) (APT cache + systemd journal vacuum + old rotated logs).

### Earlier Release Highlights (`v1.5` & `v1.2`)
- **4-Tab Installable PWA Phone Remote (`:8765`):** Added `/manifest.json`, **Projector Cinema (`:8096`)** quick-launch button, constant-time token auth, **Events CRUD manager**, **Alerts & Log viewer**, and **Live Settings editor**.
- **Unified `0–100` Server Health Score & Proactive Alerts:** Live health score (`OPTIMAL` / `WARN` / `CRITICAL`) on System slide, Phone Remote, `/api/health`, and Telegram `/health`.
- **Minimal Night Clock Screen & Real-Time Wall Alerts:** Pure-black, burn-in-shifted clock + temp sleep overlay (`[D]`, Phone Remote, `/night`), plus instant wall-screen flashes on security camera or SSH/sudo alerts.
- **Two-Way Telegram Wall Control & Server Ops:** `/dash`, `/health`, `/slide`, `/theme`, `/banner`, `/brightness`, `/timer`, `/night`, `/cinema`, optional `SECURITY_SCHEDULE`, `scripts/health_watchdog.sh` + `vickyhome-watchdog.timer`, `scripts/backup_configs.sh`, and `scripts/update.sh` (with `--rollback`).

---

## Complete Server Stack & Port Map

| Service | Port / Protocol | Purpose |
| :--- | :---: | :--- |
| **AdGuard Home** | `53/udp,tcp` & `:8081` (`:3000` setup) | Network-wide DNS ad & tracker blocking for every phone/TV on your Wi-Fi |
| **Projector Cinema** | `:8096` | Netflix-style dark movie theater over `/home/shared` & USB drives (D-pad remote, Resume, `.srt` subtitles, VLC/MX links) |
| **FileBrowser** | `:8080` | Clean web file manager over `/home/shared` (upload wall photos to `dashboard_photos` & movies to `Movies`) |
| **Copyparty** | `:3923` | Ultra-fast drag-and-drop file upload, resumable transfers & `/shr` share links |
| **Samba (SMB)** | `445/tcp` | Native Windows/macOS/Android LAN drive (`\\<server-ip>\shared`) with `.recycle` trash |
| **Wall Dashboard & Remote** | X11 + `:8765` | 7-slide fullscreen Tkinter display + mobile browser control panel |
| **Cockpit Server HUD** | `:9090` (HTTPS) | Browser-based Linux system monitor, terminal & service manager |
| **Tailscale VPN** | `tailscale0` | Encrypted remote access to all services from anywhere without router port-forwarding |
| **Telegram Ops & Security Bot** | Outbound HTTPS | 2-way owner-only Telegram bot + on-demand OpenCV USB security camera |
| **SSH & `sudo` Auth Alert** | Outbound HTTPS | Instant phone push alerts (Telegram / `ntfy.sh`) on SSH logins, brute-force & `sudo` |
| **Safe USB Auto-Mount** | `udev` | Plug in any formatted USB flash drive -> auto-mounts into `/home/shared/USB-Drive` |

---

## Full-Stack Architecture

```mermaid
flowchart TB
    subgraph Network["Network, Security & Remote Access"]
        AGH["AdGuard Home<br/>DNS :53 / UI :8081"]
        TS["Tailscale VPN (tailscale0)"]
        UFW["UFW Firewall"]
        COCKPIT["Cockpit HUD (:9090)"]
    end

    subgraph Storage["Private Cloud & Shared Storage (/home/shared)"]
        FB["FileBrowser (:8080)"]
        CP["Copyparty (:3923)"]
        SMB["Samba SMB + Recycle Bin"]
        USB["Safe USB Auto-Mount<br/>/media/usbdrive -> USB-Drive"]
        PHOTOS["/home/shared/dashboard_photos"]
        FB --- PHOTOS
        CP --- PHOTOS
        SMB --- PHOTOS
        USB --- FB
    end

    subgraph Display["Wall Display (X11 1024x576)"]
        DASH["newdash25.py<br/>7 Slides + News Bar"]
        HTTP["Phone Remote API (:8765)"]
        DASH --- HTTP
    end

    subgraph Bot["Hardened systemd Services (vickybot)"]
        TGBOT["vickyhome-telegram-bot.py<br/>OpenCV Security Cam + Alerts + AI"]
        TIMERS["systemd Timers<br/>07:30 Briefing / 21:00 Flight Recap"]
        AUTH["vickyhome-auth-alert.py<br/>/var/log/auth.log Monitor"]
    end

    subgraph Cameras["Dual USB Webcams (/dev/v4l/by-id)"]
        CAM1["External USB HD Cam (/dev/video0)"]
        CAM2["Built-in Webcam (/dev/video2)"]
    end

    PHOTOS -->|symlink ~/slides_local| DASH
    AGH -->|Stats API| DASH
    AGH -->|Stats API| TGBOT
    CAM1 -->|On-demand /security_on & /snapshot| TGBOT
    CAM2 -->|On-demand /snap| TGBOT
    HTTP -->|10 km Flight Cache| TGBOT
    TGBOT -->|JPEG / MP4 / Alerts| TG["Telegram Owner Chat"]
    TIMERS --> TGBOT
    AUTH -->|SSH & sudo Alerts| TG
```

---

## One-Command Full Installation (Debian / Ubuntu / Raspberry Pi OS)

Clone the repository onto your server and run the interactive installer (`install.sh` lets you pick **every** component or skip any you don't need — pass `--all` to install everything automatically):

```bash
git clone https://github.com/techtrainer20/homeserver_2026.git
cd homeserver_2026
sudo bash install.sh
```

After `install.sh` completes, finish these 4 quick personalization steps:

1. **AdGuard Home Ad-Blocker Setup (`:3000` -> `:8081`):**
   - Open `http://<server-ip>:3000` in your browser.
   - Set **Admin Web Interface** port to `8081` (so FileBrowser keeps `8080`) and **DNS Server** port to `53`.
   - Point your home Wi-Fi router's Primary DNS to `<server-ip>` to block ads across all phones, TVs, and laptops automatically.
2. **Dashboard Settings (`~/dashboard_config.json`):**
   - Set your `location_name`, `latitude`, `longitude`, `phone_control.token`, and `adguard` credentials.
   - Upload photos (`.jpg`, `.jpeg`, `.png`, `.webp`, `.bmp`, `.gif`) into `/home/shared/dashboard_photos` via FileBrowser (`:8080`), Copyparty (`:3923`), or Samba (`\\<server-ip>\shared`) — they appear automatically on **Page 6 (`Server Photos`)**!
3. **Telegram Bot & Auth Alerts (`/etc/vickyhome-tgbot.conf` & `/etc/vickyhome-alerts.conf`):**
   - Create a bot via `@BotFather` and get your numeric Telegram user ID via `@userinfobot`.
   - Fill in `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and optionally `GEMINI_API_KEY` and `ADGUARD_PASS`, then start the services:
     ```bash
     sudo systemctl start \
       vickyhome-telegram-bot.service \
       vickyhome-auth-alert.service \
       vickyhome-briefing.timer \
       vickyhome-flight-recap.timer
     ```
4. **Tailscale Remote Access:**
   - Run `sudo tailscale up` and sign in on both your server and phone to access FileBrowser, Copyparty, AdGuard Home, Cockpit, and the Dashboard Phone Remote securely from anywhere in the world.

---

## Feature Highlights

### 7-Slide Fullscreen Wall Dashboard (`dashboard/newdash25.py`)
Engineered in pure Python (`tkinter` + `Pillow`) with zero browser/Electron overhead (~1 GB RAM friendly):
- **Page 0 — Main:** Clock (`12h`/`24h`), live weather + animated icon, upcoming reminders, and online Bing/Picsum photos.
- **Page 1 — Weather Detail:** 12-hour forecast & rain-chance chart, sunrise/sunset, and moon phase.
- **Page 2 — System Health (`v1.2`):** CPU/RAM/Network 3-series sparklines, load average, disk & USB drive free space, router/internet ping, real-time RX/TX bandwidth, live core service chips (`AGH`, `FB`, `CP`, `SMB`, `TS`, `BOT`), Security Camera armed/event status, Tailscale status, and live **AdGuard Home** blocked queries.
- **Page 3 — Money & Quotes:** Currency/metals widget & daily quote card.
- **Page 4 — All-Sky ISS Dome & Space:** Stereographic sky dome with animated visible ISS pass arcs (`max elevation >= 25°`), real-time ISS telemetry, sun/moon almanac, and upcoming ISRO launches (`42° NE` beacon).
- **Page 5 — 10 km Flight Radar (Auto-Popup):** Dark CartoDB map tiles with `5 km` / `10 km` rings. Automatically switches full-screen whenever an aircraft enters `10 km` (`adsb.fi`/`OpenSky` + `adsbdb` routes) and restores the previous slide once clear.
- **Page 6 — Server Photos Gallery:** Recursively displays uploaded photos from `/home/shared/dashboard_photos` with EXIF rotation and an ambient blurred backdrop (zero portrait cropping).

### Hardened Telegram Bot & On-Demand OpenCV USB Security Camera (`telegram-bot/vickyhome-telegram-bot.py`)
Runs as unprivileged user `vickybot` inside a strict `systemd` sandbox (`ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `DevicePolicy=closed`, strict private-chat owner-only guard):
- **Inactive by Default (0% Idle CPU):** USB webcam stays closed until you send `security` or `/security_on`.
- **Motion + Person Detection:** Streams `640x480` V4L2 frames via `ffmpeg` into OpenCV `MOG2` background subtraction + conditional `HOG` person detection (`0.06s`/check).
- **Instant Photo + 8s Video Clip:** Immediately sends an annotated JPEG (`PERSON` / `MOTION` bounding boxes + timestamp) and an ~8-second H.264 MP4 clip (including ~1.8s pre-motion buffer) with a `45s` anti-spam cooldown and persistent timestamped log (`/var/lib/vickyhome-tgbot/security_events.log`).
- **Dual Camera Support:** External USB webcam handles `/security_on` & `/snapshot`; built-in laptop webcam stays separate for `/snap` (using persistent `/dev/v4l/by-id/` symlinks).
- **Generic USB Webcam Fix (`udev/99-usb-webcam-power.rules`):** Prevents cheap UVC webcams from hitting kernel `-75`/`-32` (`Input/output error`) after USB autosuspend.

---

## Telegram Commands & Dashboard Shortcuts

| Telegram Command | Action |
| :--- | :--- |
| `/dash` / `/health` | Live wall dashboard status & unified `0–100` server health score |
| `/slide <1-7\|name\|next\|pause>` | Switch wall display slides or pause/resume auto-rotation remotely |
| `/theme <auto\|day\|evening\|night\|oled>` | Switch wall display theme remotely |
| `/banner <text\|clear>` | Show a banner on the wall display (`!text` = urgent red, `?text` = amber) |
| `/brightness <20-100>` / `/timer <mins>` / `/night <on\|off>` | Adjust brightness, countdown timer, or minimal Night Clock screen |
| `/cinema [on\|off]` | Projector Cinema (`:8096`) library summary & toggle Cinema Mode (dims wall screen) |
| `/security_on` or `security` | Arm USB webcam motion & person security monitoring |
| `/security_off` or `security off` | Disarm monitoring and close webcam immediately |
| `/security_status` | Show armed state, cooldown, camera path & recent event log |
| `/snapshot` | Instant photo from external USB security webcam |
| `/snap` (`/cam`, `/photo`) | Instant photo from built-in webcam |
| `/flights` / `/recap` | Live aircraft within `10 km` & daily `9:00 PM` recap |
| `/sky` / `/briefing` | ISS passes, ISRO launches, weather & morning server briefing |
| `/status`, `/temp`, `/ram`, `/disk`, `/top`, `/services`, `/adguard` | Live server diagnostics & AdGuard stats |
| `/ai <question>` or plain text | Gemini AI assistant (`/clear` resets chat memory) |

**Dashboard Keyboard Shortcuts:** `[<-/->]` or `[1-7]` Switch slide · `[Space]` Pause rotation · `[N]` Next photo · `[P]` Server Photos · `[S]` Sky Dome (`[1-3]` selects ISS pass on Sky Dome) · `[M]` Flight Radar · `[T]` Cycle theme (`Day`/`Evening`/`Night`/`OLED`) · `[D]` Minimal Night Clock · `[B]` Night dim · `[F]` 12/24h · `[R]` Reload config/events · `[H]` Hints · `[Esc]` Exit

---

## Upgrading & Automated Verification (`v1.9`)

- **Safe One-Command Update (preserves all secrets & configs, validates syntax before deploy):**
  ```bash
  sudo bash scripts/update.sh          # pull, backup, verify, deploy
  sudo bash scripts/update.sh --rollback  # restore .bak files if needed
  ```
- **Private Config Backup (`0600` archives in `/var/backups/homeserver_2026/`, keeps last 7):**
  ```bash
  sudo bash scripts/backup_configs.sh
  ```
- **Run Automated Test Suite (zero external dependencies):**
  ```bash
  python3 tests/test_v19.py
  ```

---

## Repository Layout

```text
homeserver_2026/
├── install.sh                             # Interactive full-stack home server installer (v1.9)
├── README.md                              # Full architecture & setup guide
├── LICENSE                                # MIT License
├── requirements.txt                       # Python dependencies
├── cinema/
│   └── vickyhome-cinema.py                # Lightweight Netflix-style Projector Cinema server (:8096) (v1.9)
├── dashboard/
│   ├── newdash25.py                       # 7-slide fullscreen wall dashboard + :8765 PWA remote (v1.9)
│   ├── start_dashboard.sh                 # Single-instance launcher with crash-guard & log cap
│   ├── dashboard.desktop.example          # X11 desktop autostart entry
│   └── dashboard_config.example.json      # Sanitized dashboard configuration template
├── telegram-bot/
│   ├── vickyhome-telegram-bot.py          # Hardened 2-way Telegram bot + dashboard/cinema control + OpenCV cam (v1.9)
│   └── vickyhome-auth-alert.py            # Real-time SSH & sudo login/intrusion alert daemon (v1.9)
├── config/
│   ├── vickyhome-cinema.conf.example      # Projector Cinema config template (v1.9)
│   ├── vickyhome-tgbot.conf.example       # Sanitized Telegram bot config template
│   ├── vickyhome-alerts.conf.example      # Sanitized SSH/sudo alert config template
│   ├── copyparty.env.example              # Sanitized Copyparty credentials template
│   └── smb.conf.example                   # Samba LAN share + Recycle Bin config template
├── scripts/
│   ├── auto_usb_mount.sh                  # Safe, non-destructive USB drive auto-mount script
│   ├── disk_optimize.sh                   # Safe APT/journal/log disk optimizer (never touches media/configs)
│   ├── health_watchdog.sh                 # 0% idle-RAM service auto-healer & thermal/disk monitor
│   ├── backup_configs.sh                  # Private 0600 config backup with 7-archive retention
│   └── update.sh                          # Syntax-verified one-command updater & rollback helper
├── systemd/
│   ├── vickyhome-cinema.service           # Lightweight Projector Cinema (:8096) (v1.9)
│   ├── filebrowser.service                # FileBrowser (:8080)
│   ├── copyparty.service                  # Copyparty (:3923)
│   ├── vickyhome-telegram-bot.service     # Hardened Telegram bot & security cam
│   ├── vickyhome-auth-alert.service       # Real-time SSH/sudo alert monitor
│   ├── vickyhome-briefing.service/.timer  # Daily 7:30 AM briefing
│   ├── vickyhome-flight-recap.service/.timer # Daily 9:00 PM flight recap
│   └── vickyhome-watchdog.service/.timer  # 5-minute health watchdog timer
├── udev/
│   ├── 99-auto-usb-mount.rules            # Safe USB partition auto-mount rule
│   └── 99-usb-webcam-power.rules          # Disables broken UVC USB webcam autosuspend
├── tests/
│   └── test_v19.py                        # Automated unit, BMP, HTTP, Cinema & Telegram E2E test suite (v1.9)
└── docs/screenshots/                      # Privacy-blurred live dashboard screenshots
```

---

## Security & Safety Notes
- **Zero Secrets Committed:** All tokens, passwords, API keys, and chat IDs are strictly excluded via `.gitignore`; real configurations live only locally under `/etc/` and `~/dashboard_config.json`.
- **Safe USB Auto-Mount:** `scripts/auto_usb_mount.sh` strictly mounts already-formatted removable partitions and **never** runs `fdisk` or `mkfs` on disks.
- **UFW Firewall Safety:** `install.sh` opens `22/tcp` (SSH) before enabling UFW to prevent remote lockouts.

---

## License
MIT License — see [LICENSE](LICENSE).
