# Cinelyx Movie & Viral Clip Studio Suite 🎬⚡

A complete, self-hosted content ecosystem featuring a **Cloudflare Worker streaming engine**, **custom Blogger movie web app**, and a **FastAPI AI-powered Viral Clip Studio** with 24/7 RTMP Live Streaming (TikTok/YouTube).

---

## 📦 Architecture Overview

```
faceless/movies/
├── clipper/                     # Viral AI Clip Studio & 24/7 Live Streamer
│   ├── app.py                   # FastAPI server, Whisper auto-captions, FFmpeg 9:16 engine
│   ├── social_upload.py         # YouTube Data API v3 & TikTok Posting API v2
│   ├── static/index.html        # Interactive Web Studio UI (trimmer, preview, RTMP modal)
│   ├── start.bat                # 100% D-Drive localized launcher
│   ├── start_tunnel.bat         # Cloudflare Quick Tunnel launcher
│   ├── start_all.bat            # 1-Click launcher (Server + Public Cloudflare Tunnel)
│   ├── Dockerfile               # Containerized deployment spec
│   └── requirements.txt         # Python dependencies
│
└── Mega Movie Script/           # Streaming Site Backend & Front-End
    ├── worker.js                # Cloudflare Worker Multi-Provider Proxy (VidSrc, 2Embed, SuperEmbed, AutoEmbed)
    ├── filmyzilla movie theme.xml # Custom responsive Blogger theme with multi-audio, subtitle sync, and Monetag ads
    ├── DualEngineAPI.php        # Fallback PHP engine
    └── manifest.json            # PWA manifest
```

---

## 🚀 Viral Clip Studio (`clipper/`)

### Features
- **Fast Stream Slicing:** Extracts 60–120s highlight slices via `yt-dlp` range requests without downloading entire movies.
- **Auto 9:16 Layouts:** Intelligent center crop or 9:16 background blur with dynamic hook headers and CTA footers.
- **Whisper AI Auto-Captions:** Local speech-to-text with synchronized kinetic captions.
- **TikTok & YouTube Direct Uploads:** Direct OAuth v2 upload and draft pipelines.
- **24/7 RTMP Live Streaming:** Broadcast clips continuously in loop to TikTok Live, YouTube Live, or Facebook Live via FFmpeg.
- **Zero-Storage Impact:** Caches and temporary video processing are locked to `D:\` drive.

### Quick Start
```cmd
# 1-Click Launch (starts FastAPI server + opens public Cloudflare URL)
start_all.bat
```

Or run manually:
```powershell
cd clipper
python app.py
```

### Free Remote Hosting via Cloudflare Tunnel
To share the studio remotely or access from your phone without credit cards or port forwarding:
```powershell
.\bin\cloudflared.exe tunnel --url http://127.0.0.1:8000
```
Visit the generated `https://*.trycloudflare.com` URL.

---

## 🌐 Movie Website Engine (`Mega Movie Script/`)

- **Cloudflare Worker (`worker.js`):** Routes requests dynamically across VidSrc, VidFast, SuperEmbed, AutoEmbed, and 2Embed with multi-audio and fallback handling.
- **Blogger Theme (`filmyzilla movie theme.xml`):** Fully responsive movie platform with language selector, in-iframe full screen mode, Monetag monetization, and subtitle sync guidance.

---

## 🔒 License & Safety
All temporary video slices, downloads, and AI model caches are git-ignored to comply with repository size limits. Keep API keys and OAuth secrets in your local environment.
