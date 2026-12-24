"""
Cinelyx Autonomous Self-Learning Movie Clipping Bot.

Loop executed every day (zero human intervention):
  1. Measure  -> Pull real views/likes/comments from YouTube & TikTok for past posts.
  2. Learn    -> Update multi-armed bandit scores (genre, hook style, duration, layout,
                 TMDB source bucket, posting hour) and write a daily reflection.
  3. Decide   -> Epsilon-greedy strategy (exploit winners ~80%, explore new ideas ~20%).
  4. Discover -> Pick an unposted TMDB movie matching the strategy & find its best scene.
  5. Render   -> Slice only the highlight window, apply 9:16 framing, hook, captions, audio.
  6. Publish  -> Post to YouTube Shorts and TikTok, record metadata in bot_memory.json.

Can run standalone (CLI / GitHub Actions):
    python clipper/auto_bot.py
    python clipper/auto_bot.py --dry-run
    python clipper/auto_bot.py --learn-only

Or from the FastAPI studio server via run_bot_cycle().
"""

import argparse
import datetime
import json
import math
import os
import random
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import social_upload

MEMORY_FILE = BASE_DIR / "bot_memory.json"
_BOT_LOCK = threading.Lock()

# Runtime status visible to the web UI
BOT_RUNTIME = {
    "running": False,
    "last_started": 0,
    "last_finished": 0,
    "stage": "idle",
    "last_error": "",
    "last_result": None,
}

# TMDB genre ID map
GENRE_MAP = {
    "Action": 28,
    "Thriller": 53,
    "Sci-Fi": 878,
    "Horror": 27,
    "Crime": 80,
    "Comedy": 35,
    "Drama": 18,
    "Mystery": 9648,
    "Fantasy": 14,
}

SOURCE_BUCKETS = [
    "trending_day",
    "trending_week",
    "popular",
    "top_rated",
    "now_playing",
]

HOOK_STYLES = [
    "curiosity_gap",
    "bold_claim",
    "emotional_peak",
    "question",
    "tension_countdown",
]

DURATION_BUCKETS = {
    "25-35s": (25, 35),
    "35-48s": (35, 48),
    "48-60s": (48, 60),
}

ASPECT_MODES = ["9:16_blur", "9:16_crop"]

# Supported viewer preferred languages (code -> metadata for search, TMDB, TTS & copy)
LANGUAGE_PROFILES = {
    "en": {
        "name": "English",
        "tmdb_lang": "en-US",
        "search_hint": "best scene movie clip HD",
        "dub_hint": "intense scene clip",
        "voice": "en-US-ChristopherNeural",
    },
    "hi": {
        "name": "Hindi",
        "tmdb_lang": "hi-IN",
        "search_hint": "Hindi dubbed best scene movie clip",
        "dub_hint": "Hindi movie scene",
        "voice": "hi-IN-MadhurNeural",
    },
    "ne": {
        "name": "Nepali",
        "tmdb_lang": "ne-NP",
        "search_hint": "Nepali movie best scene clip",
        "dub_hint": "Nepali dubbed scene",
        "voice": "ne-NP-SagarNeural",
    },
    "es": {
        "name": "Spanish",
        "tmdb_lang": "es-ES",
        "search_hint": "escena en español pelicula clip",
        "dub_hint": "mejor escena doblada español",
        "voice": "es-ES-AlvaroNeural",
    },
    "ta": {
        "name": "Tamil",
        "tmdb_lang": "ta-IN",
        "search_hint": "Tamil dubbed best scene movie clip",
        "dub_hint": "Tamil movie scene",
        "voice": "ta-IN-ValluvarNeural",
    },
    "te": {
        "name": "Telugu",
        "tmdb_lang": "te-IN",
        "search_hint": "Telugu dubbed best scene movie clip",
        "dub_hint": "Telugu movie scene",
        "voice": "te-IN-MohanNeural",
    },
    "ko": {
        "name": "Korean",
        "tmdb_lang": "ko-KR",
        "search_hint": "Korean movie best scene clip",
        "dub_hint": "명장면 클립",
        "voice": "ko-KR-InJoonNeural",
    },
    "ja": {
        "name": "Japanese",
        "tmdb_lang": "ja-JP",
        "search_hint": "Japanese dubbed movie best scene",
        "dub_hint": "映画 名シーン",
        "voice": "ja-JP-KeitaNeural",
    },
    "fr": {
        "name": "French",
        "tmdb_lang": "fr-FR",
        "search_hint": "meilleure scène VF film clip",
        "dub_hint": "scène film français",
        "voice": "fr-FR-HenriNeural",
    },
    "pt": {
        "name": "Portuguese",
        "tmdb_lang": "pt-BR",
        "search_hint": "melhor cena dublado filme clip",
        "dub_hint": "cena filme dublado",
        "voice": "pt-BR-AntonioNeural",
    },
    "ar": {
        "name": "Arabic",
        "tmdb_lang": "ar-SA",
        "search_hint": "Arabic dubbed movie scene clip",
        "dub_hint": "مشهد فيلم مترجم",
        "voice": "ar-SA-HamedNeural",
    },
    "de": {
        "name": "German",
        "tmdb_lang": "de-DE",
        "search_hint": "beste Szene Deutsch Film Clip",
        "dub_hint": "Film Szene Deutsch",
        "voice": "de-DE-ConradNeural",
    },
    "id": {
        "name": "Indonesian",
        "tmdb_lang": "id-ID",
        "search_hint": "adegan terbaik film clip Indonesia",
        "dub_hint": "potongan film subtitle Indonesia",
        "voice": "id-ID-ArdiNeural",
    },
    "ru": {
        "name": "Russian",
        "tmdb_lang": "ru-RU",
        "search_hint": "лучшая сцена фильм клип",
        "dub_hint": "сцена из фильма на русском",
        "voice": "ru-RU-DmitryNeural",
    },
}


