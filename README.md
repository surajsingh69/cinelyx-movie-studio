# Cinelyx Movie & Autonomous Viral Clip Bot Suite 🎬⚡

> **🌐 Official Movie Hub:** Watch full movies, trailers, and daily updates at **[cinelyx.blogspot.com](https://cinelyx.blogspot.com/)**

A **100% free, zero credit card, open-source** content ecosystem featuring:
- **Autonomous Self-Learning Daily Movie Clip Bot** (GitHub Actions — runs daily with 16 GB RAM even when your PC is off)
- **Live 24/7 Bot Brain Dashboard** (GitHub Pages — tracks views, likes, winning genres/hooks/lengths, and daily AI insights)
- **FastAPI AI Viral Clip Studio** (run locally, with Cloudflare Tunnel, or on GitHub Codespaces)
- **Multi-Language Support** (14 languages: English, Hindi, Nepali, Spanish, Tamil, Telugu, Korean, Japanese, French, Portuguese, Arabic, German, Indonesian, Russian)

---

## 🤖 Autonomous Self-Learning Bot — Complete Setup Guide

Anyone can fork this repository and have their own hands-free movie clipping bot posting to **YouTube Shorts & TikTok** every day — **no server, no hosting bill, no credit card required.**

### How It Works
Every day at `14:00 UTC` (configurable), GitHub Actions runs [`clipper/auto_bot.py`](clipper/auto_bot.py):
1. **Measure** — Fetches real views, likes, comments, and shares from YouTube (and TikTok if `video.list` scope is enabled) for past posts.
2. **Learn** — Updates multi-armed bandit scores in `clipper/bot_memory.json` across **genre**, **discovery source**, **hook style**, **clip length**, **layout**, and **posting hour**, then writes a daily insight (uses Gemini if `GEMINI_API_KEY` is provided).
3. **Decide** — Uses epsilon-greedy learning (~80% exploits what's working best, ~20% explores new ideas).
4. **Discover** — Picks an unposted TMDB movie and searches YouTube for the best scene clip in your **viewer's preferred language**.
5. **Render** — Slices only the highlight window, crops to `9:16`, adds hook overlay, captions, CTA, and `-14 LUFS` audio mastering.
6. **Publish** — Uploads automatically to **YouTube Shorts** and **TikTok**, then commits `bot_memory.json` and updates the live dashboard in `docs/bot_memory.json`.

---

### Step 1: Fork This Repository
1. Click **Fork** at the top-right of [`surajsingh69/cinelyx-movie-studio`](https://github.com/surajsingh69/cinelyx-movie-studio).
2. Keep your fork **Public** to get **unlimited free GitHub Actions minutes** (private repos get 2,000 min/month free).

### Step 2: Enable GitHub Actions Write Permission
So the bot can save what it learns back to `clipper/bot_memory.json`:
1. Go to your fork → **Settings → Actions → General**.
2. Under **Workflow permissions**, select **Read and write permissions**.
3. Click **Save**.

### Step 3: Turn On the Live 24/7 Dashboard (GitHub Pages)
1. Go to **Settings → Pages**.
2. Under **Source**, choose **Deploy from a branch**.
3. Set **Branch** to `main` and folder to `/docs`, then click **Save**.
4. Your live bot brain & analytics dashboard will be at:
   `https://<YOUR-USERNAME>.github.io/cinelyx-movie-studio/`

### Step 4: Get Your Free API Credentials & Refresh Tokens

#### A. YouTube Data API v3 (Required for YouTube Shorts)
1. Open [Google Cloud Console](https://console.cloud.google.com/) and create a project.
2. Enable **YouTube Data API v3**.
3. Create **OAuth 2.0 Client ID** (type: *Web application* or *Desktop app*).
   - Save your `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.
4. Authorize your YouTube channel once (either via the local studio UI `http://127.0.0.1:8000` or Google OAuth Playground) with scopes:
   - `https://www.googleapis.com/auth/youtube.upload`
   - `https://www.googleapis.com/auth/youtube.readonly`
5. Copy the resulting **`refresh_token`** → this becomes `YOUTUBE_REFRESH_TOKEN`.

#### B. TikTok Posting API v2 (Required for TikTok)
1. Create an app at [TikTok for Developers](https://developers.tiktok.com/).
2. Add **Content Posting API** product.
   - Save your `TIKTOK_CLIENT_KEY` and `TIKTOK_CLIENT_SECRET`.
3. Authorize your TikTok account once with scopes:
   - `user.info.basic`, `video.upload` (required for draft/inbox uploads)
   - `video.publish` (optional — needed for direct public auto-posting)
   - `video.list` (optional — lets the bot pull TikTok view/like metrics for learning)
4. Copy the resulting **`refresh_token`** → this becomes `TIKTOK_REFRESH_TOKEN`.

#### C. YouTube Cookies (Strongly Recommended)
GitHub Actions runs on cloud IPs, which YouTube may rate-limit or ask to sign in.
1. Install a browser extension like *Get cookies.txt LOCALLY*.
2. Export cookies from `youtube.com` in Netscape format.
3. Paste the entire file text into the `YOUTUBE_COOKIES` secret.

#### D. Optional Free Keys
- **`TMDB_API_KEY`** — Get a free key at [themoviedb.org](https://www.themoviedb.org/settings/api) (recommended so your fork has its own quota).
- **`GEMINI_API_KEY`** — Get a free key at [aistudio.google.com](https://aistudio.google.com/apikey) for sharper AI hooks, native-language titles/hashtags, and smarter daily learning reflections.

---

### Step 5: Add Secrets & Variables on GitHub
Go to your fork → **Settings → Secrets and variables → Actions**.

#### Under **Secrets** (`New repository secret`):
| Secret Name | Required? | Description |
|---|---|---|
| `GOOGLE_CLIENT_ID` | For YouTube | Google OAuth Client ID |
| `GOOGLE_CLIENT_SECRET` | For YouTube | Google OAuth Client Secret |
| `YOUTUBE_REFRESH_TOKEN` | For YouTube | YouTube OAuth refresh token |
| `TIKTOK_CLIENT_KEY` | For TikTok | TikTok app client key |
| `TIKTOK_CLIENT_SECRET` | For TikTok | TikTok app client secret |
| `TIKTOK_REFRESH_TOKEN` | For TikTok | TikTok OAuth refresh token |
| `YOUTUBE_COOKIES` | Recommended | Netscape-format cookies from youtube.com |
| `TMDB_API_KEY` | Recommended | Your own free TMDB API key |
| `GEMINI_API_KEY` | Optional | Enables AI copywriting & daily reflections |

#### Under **Variables** (`New repository variable`):
| Variable Name | Default | Options / Examples |
|---|---|---|
| `BOT_LANGUAGE` | `en` | `en`, `hi`, `ne`, `es`, `ta`, `te`, `ko`, `ja`, `fr`, `pt`, `ar`, `de`, `id`, `ru` |
| `BOT_YT_PRIVACY` | `public` | `public`, `unlisted`, `private` |
| `BOT_TIKTOK_MODE` | `direct` | `direct` (needs `video.publish` scope) or `draft` (inbox) |
| `BOT_TIKTOK_PRIVACY` | `PUBLIC_TO_EVERYONE` | `PUBLIC_TO_EVERYONE`, `SELF_ONLY` |
| `BOT_CTA_TEXT` | `Watch full movie -> cinelyx.blogspot.com` | Any CTA text burned onto the clip |

### Step 6: Test Once & Let It Run Forever
1. Go to **Actions → Daily Self-Learning Movie Clip Bot → Run workflow**.
2. Choose your preferred `language` (optional), check **`dry_run: true`**, and click **Run workflow**.
3. Check the logs to confirm it picked a movie, found a clip, and generated copy in your language.
4. From then on, it runs **automatically every day at `14:00 UTC`**! (Edit the cron expression in [`.github/workflows/daily_bot.yml`](.github/workflows/daily_bot.yml) to change the posting time or run multiple times a day.)

---

## 💻 Running the Interactive Web Studio (Optional)

No credit card needed — pick either option:

### Option A: GitHub Codespaces (Free Cloud, 8–16 GB RAM)
1. Click **Code → Codespaces → Create codespace on main** on GitHub.
2. Wait for the devcontainer to install Python, `ffmpeg`, and `deno`.
3. Run:
   ```bash
   python clipper/app.py
   ```
4. Click the forwarded port `8000` preview URL.

### Option B: Run Locally on Your PC
```bash
cd clipper
pip install -r requirements.txt
python app.py
```
On Windows, double-click `clipper/start_all.bat` to launch the studio + a free Cloudflare Quick Tunnel public URL.

### Useful Bot API Endpoints (When Studio Is Running)
- `GET /api/bot/status` — Bot state, active language, leaderboard, recent posts & insights
- `POST /api/bot/config` — Update `preferred_language`, posting toggles, privacy, captions, SFX, CTA
- `POST /api/bot/run?dry_run=true` — Trigger a dry run or learning refresh manually

---

## 🔒 Security & License Notes
- All media downloads, rendered MP4s, OAuth token files, and cookies are git-ignored.
- Never commit `social_config.json`, `youtube_cookies.txt`, or `gemini_key.txt` to a public repo — always use GitHub Secrets.
- Use `TMDB_API_KEY` secret in your own fork for isolated API quotas.
