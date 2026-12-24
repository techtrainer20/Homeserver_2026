# All-in-One Low-RAM Home Server Suite (`homeserver_2026`)

Turn an old **1 GB RAM / 32-bit laptop** (like a Lenovo IdeaPad S10e running Debian) or a **Raspberry Pi** into a complete, self-hosted home server & smart wall display:

- **Network-Wide Ad Blocker** (AdGuard Home DNS)
- **Private Cloud & LAN File Server** (FileBrowser + Copyparty + Samba SMB with Recycle Bin + Safe USB Auto-Mount)
- **Zero-Config Remote Access** (Tailscale VPN + UFW Firewall + Cockpit Admin HUD)
- **Projector Home Cinema (`:8096`)** (Netflix-Style 10-Foot Dark Theater UI, D-Pad/Remote Navigation, Resume Watching, `.srt` Subtitles, USB Movie Shelf & VLC/MX Player Links — only ~18 MB RAM!)
- **7-Slide Fullscreen Wall Dashboard** (Clock, Weather, System/AdGuard Stats, All-Sky ISS Dome & ISRO Launches, 10 km Auto-Popup Flight Radar, and File-Server Photo Frame)
- **Hardened 2-Way Telegram Ops Bot** (On-demand OpenCV USB Security Camera with JPEG + 8s MP4 alerts, Daily Briefings, Overhead Flight Alerts, ISS Alerts, Gemini AI, and Real-Time SSH/`sudo` Intrusion Alerts)

---

## Live Wall Dashboard Screenshots (`1024x576` — `v4.1`)

| Main Dashboard (Clock, Weather, Events & Online Photos) | System Health Slide (Health Score, Bandwidth, Services & Security) |
| :---: | :---: |
| ![Main Slide](docs/screenshots/main-slide.png) | ![System Health](docs/screenshots/system-v12.png) |

| Full-Screen All-Sky ISS Dome & ISRO Manifest | Full-Screen 10 km Local Flight Radar (Auto-Popup) |
| :---: | :---: |
| ![Sky Dome Slide](docs/screenshots/sky-dome.png) | ![Flight Radar Slide](docs/screenshots/flight-radar.png) |

| Full-Screen File-Server Photo Gallery (Blurred Backdrop) |
| :---: |
| ![Server Photos Slide](docs/screenshots/server-photos.png) |

### What's New in `homeserver_2026` v5.0 — 4K Ambient Lounge, AI Morning Anchor & Smart Arrival Board
- **🌌 4K Projector Ambient Lounge (`http://<server-ip>/ambient`):** Zero-server-RAM procedural GPU scenes (**Cozy Fireplace**, **Monsoon Rain on Glass**, **Deep Space Aurora**, **2027 Fireworks Sky**) with real-time browser-synthesized WebAudio soundscapes (fire crackle, rain/thunder, ambient drone, firework pops — zero MP3s, zero buffering!), auto-hiding HUD, live clock/weather pill, and 1-tap wall dimmer.
- **🎙️ AI Morning Anchor (inside VickyHome Hub):** 1-tap spoken 45-second home broadcast written by your Free **Groq / Gemini AI** (with offline fallback) combining live Thalavapalayam weather, upcoming festivals, top India/World headlines, and server health — read aloud via browser Web Speech Synthesis (`0 MB` server RAM).
- **🏠 "Who's Home" Smart Arrival Board:** Passive `/proc/net/arp` LAN presence monitor (`< 1 MB` RAM, 3-minute Wi-Fi-sleep grace period) with 1-tap **+ Add This Phone** / **Scan LAN Phones** and automatic **"Welcome Home!"** banner flashes on your Wall Display on arrival.