def normalize_lang_code(code: str) -> str:
    c = (code or "en").strip().lower().split("-")[0]
    return c if c in LANGUAGE_PROFILES else "en"


DEFAULT_CONFIG = {
    "enabled": True,
    "preferred_language": normalize_lang_code(os.environ.get("BOT_LANGUAGE", "en")),
    "posts_per_run": 1,
    "post_to_youtube": True,
    "post_to_tiktok": True,
    "yt_privacy": os.environ.get("BOT_YT_PRIVACY", "public"),
    "tiktok_mode": os.environ.get("BOT_TIKTOK_MODE", "direct"),
    "tiktok_privacy": os.environ.get("BOT_TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE"),
    "cta_text": os.environ.get("BOT_CTA_TEXT", "Watch full movie -> cinelyx.blogspot.com"),
    "burn_captions": True,
    "enable_commentary": False,
    "add_sfx": True,
    "pro_audio_norm": True,
    "epsilon_min": 0.15,
    "epsilon_start": 0.35,
}

DIMENSIONS = {
    "genre": list(GENRE_MAP.keys()),
    "source_bucket": SOURCE_BUCKETS,
    "hook_style": HOOK_STYLES,
    "duration_bucket": list(DURATION_BUCKETS.keys()),
    "aspect_mode": ASPECT_MODES,
}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _empty_arm() -> dict:
    return {"count": 0, "total_score": 0.0, "avg_score": 0.0, "ema_score": 0.0, "best_views": 0}


def default_memory() -> dict:
    return {
        "version": 1,
        "config": dict(DEFAULT_CONFIG),
        "stats": {
            "total_runs": 0,
            "total_posts": 0,
            "total_views": 0,
            "total_likes": 0,
            "total_comments": 0,
            "last_run_at": "",
            "last_learn_at": "",
        },
        "bandits": {
            dim: {arm: _empty_arm() for arm in arms}
            for dim, arms in DIMENSIONS.items()
        },
        "hour_bandit": {},
        "posted_tmdb_ids": [],
        "posted_yt_source_ids": [],
        "posts": [],
        "insights": [],
    }


def load_memory() -> dict:
    mem = default_memory()
    if MEMORY_FILE.exists():
        try:
            saved = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                mem["config"].update(saved.get("config") or {})
                mem["stats"].update(saved.get("stats") or {})
                for dim, arms in DIMENSIONS.items():
                    saved_dim = (saved.get("bandits") or {}).get(dim) or {}
                    for arm in arms:
                        if isinstance(saved_dim.get(arm), dict):
                            mem["bandits"][dim][arm].update(saved_dim[arm])
                mem["hour_bandit"] = saved.get("hour_bandit") or {}
                mem["posted_tmdb_ids"] = list(saved.get("posted_tmdb_ids") or [])
                mem["posted_yt_source_ids"] = list(saved.get("posted_yt_source_ids") or [])
                mem["posts"] = list(saved.get("posts") or [])
                mem["insights"] = list(saved.get("insights") or [])
        except Exception:
            pass
    # Allow env vars to override publish & language settings in headless CI runs
    for env_key, cfg_key in (
        ("BOT_LANGUAGE", "preferred_language"),
        ("BOT_YT_PRIVACY", "yt_privacy"),
        ("BOT_TIKTOK_MODE", "tiktok_mode"),
        ("BOT_TIKTOK_PRIVACY", "tiktok_privacy"),
        ("BOT_CTA_TEXT", "cta_text"),
    ):
        if os.environ.get(env_key):
            mem["config"][cfg_key] = os.environ[env_key].strip()
    mem["config"]["preferred_language"] = normalize_lang_code(mem["config"].get("preferred_language", "en"))
    return mem


def save_memory(mem: dict):
    MEMORY_FILE.write_text(json.dumps(mem, indent=2, ensure_ascii=False), encoding="utf-8")


# =================== STEP 1: MEASURE & LEARN ===================

def _compute_post_score(post: dict) -> float:
    """Weighted engagement score favoring real views, likes, comments & shares."""
    yt = post.get("yt_metrics") or {}
    tt = post.get("tt_metrics") or {}
    views = int(yt.get("views", 0)) + int(tt.get("views", 0))
    likes = int(yt.get("likes", 0)) + int(tt.get("likes", 0))
    comments = int(yt.get("comments", 0)) + int(tt.get("comments", 0))
    shares = int(tt.get("shares", 0))
    if views == 0 and likes == 0 and comments == 0:
        return 0.0
    # Log-dampened view score + engagement bonus so learning stays stable
    raw = views * 1.0 + likes * 8.0 + comments * 15.0 + shares * 20.0
    return round(math.log1p(raw) * 10.0, 2)


def _rebuild_bandits(mem: dict):
    """Recompute all bandit arm statistics cleanly from post history."""
    bandits = {dim: {arm: _empty_arm() for arm in arms} for dim, arms in DIMENSIONS.items()}
    hour_bandit: Dict[str, dict] = {}

    for post in mem.get("posts", []):
        if not post.get("has_metrics"):
            continue
        score = float(post.get("score", 0.0))
        views = int((post.get("yt_metrics") or {}).get("views", 0)) + int((post.get("tt_metrics") or {}).get("views", 0))
        strat = post.get("strategy") or {}

        for dim in DIMENSIONS:
            arm = strat.get(dim)
            if arm and arm in bandits[dim]:
                a = bandits[dim][arm]
                a["count"] += 1
                a["total_score"] = round(a["total_score"] + score, 2)
                a["avg_score"] = round(a["total_score"] / a["count"], 2)
                a["ema_score"] = round(score if a["count"] == 1 else (0.65 * score + 0.35 * a["ema_score"]), 2)
                a["best_views"] = max(a["best_views"], views)

        hr = str(strat.get("post_hour_utc", ""))
        if hr.isdigit():
            h = hour_bandit.setdefault(hr, _empty_arm())
            h["count"] += 1
            h["total_score"] = round(h["total_score"] + score, 2)
            h["avg_score"] = round(h["total_score"] / h["count"], 2)
            h["ema_score"] = round(score if h["count"] == 1 else (0.65 * score + 0.35 * h["ema_score"]), 2)
            h["best_views"] = max(h["best_views"], views)

    mem["bandits"] = bandits
    mem["hour_bandit"] = hour_bandit


def _best_arm_summary(arms: dict) -> Tuple[Optional[str], float]:
    best_name, best_score = None, -1.0
    for name, st in arms.items():
        if st.get("count", 0) > 0 and st.get("ema_score", 0.0) > best_score:
            best_name = name
            best_score = st["ema_score"]
    return best_name, max(best_score, 0.0)