### Earlier Release (`v4.1`) — VickyHome Hub PWA, 4K Projector Clarity, Safe AI Auto-Healer & Hardware Tuning
- **VickyHome Hub Unified Control Center (`:80`, [hub/vickyhome-hub.py](hub/vickyhome-hub.py)):** One installable PWA web app (`http://<server-ip>`) bringing every feature into 7 clean tabs (~14 MB RAM, pure Python stdlib): **Home Overview**, **Wall Display**, **Projector Cinema**, **1-Tap Wi-Fi & Bluetooth Manager (`nmcli` + `bluetoothctl`)**, **AdGuard 1-Tap Domain Block/Allow**, **AI Guard & Safe Service Restarts**, and **Maintenance Tools**.
- **Projector 4K-Like Clarity Engine (`:8096`, [cinema/vickyhome-cinema.py](cinema/vickyhome-cinema.py)):** Real-time client GPU **WebGL FidelityFX CAS** sharpening + projector black-depth / filmic micro-contrast + HDR vibrance + 8-bit anti-banding dither, live **Split-Screen A/B Compare (`[B]`)**, **4K Tune sliders**, **Playback/Buffer Stats HUD (`[I]`)**, and **512 KB zero-allocation HTTP Range streaming** (`TCP_NODELAY`, `ETag`/`Cache-Control`, zero quality loss).
- **Safe AI Auto-Healer (`v3.1`, [scripts/vickyhome-ai-healer.py](scripts/vickyhome-ai-healer.py)):** Runs every 5 minutes via systemd timer (**0 MB idle RAM**) with automatic **Free AI failover** (**Google Gemini Free** → **Groq Free `openai/gpt-oss-20b` / `qwen/qwen3.8-27b` / `openai/gpt-oss-120b`** → **OpenRouter Free** → **Offline Local SRE Engine**), strict allowlisted auto-healing (never arbitrary shell), secret scrubbing, cooldown caps, Telegram alerts, and `/heal` bot commands.
- **Wall Dashboard Live USB & External Webcam Icons + Cooler 8 FPS FX:** Auto-detects plugged-in USB drives (`USB`) and external USB webcams (`CAM`, ignoring built-in `Lenovo EasyCamera`) via `/sys` with compact vector header pills, plus **Minimal Night Clock (`/api/night_sleep`)** and **Health Score**.
- **1 GB Netbook Server & Hardware Optimization Suite:** Lazy-loads OpenCV/NumPy in Telegram bot (**-60 MB RAM**), [scripts/optimize_server.sh](scripts/optimize_server.sh), [scripts/optimize_hardware.sh](scripts/optimize_hardware.sh) (`schedutil`, `1024 KB` HDD/USB read-ahead, USB webcam stability, `zram0 page-cluster=0`, Cinema/AdGuard QoS), and [scripts/enable_wifi_bt.sh](scripts/enable_wifi_bt.sh) for Broadcom BCM4312 + Bluetooth.

### Earlier Release (`v3.0`) — Automatic Event & Festival Celebration Engine (2027 Fireworks!)
- **Auto Event-Triggered Themes & Live Canvas Animations:** Automatically switches the entire wall dashboard palette and renders lightweight (~12 FPS, 0% idle CPU on normal days) Tkinter Canvas animations whenever a holiday or custom event in `~/dashboard_events.json` arrives:
  - **🎆 New Year 2027 (`Dec 31` live countdown & `Jan 1–2`):** Midnight Royal Gold theme + exploding multi-color **Fireworks** + live `COUNTDOWN TO 2027: HHh MMm SSs` banner!
  - **🎄 Christmas (`Dec 24–25`):** Evergreen & Crimson Gold theme + gentle drifting **Snowflakes**.
  - **🪔 Diwali / Deepavali / Karthigai Deepam:** Royal Maroon & Diya Gold theme + floating golden sparks & warm fireworks.
  - **🌾 Pongal (`Jan 14–17`) / 🇮🇳 Republic & Independence Day (`Jan 26` / `Aug 15`) / 🌙 Eid / 🎂 Birthdays & Anniversaries:** Custom color palettes + confetti, tricolor ribbons, or twinkling starlight!
- **Instant Preview Anytime:** Press **`[E]`** on the wall display, tap the **Event & Festival Theme** card in the `:8765` Phone Remote (`POST /api/celebration`), or use Telegram **`/celebrate newyear`** (or the **`🎆 2027 Fireworks`** button in `/menu`)!

### Earlier Release Highlights (`v2.0` / `v1.9` / `v1.5`)
- **Compact 1-Screen Projector Cinema UI (`:8096`, [cinema/vickyhome-cinema.py](cinema/vickyhome-cinema.py)):** Defaults to a clean **Movies** tab (personal phone clips like `Oppo find x9` / `iPhone_Photos` are neatly separated into a **Personal Clips** tab so your movie wall never gets bloated or hard to scroll!), tighter 2:3 vertical poster cards, full spatial D-pad/projector remote navigation across Top Bar ↔ Tabs ↔ Poster Grid ↔ Preview Modal, and a 1-screen **Movie Info Spotlight Modal** (Poster, Cast, Resume %, Favorite, Play/Start Over, VLC/MX Player).
- **Live Phone-as-Projector Remote (`http://<server-ip>:8096/remote`):** Turn your phone into a wireless touchpad/remote for your projector — **explicit ▶ Play & ⏸ Pause**, `-30s/-15s/+15s/+1m` seek, Volume/Mute, **WebAudio Dialogue Boost (100% / 150% / 200%)** for quiet projector speakers, **Dark/Bright/Vivid Picture Presets**, **Sleep Timer (30m / 60m / 90m)**, **⭐ Favorites**, **🎲 Surprise Me** movie picker, and one-tap movie launching from your phone straight onto the projector!
- **Interactive Tap-Button Telegram Remote (`/menu`, `/dash`, `/cinema`):** Added Telegram inline button panels (`callback_query` with strict owner-only guard) + explicit **`/play`**, **`/pause`**, **`/slide play`**, **`/slide pause`** (backed by deterministic `POST /api/rotate/set` on `:8765`), plus full Telegram Projector Cinema controls (`/cinema play|pause|stop|back|fwd|boost|sleep 30|surprise|on|off`).
- **Upgraded Phone Remote (`:8765`):** Separate **▶ Play** & **⏸ Pause** buttons plus direct links to both **Projector Cinema (`:8096`)** and **Projector Phone Remote (`:8096/remote`)**.

### Earlier Release Highlights (`v1.9` / `v1.5` / `v1.2`)
- **Automatic Movie Posters & Cast (Zero API Key):** IMDb / iTunes HD movie poster & cast caching in `/var/cache/vickyhome-cinema/posters/`, RFC 7233 `206` streaming, `.srt` → WebVTT conversion, USB Drive shelf, and Cinema Mode wall-screen dimmer.
- **Fresh Non-Repeating Wall Photos & Disk Optimizer:** Multi-market Bing Daily + Picsum continuous rotation with no-repeat shuffle deck (~45 KB/photo) + safe [scripts/disk_optimize.sh](scripts/disk_optimize.sh).

### Earlier Release Highlights (`v1.5` & `v1.2`)
- **4-Tab Installable PWA Phone Remote (`:8765`):** Added `/manifest.json`, **Projector Cinema (`:8096`)** quick-launch button, constant-time token auth, **Events CRUD manager**, **Alerts & Log viewer**, and **Live Settings editor**.
- **Unified `0–100` Server Health Score & Proactive Alerts:** Live health score (`OPTIMAL` / `WARN` / `CRITICAL`) on System slide, Phone Remote, `/api/health`, and Telegram `/health`.
- **Minimal Night Clock Screen & Real-Time Wall Alerts:** Pure-black, burn-in-shifted clock + temp sleep overlay (`[D]`, Phone Remote, `/night`), plus instant wall-screen flashes on security camera or SSH/sudo alerts.
- **Two-Way Telegram Wall Control & Server Ops:** `/dash`, `/health`, `/slide`, `/theme`, `/banner`, `/brightness`, `/timer`, `/night`, `/cinema`, optional `SECURITY_SCHEDULE`, `scripts/health_watchdog.sh` + `vickyhome-watchdog.timer`, `scripts/backup_configs.sh`, and `scripts/update.sh` (with `--rollback`).

---

## Complete Server Stack & Port Map

| Service | Port / Protocol | Purpose |
| :--- | :---: | :--- |
| **VickyHome Hub (PWA)** | `:80` | All-in-one Control Center web app (Wall, 4K Cinema, Wi-Fi/BT, AdGuard, AI Guard, Maintenance) |
| **AdGuard Home** | `53/udp,tcp` & `:8081` (`:3000` setup) | Network-wide DNS ad & strict redirect/popunder blocker for every phone/TV on your Wi-Fi |
| **AI Auto-Healer** | 5-min timer | 0 MB idle RAM self-healing watchdog using Free Gemini/Groq/OpenRouter + offline SRE engine |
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
| `/menu` / `/dash` | Open interactive **tap-button remote** (Play, Pause, Slides, Cinema, Security) |
| `/play` / `/pause` | Explicitly **Play/Resume** or **Pause** wall dashboard slide rotation |
| `/health` | Unified `0–100` server health score & active warnings |
| `/slide <1-7\|name\|next\|play\|pause>` | Switch wall display slides or control auto-rotation remotely |
| `/theme <auto\|day\|evening\|night\|oled>` | Switch wall display theme remotely |
| `/celebrate <auto\|newyear\|christmas\|diwali\|pongal\|tricolor\|birthday\|off>` | Trigger/preview festival themes & **2027 Fireworks** on wall display |
| `/banner <text\|clear>` | Show a banner on the wall display (`!text` = urgent red, `?text` = amber) |
| `/brightness <20-100>` / `/timer <mins>` / `/night <on\|off>` | Adjust brightness, countdown timer, or minimal Night Clock screen |
| `/cinema [play\|pause\|stop\|back\|fwd\|boost\|sleep 30\|surprise\|on\|off]` | Interactive Projector Cinema (`:8096`) remote buttons & Cinema Mode |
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
  python3 tests/test_v30.py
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
│   └── test_v30.py                        # Automated unit, BMP, HTTP, Cinema, Celebration & Telegram E2E suite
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