def generate_daily_insight(mem: dict, measured_count: int) -> str:
    """Create a human-readable learning insight (uses Gemini if available)."""
    top_genre, g_sc = _best_arm_summary(mem["bandits"].get("genre", {}))
    top_hook, h_sc = _best_arm_summary(mem["bandits"].get("hook_style", {}))
    top_dur, d_sc = _best_arm_summary(mem["bandits"].get("duration_bucket", {}))
    top_src, s_sc = _best_arm_summary(mem["bandits"].get("source_bucket", {}))
    top_hr, hr_sc = _best_arm_summary(mem.get("hour_bandit", {}))

    if measured_count == 0:
        return (
            "Warm-up phase: no measured YouTube/TikTok stats yet. "
            "Exploring diverse genres, hooks, and durations to build a baseline."
        )

    parts = [f"Measured {measured_count} past post(s)."]
    if top_genre:
        parts.append(f"Best genre: {top_genre} (score {g_sc}).")
    if top_hook:
        parts.append(f"Best hook: {top_hook} (score {h_sc}).")
    if top_dur:
        parts.append(f"Best length: {top_dur} (score {d_sc}).")
    if top_src:
        parts.append(f"Best discovery source: {top_src} (score {s_sc}).")
    if top_hr:
        parts.append(f"Best UTC hour: {top_hr}:00 (score {hr_sc}).")
    baseline = " ".join(parts)

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        return baseline

    try:
        recent = mem.get("posts", [])[-10:]
        compact = [
            {
                "movie": p.get("movie_title"),
                "strategy": p.get("strategy"),
                "views": (p.get("yt_metrics") or {}).get("views", 0) + (p.get("tt_metrics") or {}).get("views", 0),
                "likes": (p.get("yt_metrics") or {}).get("likes", 0) + (p.get("tt_metrics") or {}).get("likes", 0),
                "score": p.get("score", 0),
            }
            for p in recent
        ]
        prompt = (
            "You are a viral short-form video strategist reviewing a movie clipping bot's results. "
            "Write 2 concise sentences explaining what worked best and one concrete adjustment for today.\n"
            f"Summary: {baseline}\nRecent posts: {json.dumps(compact)}"
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text:
            return text
    except Exception:
        pass
    return baseline


def refresh_metrics_and_learn(mem: dict) -> dict:
    """Fetch latest YouTube/TikTok analytics, recompute bandit scores, save insight."""
    posts = mem.get("posts", [])
    yt_ids = [p["yt_video_id"] for p in posts if p.get("yt_video_id")]
    tt_ids = [p["tt_video_id"] for p in posts if p.get("tt_video_id")]

    yt_stats = social_upload.fetch_youtube_video_stats(yt_ids) if yt_ids else {}
    tt_stats = social_upload.fetch_tiktok_video_stats(tt_ids) if tt_ids else {}

    measured_count = 0
    total_views = 0
    total_likes = 0
    total_comments = 0

    for p in posts:
        vid = p.get("yt_video_id")
        if vid and vid in yt_stats:
            p["yt_metrics"] = yt_stats[vid]
            p["has_metrics"] = True
        tid = p.get("tt_video_id")
        if tid and tid in tt_stats:
            p["tt_metrics"] = tt_stats[tid]
            p["has_metrics"] = True

        if p.get("has_metrics"):
            measured_count += 1
            p["score"] = _compute_post_score(p)
            total_views += int((p.get("yt_metrics") or {}).get("views", 0)) + int((p.get("tt_metrics") or {}).get("views", 0))
            total_likes += int((p.get("yt_metrics") or {}).get("likes", 0)) + int((p.get("tt_metrics") or {}).get("likes", 0))
            total_comments += int((p.get("yt_metrics") or {}).get("comments", 0)) + int((p.get("tt_metrics") or {}).get("comments", 0))

    _rebuild_bandits(mem)
    mem["stats"]["total_views"] = total_views
    mem["stats"]["total_likes"] = total_likes
    mem["stats"]["total_comments"] = total_comments
    mem["stats"]["last_learn_at"] = _now_iso()

    insight_text = generate_daily_insight(mem, measured_count)
    mem["insights"].append({
        "at": _now_iso(),
        "measured_posts": measured_count,
        "text": insight_text,
    })
    mem["insights"] = mem["insights"][-30:]
    save_memory(mem)

    return {
        "measured_posts": measured_count,
        "yt_fetched": len(yt_stats),
        "tt_fetched": len(tt_stats),
        "insight": insight_text,
    }


# =================== STEP 2: DECIDE STRATEGY ===================

def _pick_bandit_arm(arms_stats: dict, candidates: List[str], epsilon: float) -> Tuple[str, str]:
    """Epsilon-greedy selection with UCB-style preference for untried arms."""
    untried = [c for c in candidates if arms_stats.get(c, {}).get("count", 0) == 0]
    if random.random() < epsilon:
        return (random.choice(untried) if untried else random.choice(candidates)), "explore"

    # Exploit: pick highest EMA score (if none have data yet, pick random)
    scored = [(c, arms_stats.get(c, {}).get("ema_score", 0.0)) for c in candidates if arms_stats.get(c, {}).get("count", 0) > 0]
    if not scored:
        return random.choice(candidates), "explore"
    scored.sort(key=lambda x: x[1], reverse=True)
    # Soft preference among top 2 so it stays lively and human-like
    top = scored[:2]
    if len(top) == 2 and abs(top[0][1] - top[1][1]) < 3.0:
        return random.choice([top[0][0], top[1][0]]), "exploit"
    return top[0][0], "exploit"


def choose_strategy(mem: dict) -> dict:
    cfg = mem["config"]
    measured = sum(1 for p in mem.get("posts", []) if p.get("has_metrics"))
    # Decay exploration gradually as the bot accumulates real audience feedback
    eps_start = float(cfg.get("epsilon_start", 0.35))
    eps_min = float(cfg.get("epsilon_min", 0.15))
    epsilon = max(eps_min, eps_start - measured * 0.01)

    lang_code = normalize_lang_code(mem["config"].get("preferred_language", "en"))
    strategy: dict = {
        "post_hour_utc": datetime.datetime.now(datetime.timezone.utc).hour,
        "epsilon": round(epsilon, 3),
        "language": lang_code,
        "language_name": LANGUAGE_PROFILES[lang_code]["name"],
    }
    modes = {}
    for dim, candidates in DIMENSIONS.items():
        choice, mode = _pick_bandit_arm(mem["bandits"].get(dim, {}), candidates, epsilon)
        strategy[dim] = choice
        modes[dim] = mode

    strategy["decision_mode"] = "exploit" if list(modes.values()).count("exploit") >= 3 else "explore"
    strategy["arm_modes"] = modes
    return strategy


# =================== STEP 3: DISCOVER MOVIE & CLIP ===================

def _tmdb_get(path: str, params: Optional[dict] = None) -> dict:
    api_key = os.environ.get("TMDB_API_KEY", "").strip() or "b0ec6ac35b46511436878a68e2ac206c"
    q = {"api_key": api_key, "language": "en-US"}
    if params:
        q.update(params)
    url = f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"User-Agent": "CinelyxAutoBot/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pick_movie(strategy: dict, posted_tmdb_ids: List[int]) -> Optional[dict]:
    """Pick an unposted movie from TMDB matching the learned strategy."""
    genre_name = strategy.get("genre", "Action")
    genre_id = GENRE_MAP.get(genre_name, 28)
    bucket = strategy.get("source_bucket", "trending_day")
    posted_set = set(str(x) for x in posted_tmdb_ids)

    endpoints = []
    if bucket == "trending_day":
        endpoints.append(("/trending/movie/day", {}))
    elif bucket == "trending_week":
        endpoints.append(("/trending/movie/week", {}))
    elif bucket == "popular":
        endpoints.append(("/movie/popular", {"page": random.randint(1, 3)}))
    elif bucket == "top_rated":
        endpoints.append(("/movie/top_rated", {"page": random.randint(1, 4)}))
    elif bucket == "now_playing":
        endpoints.append(("/movie/now_playing", {"page": random.randint(1, 2)}))

    # Genre-specific discovery + broad fallbacks
    endpoints.append(("/discover/movie", {"with_genres": genre_id, "sort_by": "popularity.desc", "page": random.randint(1, 3)}))
    endpoints.append(("/trending/movie/week", {}))
    endpoints.append(("/movie/popular", {"page": random.randint(1, 5)}))

    for path, params in endpoints:
        try:
            data = _tmdb_get(path, params)
            items = data.get("results") or []
            # Prefer matching genre first, then any unposted movie
            genre_matches = [
                m for m in items
                if str(m.get("id")) not in posted_set
                and genre_id in (m.get("genre_ids") or [])
                and m.get("title")
            ]
            pool = genre_matches or [m for m in items if str(m.get("id")) not in posted_set and m.get("title")]
            if pool:
                random.shuffle(pool)
                chosen = pool[0]
                return {
                    "id": int(chosen["id"]),
                    "title": chosen["title"],
                    "year": (chosen.get("release_date") or "")[:4],
                    "overview": (chosen.get("overview") or "")[:300],
                    "vote_average": chosen.get("vote_average", 0),
                    "genre_ids": chosen.get("genre_ids") or [],
                }
        except Exception:
            continue
    return None


def find_best_youtube_clip(movie: dict, posted_yt_ids: List[str], get_ydl_opts_fn, lang_code: str = "en") -> Optional[dict]:
    """Find a high-view movie scene clip on YouTube matching the viewer's preferred language."""
    import yt_dlp

    title = movie["title"]
    year = movie.get("year", "")
    posted_set = set(posted_yt_ids)
    profile = LANGUAGE_PROFILES.get(normalize_lang_code(lang_code), LANGUAGE_PROFILES["en"])

    queries = [
        f"{title} {year} {profile['search_hint']}".strip(),
        f"{title} {profile['dub_hint']}".strip(),
        f"{title} {year} best scene movie clip HD".strip(),
        f"{title} official trailer",
    ]
    opts = get_ydl_opts_fn({"extract_flat": True, "skip_download": True})

    candidates = []
    for q in queries:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch8:{q}", download=False)
                for entry in (info or {}).get("entries") or []:
                    vid = entry.get("id", "")
                    dur = entry.get("duration") or 0
                    if not vid or vid in posted_set:
                        continue
                    if dur < 35 or dur > 480:
                        continue
                    candidates.append({
                        "id": vid,
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "title": entry.get("title", title),
                        "duration": dur,
                        "view_count": entry.get("view_count") or 0,
                    })
            if candidates:
                break
        except Exception:
            continue

    if not candidates:
        return None
    candidates.sort(key=lambda c: c.get("view_count", 0), reverse=True)
    # Pick randomly among top 3 so we get variety while staying high quality
    return random.choice(candidates[:3])


# =================== STEP 4: COPYWRITING (HOOK / TITLE / TAGS) ===================

def build_viral_copy(movie: dict, strategy: dict) -> dict:
    """Generate hook text, Short title, description, and hashtags in the viewer's preferred language."""
    title = movie["title"]
    year = movie.get("year", "")
    genre = strategy.get("genre", "Movie")
    hook_style = strategy.get("hook_style", "curiosity_gap")
    lang_code = normalize_lang_code(strategy.get("language", "en"))
    lang_name = LANGUAGE_PROFILES[lang_code]["name"]

    native_templates = {
        "en": {
            "curiosity_gap": f"Nobody noticed this moment in {title}...",
            "bold_claim": f"The greatest {genre.lower()} scene in {title} 🔥",
            "emotional_peak": f"This {title} scene hits different 🎬",
            "question": f"Would you survive this scene in {title}?",
            "tension_countdown": f"WAIT FOR THE END — {title} 😱",
        },
        "hi": {
            "curiosity_gap": f"{title} का यह सीन किसी ने नहीं देखा...",
            "bold_claim": f"{title} का सबसे धमाकेदार {genre} सीन 🔥",
            "emotional_peak": f"{title} का यह सीन दिल छू लेगा 🎬",
            "question": f"क्या आप {title} के इस सीन में बच पाते?",
            "tension_countdown": f"अंत तक जरूर देखो — {title} 😱",
        },
        "ne": {
            "curiosity_gap": f"{title} को यो दृश्य कसैले याद गरेनन्...",
            "bold_claim": f"{title} को सबैभन्दा दमदार सीन 🔥",
            "emotional_peak": f"{title} को यो दृश्यले मन छुन्छ 🎬",
            "question": f"के तपाईं {title} को यो दृश्यमा बच्नुहुन्थ्यो?",
            "tension_countdown": f"अन्तिमसम्म हेर्नुहोस् — {title} 😱",
        },
        "es": {
            "curiosity_gap": f"Nadie notó este momento en {title}...",
            "bold_claim": f"La mejor escena de {title} 🔥",
            "emotional_peak": f"Esta escena de {title} te pondrá la piel de gallina 🎬",
            "question": f"¿Sobrevivirías a esta escena en {title}?",
            "tension_countdown": f"ESPERA HASTA EL FINAL — {title} 😱",
        },
    }
    templates = native_templates.get(lang_code, native_templates["en"])
    hook = templates.get(hook_style, templates["curiosity_gap"])
    yt_title = f"{hook} #shorts #movies"[:98]
    tags = f"{title}, {lang_name} movie clip, best scene, {genre.lower()}, film, cinema, shorts, viral, movie edit"
    description = (
        f"{hook}\n\n"
        f"Movie: {title}{f' ({year})' if year else ''}\n"
        f"Language: {lang_name} | Genre: {genre}\n"
        f"Watch more -> https://cinelyx.blogspot.com\n\n"
        f"#shorts #movies #{genre.lower().replace('-', '')} #{lang_name.lower()} #cinema"
    )

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        try:
            prompt = (
                f"Write viral YouTube Shorts & TikTok metadata for a movie scene clip strictly in {lang_name}. "
                "Return ONLY valid JSON with keys: hook (max 7 words, punchy), "
                "title (max 80 chars, include #shorts), description (2 short lines + 5 hashtags), "
                "tags (comma-separated keywords).\n"
                f"Language: {lang_name} | Movie: {title} ({year}) | Genre: {genre} | Hook style: {hook_style} | Plot: {movie.get('overview', '')}"
            )
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}"
            req = urllib.request.Request(
                url,
                data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            txt = raw["candidates"][0]["content"]["parts"][0]["text"].strip()
            txt = txt.replace("```json", "").replace("```", "").strip()
            parsed = json.loads(txt)
            if parsed.get("hook") and parsed.get("title"):
                return {
                    "hook": str(parsed["hook"])[:60],
                    "title": str(parsed["title"])[:98],
                    "description": str(parsed.get("description") or description),
                    "tags": str(parsed.get("tags") or tags),
                }
        except Exception:
            pass

    return {"hook": hook[:60], "title": yt_title, "description": description, "tags": tags}


# =================== STEP 5: FULL AUTONOMOUS CYCLE ===================

def run_bot_cycle(dry_run: bool = False, learn_only: bool = False) -> dict:
    """Execute one full measure -> learn -> decide -> clip -> publish cycle."""
    if not _BOT_LOCK.acquire(blocking=False):
        return {"status": "busy", "message": "Bot is already running."}

    BOT_RUNTIME.update({
        "running": True,
        "last_started": time.time(),
        "stage": "measuring",
        "last_error": "",
    })

    try:
        mem = load_memory()
        cfg = mem["config"]

        # 1. Measure & Learn from past posts
        learn_report = refresh_metrics_and_learn(mem)
        if learn_only:
            result = {"status": "learned", "learn": learn_report}
            BOT_RUNTIME.update({"running": False, "last_finished": time.time(), "stage": "idle", "last_result": result})
            return result

        # 2. Decide today's strategy
        BOT_RUNTIME["stage"] = "deciding"
        strategy = choose_strategy(mem)

        # Lazy import app so CLI runs never fight FastAPI startup when only learning
        import app as clipper_app

        # 3. Discover movie & best clip
        BOT_RUNTIME["stage"] = "discovering"
        movie = pick_movie(strategy, mem["posted_tmdb_ids"])
        if not movie:
            raise RuntimeError("Could not find an unposted movie on TMDB.")

        lang_code = strategy.get("language", "en")
        clip_meta = find_best_youtube_clip(movie, mem["posted_yt_source_ids"], clipper_app.get_ydl_base_opts, lang_code=lang_code)
        if not clip_meta:
            raise RuntimeError(f"Could not find a suitable YouTube clip for '{movie['title']}'.")

        dur_min, dur_max = DURATION_BUCKETS.get(strategy["duration_bucket"], (35, 48))
        target_dur = random.randint(dur_min, dur_max)
        copy = build_viral_copy(movie, strategy)

        if dry_run:
            result = {
                "status": "dry_run",
                "learn": learn_report,
                "strategy": strategy,
                "movie": movie,
                "source_clip": clip_meta,
                "copy": copy,
                "target_duration": target_dur,
            }
            BOT_RUNTIME.update({"running": False, "last_finished": time.time(), "stage": "idle", "last_result": result})
            return result

        # 4. Create remote job & detect best highlight window
        BOT_RUNTIME["stage"] = "analyzing"
        job_id = str(uuid.uuid4())[:8]
        clipper_app.JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "progress": 5,
            "message": f"[AutoBot] Analyzing {movie['title']}...",
            "source_mode": "remote",
            "source_url": clip_meta["url"],
            "title": clip_meta["title"],
            "duration": float(clip_meta["duration"]),
            "has_direct_preview": False,
            "highlights": [],
            "target_duration": target_dur,
            "created_at": time.time(),
        }
        clipper_app.inspect_url_sync(job_id, clip_meta["url"], target_dur)
        job = clipper_app.JOBS.get(job_id) or {}
        if job.get("status") == "error":
            raise RuntimeError(job.get("error") or "Failed to analyze source video.")

        highlights = job.get("highlights") or []
        if highlights:
            best_hl = highlights[0]
            start_t = float(best_hl.get("start", 0.0))
            end_t = float(best_hl.get("end", start_t + target_dur))
        else:
            total_d = float(job.get("duration") or clip_meta["duration"])
            start_t = max(0.0, total_d * 0.25)
            end_t = min(total_d, start_t + target_dur)

        # Ensure clip fits Shorts/TikTok length (15s - 59s)
        if end_t - start_t > 59:
            end_t = start_t + 58
        if end_t - start_t < 15:
            end_t = min(float(job.get("duration") or clip_meta["duration"]), start_t + 30)

        # 5. Render 9:16 vertical clip
        BOT_RUNTIME["stage"] = "rendering"
        clip_id = f"bot_{job_id}_{int(time.time()) % 10000}"
        export_req = clipper_app.ExportRequest(
            start=start_t,
            end=end_t,
            aspect_mode=strategy["aspect_mode"],
            hook_text=copy["hook"],
            cta_text=cfg.get("cta_text", "Watch full movie -> cinelyx.blogspot.com"),
            burn_captions=bool(cfg.get("burn_captions", True)),
            enable_commentary=bool(cfg.get("enable_commentary", False)),
            commentary_voice=LANGUAGE_PROFILES.get(lang_code, LANGUAGE_PROFILES["en"])["voice"],
            add_sfx=bool(cfg.get("add_sfx", True)),
            pro_audio_norm=bool(cfg.get("pro_audio_norm", True)),
            auto_upload_youtube=False,
            auto_upload_tiktok=False,
        )
        clipper_app.render_clip_sync(clip_id, job_id, export_req)
        clip_rec = clipper_app.CLIPS.get(clip_id) or {}
        if clip_rec.get("status") != "done" or not clip_rec.get("file_path"):
            raise RuntimeError(clip_rec.get("error") or "Clip render failed.")
        clip_path = Path(clip_rec["file_path"])

        # 6. Publish to YouTube Shorts & TikTok
        BOT_RUNTIME["stage"] = "publishing"
        yt_video_id = ""
        yt_url = ""
        yt_error = ""
        tt_publish_id = ""
        tt_status = ""
        tt_error = ""

        social_status = social_upload.get_public_status()
        if cfg.get("post_to_youtube", True) and (social_status["youtube"]["connected"] or os.environ.get("YOUTUBE_REFRESH_TOKEN")):
            try:
                tag_list = [t.strip() for t in copy["tags"].split(",") if t.strip()][:12]
                yt_res = social_upload.upload_to_youtube(
                    clip_path,
                    title=copy["title"],
                    description=copy["description"],
                    tags=tag_list,
                    privacy_status=cfg.get("yt_privacy", "public"),
                )
                yt_video_id = yt_res.get("video_id", "")
                yt_url = yt_res.get("url", "")
            except Exception as exc:
                yt_error = str(exc)

        if cfg.get("post_to_tiktok", True) and (social_status["tiktok"]["connected"] or os.environ.get("TIKTOK_REFRESH_TOKEN")):
            try:
                tt_res = social_upload.upload_to_tiktok(
                    clip_path,
                    title=f"{copy['hook']} #movies #cinema #film",
                    mode=cfg.get("tiktok_mode", "direct"),
                    privacy_level=cfg.get("tiktok_privacy", "PUBLIC_TO_EVERYONE"),
                )
                tt_publish_id = tt_res.get("publish_id", "")
                tt_status = tt_res.get("status", "")
            except Exception as exc:
                tt_error = str(exc)

        # 7. Record episode in persistent memory so tomorrow's run learns from it
        post_entry = {
            "id": clip_id,
            "posted_at": _now_iso(),
            "movie_id": movie["id"],
            "movie_title": movie["title"],
            "movie_year": movie.get("year", ""),
            "source_yt_id": clip_meta["id"],
            "source_yt_title": clip_meta["title"],
            "start": round(start_t, 2),
            "end": round(end_t, 2),
            "duration": round(end_t - start_t, 2),
            "strategy": strategy,
            "hook": copy["hook"],
            "title": copy["title"],
            "yt_video_id": yt_video_id,
            "yt_url": yt_url,
            "yt_error": yt_error,
            "tt_publish_id": tt_publish_id,
            "tt_video_id": "",
            "tt_status": tt_status,
            "tt_error": tt_error,
            "has_metrics": False,
            "score": 0.0,
            "yt_metrics": {},
            "tt_metrics": {},
        }
        mem["posts"].append(post_entry)
        mem["posts"] = mem["posts"][-200:]
        if movie["id"] not in mem["posted_tmdb_ids"]:
            mem["posted_tmdb_ids"].append(movie["id"])
        if clip_meta["id"] not in mem["posted_yt_source_ids"]:
            mem["posted_yt_source_ids"].append(clip_meta["id"])
        mem["stats"]["total_runs"] = int(mem["stats"].get("total_runs", 0)) + 1
        mem["stats"]["total_posts"] = int(mem["stats"].get("total_posts", 0)) + 1
        mem["stats"]["last_run_at"] = _now_iso()
        save_memory(mem)

        result = {
            "status": "ok",
            "learn": learn_report,
            "post": post_entry,
        }
        BOT_RUNTIME.update({
            "running": False,
            "last_finished": time.time(),
            "stage": "idle",
            "last_result": result,
        })
        return result

    except Exception as exc:
        BOT_RUNTIME.update({
            "running": False,
            "last_finished": time.time(),
            "stage": "error",
            "last_error": str(exc),
        })
        return {"status": "error", "error": str(exc)}
    finally:
        _BOT_LOCK.release()


def get_bot_dashboard() -> dict:
    mem = load_memory()
    # Summarize top winners per dimension for UI display
    leaderboard = {}
    for dim, arms in mem.get("bandits", {}).items():
        ranked = sorted(
            [{"name": k, **v} for k, v in arms.items() if v.get("count", 0) > 0],
            key=lambda x: x["ema_score"],
            reverse=True,
        )
        leaderboard[dim] = ranked[:5]
    return {
        "runtime": dict(BOT_RUNTIME),
        "config": mem["config"],
        "languages": [
            {"code": code, "name": prof["name"], "voice": prof["voice"]}
            for code, prof in LANGUAGE_PROFILES.items()
        ],
        "stats": mem["stats"],
        "leaderboard": leaderboard,
        "recent_posts": list(reversed(mem.get("posts", [])[-15:])),
        "recent_insights": list(reversed(mem.get("insights", [])[-10:])),
    }


def main():
    parser = argparse.ArgumentParser(description="Cinelyx Self-Learning Daily Movie Clipping Bot")
    parser.add_argument("--dry-run", action="store_true", help="Learn + pick movie/clip without rendering or posting")
    parser.add_argument("--learn-only", action="store_true", help="Only pull analytics and update bot memory")
    args = parser.parse_args()

    res = run_bot_cycle(dry_run=args.dry_run, learn_only=args.learn_only)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if res.get("status") == "error":
        sys.exit(1)


if __name__ == "__main__":
    main()
