import array
import asyncio
import atexit
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import audio_studio
import auto_bot
import social_upload

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
CLIPS_DIR = BASE_DIR / "clips"
STATIC_DIR = BASE_DIR / "static"
CACHE_DIR = BASE_DIR / "cache"
TEMP_DIR = BASE_DIR / "temp"
JOBS_FILE = BASE_DIR / "jobs_state.json"
COOKIES_FILE = BASE_DIR / "youtube_cookies.txt"

for d in (DOWNLOADS_DIR, CLIPS_DIR, STATIC_DIR, CACHE_DIR, TEMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

if os.environ.get("YOUTUBE_COOKIES") and not COOKIES_FILE.exists():
    try:
        COOKIES_FILE.write_text(os.environ["YOUTUBE_COOKIES"], encoding="utf-8")
    except Exception:
        pass


def get_ydl_base_opts(extra: Optional[dict] = None) -> dict:
    """Shared yt-dlp options with D:-drive cache and optional YouTube cookies for cloud IPs."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
        "cachedir": str(CACHE_DIR / "yt-dlp"),
    }
    if COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 20:
        opts["cookiefile"] = str(COOKIES_FILE)
    if extra:
        opts.update(extra)
    return opts

# Force all caches and temp storage to stay strictly on D: drive
os.environ["TEMP"] = str(TEMP_DIR)
os.environ["TMP"] = str(TEMP_DIR)
os.environ["TMPDIR"] = str(TEMP_DIR)
os.environ["HF_HOME"] = str(CACHE_DIR / "huggingface")
os.environ["HUGGINGFACE_HUB_CACHE"] = str(CACHE_DIR / "huggingface")
os.environ["TORCH_HOME"] = str(CACHE_DIR / "torch")

# Ensure Deno (required by yt-dlp for YouTube JS extraction) is on PATH
_deno_bin = Path.home() / ".deno" / "bin"
if _deno_bin.exists() and str(_deno_bin) not in os.environ.get("PATH", ""):
    os.environ["PATH"] = f"{_deno_bin}{os.pathsep}{os.environ.get('PATH', '')}"

TMDB_API_KEY = "b0ec6ac35b46511436878a68e2ac206c"

app = FastAPI(title="Cinelyx Local Viral Clipper")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

JOBS: Dict[str, dict] = {}
CLIPS: Dict[str, dict] = {}
_WHISPER_MODEL = None


def save_state():
    try:
        payload = {"jobs": JOBS, "clips": CLIPS}
        JOBS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_state():
    if not JOBS_FILE.exists():
        return
    try:
        data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
        for k, v in data.get("jobs", {}).items():
            if v.get("source_mode") == "remote" and v.get("source_url"):
                JOBS[k] = v
            elif v.get("file_path") and Path(v["file_path"]).exists():
                v.setdefault("source_mode", "local")
                v.setdefault("has_direct_preview", True)
                JOBS[k] = v
        for k, v in data.get("clips", {}).items():
            if v.get("file_path") and Path(v["file_path"]).exists():
                CLIPS[k] = v
    except Exception:
        pass


load_state()


class IngestUrlRequest(BaseModel):
    url: str
    target_duration: int = 75
    full_download: bool = False


class IngestLocalRequest(BaseModel):
    file_path: str
    target_duration: int = 75


class IngestWebsiteMovieRequest(BaseModel):
    tmdb_id: str
    media_type: str = "movie"
    title: str = "Movie"
    year: str = ""
    season: int = 1
    episode: int = 1
    lang: str = ""
    target_duration: int = 75


class ExportRequest(BaseModel):
    start: float
    end: float
    aspect_mode: str = "9:16_blur"  # 9:16_blur | 9:16_crop | 16:9
    hook_text: str = ""
    cta_text: str = ""
    burn_captions: bool = False
    auto_upload_youtube: bool = False
    auto_upload_tiktok: bool = False
    upload_title: str = ""
    upload_description: str = ""
    upload_tags: str = ""
    yt_privacy: str = "private"
    tiktok_mode: str = "draft"  # draft | direct
    tiktok_privacy: str = "SELF_ONLY"
    enable_commentary: bool = False
    commentary_text: str = ""
    commentary_voice: str = "en-US-ChristopherNeural"
    add_sfx: bool = True
    pro_audio_norm: bool = True


class AutoClipRequest(BaseModel):
    count: int = 3
    aspect_mode: str = "9:16_blur"
    cta_text: str = "Watch full movie -> cinelyx.blogspot.com"
    burn_captions: bool = False
    enable_commentary: bool = False
    commentary_voice: str = "en-US-ChristopherNeural"
    add_sfx: bool = True
    pro_audio_norm: bool = True


class SocialConfigRequest(BaseModel):
    google_client_id: str = ""
    google_client_secret: str = ""
    tiktok_client_key: str = ""
    tiktok_client_secret: str = ""


class UploadClipRequest(BaseModel):
    platforms: List[str]
    title: str = ""
    description: str = ""
    tags: str = ""
    yt_privacy: str = "private"
    tiktok_mode: str = "draft"
    tiktok_privacy: str = "SELF_ONLY"


def get_whisper_model():
    global _WHISPER_MODEL
    if _WHISPER_MODEL is None:
        from faster_whisper import WhisperModel
        whisper_dir = CACHE_DIR / "whisper"
        whisper_dir.mkdir(parents=True, exist_ok=True)
        _WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8", download_root=str(whisper_dir))
    return _WHISPER_MODEL


def probe_video(file_path: Path) -> dict:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_format",
        "-show_streams",
        "-of", "json",
        str(file_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    info = json.loads(res.stdout)
    duration = float(info.get("format", {}).get("duration", 0) or 0)
    width, height, has_audio = 1920, 1080, False
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and s.get("width"):
            width = int(s["width"])
            height = int(s["height"])
        if s.get("codec_type") == "audio":
            has_audio = True
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "has_audio": has_audio,
    }


def compute_audio_energy_per_sec(file_path: Path, total_duration: float) -> List[float]:
    sample_rate = 4000
    cmd = [
        "ffmpeg",
        "-v", "error",
        "-i", str(file_path),
        "-vn",
        "-ac", "1",
        "-ar", str(sample_rate),
        "-f", "s16le",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    bytes_per_sec = sample_rate * 2  # 16-bit mono
    energies: List[float] = []

    try:
        while True:
            chunk = proc.stdout.read(bytes_per_sec)
            if not chunk:
                break
            even_len = len(chunk) - (len(chunk) % 2)
            if even_len <= 0:
                continue
            samples = array.array("h")
            samples.frombytes(chunk[:even_len])
            if not samples:
                energies.append(0.0)
                continue
            sq_sum = sum(s * s for s in samples)
            rms = math.sqrt(sq_sum / len(samples)) / 32768.0
            energies.append(rms)
    finally:
        if proc.stdout:
            proc.stdout.close()
        proc.wait()

    if not energies and total_duration > 0:
        energies = [0.1] * max(1, int(total_duration))
    return energies


VIRAL_HOOK_WORDS = {
    "wait", "what", "why", "who", "how", "stop", "listen", "look", "watch",
    "secret", "truth", "lie", "lying", "never", "always", "impossible", "trust",
    "kill", "die", "dead", "blood", "run", "hide", "escape", "trap", "betray",
    "love", "hate", "sorry", "promise", "remember", "forget", "finally", "now",
    "please", "help", "careful", "believe", "mistake", "wrong", "real", "fake",
    "money", "power", "king", "boss", "police", "prison", "gun", "shoot",
}


def build_suggested_hook(title: str = "", snippet: str = "", viral_tag: str = "") -> str:
    """Create a punchy 4-8 word TikTok/Shorts hook overlay."""
    if snippet:
        clean = re.sub(r"\s+", " ", snippet).strip().strip('"').strip("'")
        words = clean.split()
        if 3 <= len(words) <= 9:
            return f'"{clean.upper()}"'
        if len(words) > 9:
            return f'"{" ".join(words[:8]).upper()}..."'
    base = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", title or "").split("|")[0].split("-")[0].strip()
    if "Climax" in viral_tag or "Surge" in viral_tag:
        return f"WAIT FOR THIS SCENE ({base[:24].upper()})" if base else "WAIT FOR THE CLIMAX"
    if "Twist" in viral_tag or "Dialogue" in viral_tag:
        return f"THIS MOMENT CHANGED EVERYTHING"
    return f"INSANE SCENE: {base[:26].upper()}" if base else "WATCH TILL THE END"


def detect_viral_highlights(
    file_path: Path,
    meta: dict,
    target_duration: int = 75,
    heatmap: Optional[List[dict]] = None,
    title: str = "",
) -> List[dict]:
    duration = meta["duration"]
    if duration <= 5:
        return [
            {
                "id": 1,
                "start": 0.0,
                "end": round(duration, 2),
                "duration": round(duration, 2),
                "score": 90,
                "viral_tag": "Short Clip",
                "reason": "Full short clip",
                "suggested_hook": build_suggested_hook(title),
            }
        ]

    # Clamp window to 60-120s when video is long enough, otherwise fit video
    if duration <= 120:
        win = max(15, int(duration))
    else:
        win = max(60, min(120, int(target_duration)))

    energies = compute_audio_energy_per_sec(file_path, duration) if meta["has_audio"] else []
    n_secs = max(len(energies), int(duration))
    if len(energies) < n_secs:
        energies.extend([0.05] * (n_secs - len(energies)))

    max_e = max(energies) or 1.0
    norm_e = [e / max_e for e in energies]

    # Dynamic contrast + tension-to-climax drop (quiet buildup followed by sudden spike)
    contrast = []
    drop_scores = []
    for i in range(n_secs):
        lo = max(0, i - 10)
        hi = min(n_secs, i + 10)
        local_avg = sum(norm_e[lo:hi]) / max(1, hi - lo)
        pre_lo = max(0, i - 8)
        pre_avg = sum(norm_e[pre_lo:i]) / max(1, i - pre_lo) if i > pre_lo else local_avg
        spike = max(0.0, norm_e[i] - local_avg * 0.7)
        drop = max(0.0, norm_e[i] - pre_avg * 1.35)
        contrast.append(0.50 * norm_e[i] + 0.30 * min(1.0, spike * 2.0) + 0.20 * min(1.0, drop * 2.5))
        drop_scores.append(drop)

    # Map YouTube Most-Replayed heatmap if available
    heat_sec = [0.0] * n_secs
    has_heatmap = bool(heatmap)
    if heatmap:
        for pt in heatmap:
            s_idx = max(0, min(n_secs - 1, int(pt.get("start_time", 0))))
            e_idx = max(s_idx + 1, min(n_secs, int(pt.get("end_time", s_idx + 1))))
            val = float(pt.get("value", 0) or 0)
            for idx in range(s_idx, e_idx):
                heat_sec[idx] = max(heat_sec[idx], val)

    # Combine per-second viral score
    combined = []
    for i in range(n_secs):
        if has_heatmap:
            combined.append(0.55 * heat_sec[i] + 0.45 * contrast[i])
        else:
            combined.append(contrast[i])

    # Score candidate windows (stride 5s)
    step = 5 if n_secs > win + 20 else 2
    candidates = []
    max_start = max(0, n_secs - win)
    for start in range(0, max_start + 1, step):
        end = min(n_secs, start + win)
        seg = combined[start:end]
        if not seg:
            continue
        avg_score = sum(seg) / len(seg)
        peak_score = max(seg)
        hook_score = sum(seg[: min(10, len(seg))]) / min(10, len(seg))
        payoff_score = max(seg[-min(15, len(seg)):])
        max_drop = max(drop_scores[start:end]) if drop_scores[start:end] else 0.0
        total_raw = 0.38 * avg_score + 0.28 * peak_score + 0.20 * hook_score + 0.14 * payoff_score
        candidates.append((total_raw, start, end, peak_score, hook_score, max_drop, has_heatmap and max(heat_sec[start:end]) > 0.5))

    if not candidates:
        candidates.append((0.8, 0, min(n_secs, win), 0.8, 0.8, 0.0, False))

    candidates.sort(key=lambda x: x[0], reverse=True)
    top_raw = candidates[0][0] or 1.0

    selected = []
    for raw, start, end, peak, hook, max_drop, is_hot in candidates:
        overlap = False
        for s in selected:
            ov = min(end, s["end"]) - max(start, s["start"])
            if ov > win * 0.25:
                overlap = True
                break
        if overlap:
            continue

        rel = int(round(74 + 25 * (raw / top_raw)))
        score = max(72, min(99, rel))
        if is_hot:
            viral_tag = "Most Replayed + Surge"
            reason = "High viewer replay spike + strong audio climax"
        elif max_drop > 0.25:
            viral_tag = "Climax Drop"
            reason = "Quiet tension buildup into sudden climax surge"
        elif hook > 0.55:
            viral_tag = "Strong Hook"
            reason = "High-energy opening hook + sustained pacing"
        else:
            viral_tag = "Pacing Peak"
            reason = "Dynamic audio intensity & retention peak"

        selected.append(
            {
                "id": len(selected) + 1,
                "start": float(start),
                "end": float(min(round(duration, 2), end)),
                "duration": round(min(duration, end) - start, 2),
                "score": score,
                "viral_tag": viral_tag,
                "reason": reason,
                "suggested_hook": build_suggested_hook(title, "", viral_tag),
            }
        )
        if len(selected) >= 5:
            break

    return selected


def format_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        cs = 99
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def build_ass_overlay(
    ass_path: Path,
    duration: float,
    width: int,
    height: int,
    hook_text: str,
    cta_text: str,
    caption_events: List[dict],
):
    font_name = "Arial" if os.name == "nt" else "Liberation Sans"
    hook_size = max(36, int(width * 0.052))
    cta_size = max(28, int(width * 0.036))
    cap_size = max(36, int(width * 0.048))
    top_margin = int(height * 0.09)
    cta_margin = int(height * 0.06)
    cap_margin = int(height * 0.17)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hook,{font_name},{hook_size},&H00A3FF00,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,4,2,8,60,60,{top_margin},1
Style: CTA,{font_name},{cta_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,1,2,60,60,{cta_margin},1
Style: Caption,{font_name},{cap_size},&H0000FFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,70,70,{cap_margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    end_ts = format_ass_time(duration)

    if hook_text.strip():
        lines.append(f"Dialogue: 1,0:00:00.00,{end_ts},Hook,,0,0,0,,{escape_ass_text(hook_text.strip())}\n")

    if cta_text.strip():
        lines.append(f"Dialogue: 1,0:00:00.00,{end_ts},CTA,,0,0,0,,{escape_ass_text(cta_text.strip())}\n")

    for ev in caption_events:
        st = format_ass_time(ev["start"])
        en = format_ass_time(ev["end"])
        txt = escape_ass_text(ev["text"].strip().upper())
        if txt:
            lines.append(f"Dialogue: 2,{st},{en},Caption,,0,0,0,,{txt}\n")

    ass_path.write_text("".join(lines), encoding="utf-8")


def transcribe_segment_chunks(wav_path: Path) -> List[dict]:
    model = get_whisper_model()
    segments, _ = model.transcribe(str(wav_path), vad_filter=True)
    events = []
    for seg in segments:
        words = seg.text.strip().split()
        if not words:
            continue
        # Split long lines into punchy 4-word chunks
        chunk_size = 4
        n_chunks = math.ceil(len(words) / chunk_size)
        seg_dur = max(0.2, seg.end - seg.start)
        per_chunk = seg_dur / n_chunks
        for i in range(n_chunks):
            chunk_words = words[i * chunk_size : (i + 1) * chunk_size]
            st = seg.start + i * per_chunk
            en = min(seg.end, st + per_chunk)
            events.append({"start": st, "end": en, "text": " ".join(chunk_words)})
    return events


def fetch_transcript_from_info(info: dict) -> List[dict]:
    """Fetch and parse JSON3/VTT subtitles from yt-dlp info dict without downloading video."""
    sub_sources = []
    for key in ("subtitles", "automatic_captions"):
        subs = info.get(key) or {}
        for lang in ("en", "en-US", "en-GB", "hi"):
            if lang in subs and subs[lang]:
                sub_sources.append(subs[lang])
        if not sub_sources and subs:
            first_lang = next(iter(subs.values()), [])
            if first_lang:
                sub_sources.append(first_lang)

    for entries in sub_sources:
        # Prefer json3 for exact word/segment timing
        chosen = next((e for e in entries if e.get("ext") == "json3" and e.get("url")), None)
        if not chosen:
            chosen = next((e for e in entries if e.get("ext") == "vtt" and e.get("url")), None)
        if not chosen:
            continue
        try:
            req = urllib.request.Request(
                chosen["url"],
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
            if chosen.get("ext") == "json3":
                data = json.loads(raw)
                lines = []
                for ev in data.get("events", []):
                    t_ms = ev.get("tStartMs")
                    d_ms = ev.get("dDurationMs", 2500)
                    segs = ev.get("segs") or []
                    txt = "".join(s.get("utf8", "") for s in segs).replace("\n", " ").strip()
                    if t_ms is not None and txt and not txt.startswith("["):
                        lines.append({
                            "start": t_ms / 1000.0,
                            "end": (t_ms + d_ms) / 1000.0,
                            "text": txt,
                        })
                if lines:
                    return lines
            else:
                # Basic VTT parser
                lines = []
                blocks = re.split(r"\r?\n\r?\n", raw)
                for blk in blocks:
                    m = re.search(r"(\d+:)?(\d{2}):(\d{2}\.\d{3})\s*-->\s*(\d+:)?(\d{2}):(\d{2}\.\d{3})", blk)
                    if not m:
                        continue
                    sh = int((m.group(1) or "0:").rstrip(":"))
                    sm, ss = int(m.group(2)), float(m.group(3))
                    eh = int((m.group(4) or "0:").rstrip(":"))
                    em, es = int(m.group(5)), float(m.group(6))
                    text_part = re.sub(r"<[^>]+>", "", " ".join(blk.splitlines()[1:])).strip()
                    if text_part and not text_part.startswith("["):
                        lines.append({
                            "start": sh * 3600 + sm * 60 + ss,
                            "end": eh * 3600 + em * 60 + es,
                            "text": text_part,
                        })
                if lines:
                    return lines
        except Exception:
            continue
    return []


def score_transcript_viral_windows(transcript: List[dict], duration: float, win: int) -> List[dict]:
    """Score sliding windows across a transcript for hook strength, dialogue intensity, and payoff."""
    if not transcript or duration <= 10:
        return []

    n_secs = max(1, int(duration))
    step = 5 if n_secs > win + 20 else 2
    max_start = max(0, n_secs - win)
    scored = []

    for start in range(0, max_start + 1, step):
        end = min(duration, start + win)
        win_lines = [ln for ln in transcript if ln["end"] >= start and ln["start"] <= end]
        if not win_lines:
            continue

        hook_lines = [ln for ln in win_lines if ln["start"] <= start + 12.0]
        payoff_lines = [ln for ln in win_lines if ln["end"] >= end - 12.0]

        def _text_score(lines_sub: List[dict]) -> Tuple[float, str]:
            sc = 0.0
            best_line = ""
            best_line_sc = -1.0
            for ln in lines_sub:
                t = ln["text"]
                low = t.lower()
                words = re.findall(r"[a-z']+", low)
                hits = sum(1 for w in words if w in VIRAL_HOOK_WORDS)
                q_bonus = 1.5 * t.count("?") + 1.2 * t.count("!")
                line_sc = hits * 1.6 + q_bonus + min(1.0, len(words) / 10.0) * 0.4
                sc += line_sc
                if line_sc > best_line_sc and len(words) >= 3:
                    best_line_sc = line_sc
                    best_line = t
            return sc, best_line

        hook_sc, hook_snippet = _text_score(hook_lines)
        payoff_sc, _ = _text_score(payoff_lines)
        body_sc, top_snippet = _text_score(win_lines)

        # Rapid dialogue pacing (lines per 10 seconds)
        density = len(win_lines) / max(1.0, (end - start) / 10.0)
        raw = 0.40 * min(12.0, hook_sc) + 0.30 * min(20.0, body_sc) + 0.15 * min(10.0, payoff_sc) + 0.15 * min(6.0, density)

        # Snap start cleanly to the opening sentence if close
        snapped_start = float(start)
        if hook_lines:
            first_st = hook_lines[0]["start"]
            if abs(first_st - start) <= 4.0:
                snapped_start = max(0.0, round(first_st - 0.5, 1))
        snapped_end = min(round(duration, 2), round(snapped_start + win, 1))

        if hook_sc >= 3.0 and density >= 2.2:
            tag = "Viral Hook + Dialogue"
        elif hook_sc >= 2.5:
            tag = "Curiosity / Shock Hook"
        elif density >= 2.5:
            tag = "Intense Rapid Dialogue"
        else:
            tag = "Story Twist Moment"

        scored.append({
            "raw": raw,
            "start": snapped_start,
            "end": snapped_end,
            "viral_tag": tag,
            "snippet": hook_snippet or top_snippet,
        })

    return scored


def probe_sparse_audio_energy(audio_url: str, headers: dict, duration: float, num_probes: int = 16) -> Dict[int, float]:
    """Sample tiny 2-second audio slices across a remote stream without downloading the movie."""
    if not audio_url or duration <= 20:
        return {}

    header_args = []
    if headers:
        ua = headers.get("User-Agent")
        if ua:
            header_args.extend(["-user_agent", ua])
        extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "user-agent")
        if extra:
            header_args.extend(["-headers", extra])

    step = max(8.0, (duration - 5.0) / num_probes)
    scores: Dict[int, float] = {}
    started_at = time.time()

    for idx in range(num_probes):
        if time.time() - started_at > 12.0:
            break
        ts = int(min(max(0, duration - 4), idx * step))
        cmd = [
            "ffmpeg", "-v", "error",
            *header_args,
            "-ss", str(ts),
            "-t", "2.5",
            "-i", audio_url,
            "-vn", "-ac", "1", "-ar", "4000", "-f", "s16le",
            "pipe:1",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=4)
            raw = res.stdout
            even_len = len(raw) - (len(raw) % 2)
            if even_len > 0:
                samples = array.array("h")
                samples.frombytes(raw[:even_len])
                if samples:
                    rms = math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0
                    scores[ts] = rms
        except Exception:
            continue
    return scores


def detect_remote_highlights(
    duration: float,
    target_duration: int = 75,
    heatmap: Optional[List[dict]] = None,
    chapters: Optional[List[dict]] = None,
    sparse_scores: Optional[Dict[int, float]] = None,
    transcript: Optional[List[dict]] = None,
    title: str = "",
) -> List[dict]:
    if duration <= 5:
        return [{
            "id": 1,
            "start": 0.0,
            "end": round(duration, 2),
            "duration": round(duration, 2),
            "score": 90,
            "viral_tag": "Short Clip",
            "reason": "Full short clip",
            "suggested_hook": build_suggested_hook(title),
        }]

    win = max(15, int(duration)) if duration <= 120 else max(60, min(120, int(target_duration)))
    n_secs = max(1, int(duration))

    # Build normalized per-second signals
    heat_sec = [0.0] * n_secs
    if heatmap:
        for pt in heatmap:
            s_idx = max(0, min(n_secs - 1, int(pt.get("start_time", 0))))
            e_idx = max(s_idx + 1, min(n_secs, int(pt.get("end_time", s_idx + 1))))
            val = float(pt.get("value", 0) or 0)
            for idx in range(s_idx, e_idx):
                heat_sec[idx] = max(heat_sec[idx], val)

    # Audio climax contrast from sparse probes
    audio_candidates = []
    if sparse_scores:
        ordered = sorted(sparse_scores.items(), key=lambda x: x[0])
        vals = [v for _, v in ordered]
        max_rms = max(vals) or 1.0
        for i, (ts, rms) in enumerate(ordered):
            prev_rms = ordered[i - 1][1] if i > 0 else rms
            contrast_boost = max(0.0, (rms - prev_rms * 0.85) / max_rms)
            combined_audio = 0.65 * (rms / max_rms) + 0.35 * contrast_boost
            audio_candidates.append((combined_audio, ts, contrast_boost > 0.2))

    # Transcript viral windows
    tx_windows = score_transcript_viral_windows(transcript or [], duration, win)

    # Unified candidate pool: fuse heatmap + transcript + audio contrast
    fused = []
    if tx_windows:
        top_tx = max(w["raw"] for w in tx_windows) or 1.0
        for w in tx_windows:
            st_i = max(0, min(n_secs - 1, int(w["start"])))
            en_i = max(st_i + 1, min(n_secs, int(w["end"])))
            h_seg = heat_sec[st_i:en_i]
            h_val = (0.55 * (sum(h_seg) / len(h_seg)) + 0.45 * max(h_seg)) if (heatmap and h_seg) else 0.0
            a_val = 0.0
            if audio_candidates:
                near = [sc for sc, ts, _ in audio_candidates if w["start"] - 10 <= ts <= w["end"] + 10]
                if near:
                    a_val = max(near)
            tx_norm = w["raw"] / top_tx
            if heatmap:
                total = 0.45 * h_val + 0.40 * tx_norm + 0.15 * a_val
            else:
                total = 0.68 * tx_norm + 0.32 * a_val
            tag = "Most Replayed + Hook" if (heatmap and h_val > 0.55) else w["viral_tag"]
            reason = f"{tag}" + (f' — "{w["snippet"][:55]}"' if w.get("snippet") else "")
            fused.append((total, w["start"], w["end"], tag, reason, w.get("snippet", "")))

    # Add pure heatmap peaks if no transcript or to complement
    if heatmap and not tx_windows:
        step = 5 if n_secs > win + 20 else 2
        for start in range(0, max(0, n_secs - win) + 1, step):
            end = min(n_secs, start + win)
            seg = heat_sec[start:end]
            if seg:
                h_val = 0.55 * (sum(seg) / len(seg)) + 0.45 * max(seg)
                a_val = 0.0
                if audio_candidates:
                    near = [sc for sc, ts, _ in audio_candidates if start - 10 <= ts <= end + 10]
                    if near:
                        a_val = max(near)
                total = 0.75 * h_val + 0.25 * a_val
                fused.append((total, float(start), float(min(round(duration, 2), end)), "Most Replayed Peak", "High YouTube viewer replay retention peak", ""))

    # Add audio climax peaks
    if not tx_windows and not heatmap and audio_candidates:
        for sc, ts, is_surge in sorted(audio_candidates, key=lambda x: x[0], reverse=True):
            start = max(0.0, min(max(0.0, duration - win), float(ts) - win * 0.35))
            end = min(duration, start + win)
            tag = "Climax Audio Surge" if is_surge else "High Intensity Peak"
            reason = "Quiet buildup into sudden action/climax surge" if is_surge else "High audio energy peak (sampled without full download)"
            fused.append((sc, round(start, 1), round(end, 2), tag, reason, ""))

    if fused:
        fused.sort(key=lambda x: x[0], reverse=True)
        top_raw = fused[0][0] or 1.0
        selected = []
        for raw, start, end, tag, reason, snippet in fused:
            if any(min(end, s["end"]) - max(start, s["start"]) > win * 0.25 for s in selected):
                continue
            selected.append({
                "id": len(selected) + 1,
                "start": float(start),
                "end": float(min(round(duration, 2), end)),
                "duration": round(min(duration, end) - start, 2),
                "score": max(75, min(99, int(round(75 + 24 * (raw / top_raw))))),
                "viral_tag": tag,
                "reason": reason,
                "suggested_hook": build_suggested_hook(title, snippet, tag),
            })
            if len(selected) >= 5:
                break
        if selected:
            return selected

    # Fallback: chapters or balanced pacing segments across the video
    anchors = []
    if chapters:
        for ch in chapters[:6]:
            st = float(ch.get("start_time", 0) or 0)
            ch_title = ch.get("title") or "Chapter highlight"
            anchors.append((st, "Chapter Highlight", f"Chapter: {ch_title[:40]}", 86))
    else:
        max_st = max(0.0, duration - win)
        fractions = [
            (0.0, "Opening Hook", "Opening hook scene", 88),
            (0.25, "Early Buildup", "Early story buildup", 85),
            (0.55, "Midpoint Climax", "Midpoint climax confrontation", 91),
            (0.78, "Finale Peak", "Late finale peak", 89),
        ]
        for frac, tag, label, sc in fractions:
            st = round(min(max_st, max_st * frac), 1)
            anchors.append((st, tag, label, sc))

    selected = []
    for st, tag, reason, sc in anchors:
        end = min(duration, st + win)
        if any(min(end, s["end"]) - max(st, s["start"]) > win * 0.25 for s in selected):
            continue
        selected.append({
            "id": len(selected) + 1,
            "start": float(st),
            "end": float(round(end, 2)),
            "duration": round(end - st, 2),
            "score": sc,
            "viral_tag": tag,
            "reason": reason,
            "suggested_hook": build_suggested_hook(title, "", tag),
        })
        if len(selected) >= 4:
            break
    return selected


def inspect_url_sync(job_id: str, url: str, target_duration: int):
    """Fetch metadata + stream URLs instantly WITHOUT downloading the whole movie."""
    job = JOBS[job_id]
    try:
        import yt_dlp

        job["status"] = "analyzing"
        job["progress"] = 25
        job["message"] = "Reading video metadata (no full download)..."

        ydl_opts = get_ydl_base_opts()
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

        title = info.get("title") or "Remote Video"
        duration = float(info.get("duration") or 0)
        width = int(info.get("width") or 1920)
        height = int(info.get("height") or 1080)
        heatmap = info.get("heatmap")
        chapters = info.get("chapters")
        extractor = (info.get("extractor_key") or "").lower()
        youtube_id = info.get("id") if "youtube" in extractor and info.get("id") else ""

        formats = info.get("formats") or []
        prog_fmts = [
            f for f in formats
            if f.get("vcodec") != "none" and f.get("acodec") != "none"
            and f.get("url") and str(f.get("protocol", "")).startswith("http")
            and f.get("ext") in ("mp4", "webm", "mov", "m4v")
        ]
        preview_url = ""
        preview_headers = {}
        if prog_fmts:
            best_prog = prog_fmts[-1]
            preview_url = best_prog["url"]
            preview_headers = best_prog.get("http_headers") or info.get("http_headers") or {}
        elif info.get("url") and str(info.get("protocol", "")).startswith("http") and info.get("ext") in ("mp4", "webm", "mov"):
            preview_url = info["url"]
            preview_headers = info.get("http_headers") or {}

        audio_fmts = [
            f for f in formats
            if f.get("acodec") != "none" and f.get("vcodec") == "none"
            and f.get("url") and f.get("protocol") in ("http", "https")
        ]
        audio_url = audio_fmts[-1]["url"] if audio_fmts else preview_url
        audio_headers = (audio_fmts[-1].get("http_headers") if audio_fmts else preview_headers) or {}

        sparse_scores = {}
        if not heatmap and audio_url and duration > 25:
            job["progress"] = 55
            job["message"] = "Sampling audio peaks for climax detection..."
            sparse_scores = probe_sparse_audio_energy(audio_url, audio_headers, duration)

        job["progress"] = 75
        job["message"] = "Analyzing transcript hooks & viral moments..."
        transcript = fetch_transcript_from_info(info)

        highlights = detect_remote_highlights(
            duration=duration,
            target_duration=target_duration,
            heatmap=heatmap,
            chapters=chapters,
            sparse_scores=sparse_scores,
            transcript=transcript,
            title=title,
        )

        job["source_mode"] = "remote"
        job["title"] = title
        job["duration"] = duration
        job["width"] = width
        job["height"] = height
        job["has_audio"] = True
        job["youtube_id"] = youtube_id
        job["preview_url"] = preview_url
        job["preview_headers"] = preview_headers
        job["has_direct_preview"] = bool(preview_url)
        job["highlights"] = highlights
        job["status"] = "ready"
        job["progress"] = 100
        job["message"] = f"Viral AI ready! Found {len(highlights)} high-potential clip(s)."
        save_state()
    except Exception as exc:
        job["status"] = "error"
        job["message"] = f"Failed to fetch link: {exc}"
        save_state()


def _ffmpeg_header_args(headers: Optional[dict]) -> List[str]:
    args: List[str] = []
    if not headers:
        return args
    ua = headers.get("User-Agent")
    if ua:
        args.extend(["-user_agent", ua])
    extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "user-agent")
    if extra:
        args.extend(["-headers", extra])
    return args


def resolve_website_movie_stream_sync(
    tmdb_id: str,
    media_type: str = "movie",
    season: int = 1,
    episode: int = 1,
    lang: str = "",
) -> Tuple[str, dict]:
    """Fetch embed servers from cinelyx-api worker + multi-lang players and capture real .m3u8/.mp4 stream."""
    import base64
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("Website stream extractor requires Playwright.")

    qs = urllib.parse.urlencode({
        "action": "stream_sources",
        "id": tmdb_id,
        "type": media_type,
        "s": season,
        "e": episode,
        "lang": lang,
    })
    api_url = f"https://cinelyx-api.surajjsingh0111.workers.dev/?{qs}"
    servers = []
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        servers = payload.get("servers") or []
    except Exception:
        servers = []

    decoded_urls: List[Tuple[str, str]] = []
    for srv in servers:
        raw_data = srv.get("data") or ""
        if not raw_data:
            continue
        try:
            u = base64.b64decode(raw_data).decode("utf-8", "ignore")
            if u.startswith("http"):
                decoded_urls.append(((srv.get("label") or "").lower(), u))
        except Exception:
            continue

    is_tv = media_type.lower() == "tv"
    nxsha_url = (
        f"https://nxsha.space/embed/tv/{tmdb_id}/{season}/{episode}?autoplay=true"
        if is_tv
        else f"https://nxsha.space/embed/movie/{tmdb_id}?autoplay=true"
    )
    if lang:
        nxsha_url += f"&lang={urllib.parse.quote(lang)}"
    autoembed_player_url = (
        f"https://player.autoembed.me/embed/tv/{tmdb_id}/{season}/{episode}"
        if is_tv
        else f"https://player.autoembed.me/embed/movie/{tmdb_id}"
    )

    vidfast_urls = [u for lbl, u in decoded_urls if "vidfast" in lbl]
    other_urls = [
        u for lbl, u in decoded_urls
        if "vidfast" not in lbl and "2embed" not in lbl and "vidsrc.wtf" not in lbl
    ]

    candidate_embeds: List[Tuple[str, str]] = []  # (mode, url)
    if lang:
        candidate_embeds.append(("nxsha", nxsha_url))
        candidate_embeds.append(("autoembed_lang", autoembed_player_url))
        for u in vidfast_urls:
            candidate_embeds.append(("generic", u))
        for u in other_urls:
            candidate_embeds.append(("generic", u))
    else:
        for u in vidfast_urls:
            candidate_embeds.append(("generic", u))
        candidate_embeds.append(("nxsha", nxsha_url))
        candidate_embeds.append(("autoembed_lang", autoembed_player_url))
        for u in other_urls:
            candidate_embeds.append(("generic", u))

    lang_btn_map = {
        "hi": "Hindi",
        "ta": "Tamil",
        "te": "Telugu",
        "es": "Spanish",
        "fr": "French",
        "ar": "Arab",
    }
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    with sync_playwright() as p:
        browser = None
        if os.name == "nt":
            for ch in ("msedge", "chrome", None):
                try:
                    browser = (
                        p.chromium.launch(headless=True, channel=ch, args=["--disable-blink-features=AutomationControlled"])
                        if ch
                        else p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
                    )
                    break
                except Exception:
                    continue
        else:
            launch_args = [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-extensions",
                "--mute-audio",
                "--renderer-process-limit=1",
                "--disable-blink-features=AutomationControlled",
            ]
            for exe in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
                if Path(exe).exists():
                    try:
                        browser = p.chromium.launch(headless=True, executable_path=exe, args=launch_args)
                        break
                    except Exception:
                        continue
            if not browser:
                try:
                    browser = p.chromium.launch(headless=True, args=launch_args)
                except Exception:
                    browser = None

        if not browser:
            raise RuntimeError("No headless browser available for website stream extraction.")

        attempts: List[str] = []
        try:
            for mode, embed_url in candidate_embeds:
                found: List[Tuple[str, dict]] = []
                ctx = browser.new_context(user_agent=ua)
                ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

                def _route_filter(route):
                    req_obj = route.request
                    rtype = req_obj.resource_type
                    rurl = req_obj.url.lower()
                    if rtype in ("image", "stylesheet", "font"):
                        return route.abort()
                    if any(b in rurl for b in ("doubleclick", "googlesyndication", "monetag", "luugy", "unfortunatelyejectinflected", "whos.amung.us")):
                        return route.abort()
                    return route.continue_()

                ctx.route("**/*", _route_filter)
                page = ctx.new_page()

                parsed_emb = urllib.parse.urlparse(embed_url)
                emb_origin = f"{parsed_emb.scheme}://{parsed_emb.netloc}"

                def _record(u: str, req_headers: dict):
                    low = u.lower()
                    if any(bad in low for bad in ("google", "analytics", "doubleclick", "monetag", "opensubtitles", "luugy", ".vtt", ".srt")):
                        return
                    ref = req_headers.get("referer") or f"{emb_origin}/"
                    orig = req_headers.get("origin") or emb_origin
                    found.append((u, {"User-Agent": ua, "Referer": ref, "Origin": orig}))

                def _on_req(r):
                    low = r.url.lower()
                    if any(ext in low for ext in (".m3u8", ".mp4", "master.txt")):
                        _record(r.url, r.headers)

                def _on_resp(r):
                    ct = (r.headers.get("content-type") or "").lower()
                    if "mpegurl" in ct or "video/" in ct or "application/vnd.apple" in ct:
                        _record(r.url, r.request.headers)

                page.on("request", _on_req)
                page.on("response", _on_resp)
                err_msg = ""
                ptitle = ""
                try:
                    ref_hdr = "https://player.autoembed.me/" if mode == "nxsha" else "https://cinelyx.blogspot.com/"
                    page.goto(embed_url, referer=ref_hdr, wait_until="domcontentloaded", timeout=18000)

                    if mode == "autoembed_lang" and lang in lang_btn_map:
                        btn_name = lang_btn_map[lang]
                        page.wait_for_timeout(2000)
                        try:
                            loc = page.locator(f"button.sp-srv:has-text('{btn_name}')").first
                            if loc.count() > 0:
                                loc.evaluate("el => el.click()")
                                page.wait_for_timeout(1500)
                                frame_src = page.eval_on_selector("#sp-frame", "el => el.src")
                                if frame_src and frame_src.startswith("http"):
                                    parsed_emb = urllib.parse.urlparse(frame_src)
                                    emb_origin = f"{parsed_emb.scheme}://{parsed_emb.netloc}"
                                    page.goto(frame_src, referer="https://player.autoembed.me/", wait_until="domcontentloaded", timeout=18000)
                        except Exception:
                            pass

                    for _ in range(20):
                        if found:
                            break
                        page.wait_for_timeout(500)
                    if not found:
                        try:
                            page.mouse.click(640, 360)
                            for _ in range(8):
                                if found:
                                    break
                                page.wait_for_timeout(500)
                        except Exception:
                            pass
                    if not found:
                        try:
                            ptitle = (page.title() or "")[:40]
                        except Exception:
                            pass
                except Exception as ex:
                    err_msg = str(ex).splitlines()[0][:60]
                finally:
                    try:
                        ctx.close()
                    except Exception:
                        pass

                if found:
                    # Prefer direct .mp4 or master.m3u8 over ad snippets
                    m3u8 = next((item for item in found if ".m3u8" in item[0].lower()), None)
                    mp4 = next((item for item in found if ".mp4" in item[0].lower() or "hakunaymatata" in item[0].lower()), None)
                    return m3u8 or mp4 or found[0]
                attempts.append(f"{parsed_emb.netloc}({ptitle or err_msg or 'no-stream'})")
        finally:
            try:
                browser.close()
            except Exception:
                pass

    diag = "; ".join(attempts[:4])
    raise RuntimeError(f"Website servers did not expose a playable stream [{diag}]. Run locally (start_all.bat) or try YouTube scene.")


def probe_remote_stream(stream_url: str, headers: Optional[dict] = None) -> dict:
    # Fast-path: parse HLS .m3u8 directly in Python (~1s) to avoid ffprobe hanging on multi-variant playlists
    audio_tracks: List[dict] = []
    if ".m3u8" in stream_url.lower():
        try:
            req = urllib.request.Request(stream_url, headers=headers or {"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                txt = resp.read().decode("utf-8", errors="ignore")
            for ln in txt.splitlines():
                if ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln:
                    m_lang = re.search(r'LANGUAGE="([^"]*)"', ln)
                    m_name = re.search(r'NAME="([^"]*)"', ln)
                    audio_tracks.append({
                        "index": len(audio_tracks),
                        "lang": (m_lang.group(1) if m_lang else "").lower(),
                        "name": (m_name.group(1) if m_name else f"Track {len(audio_tracks) + 1}").lower(),
                    })
            if "#EXT-X-STREAM-INF" in txt:
                # Pick highest-bandwidth/1080p variant playlist to measure duration
                best_w, best_h, best_url = 1920, 1080, ""
                lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
                for i, ln in enumerate(lines):
                    if ln.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                        m_res = re.search(r"RESOLUTION=(\d+)x(\d+)", ln)
                        w, h = (int(m_res.group(1)), int(m_res.group(2))) if m_res else (1920, 1080)
                        cand = urllib.parse.urljoin(stream_url, lines[i + 1])
                        if h >= best_h or not best_url:
                            best_w, best_h, best_url = w, h, cand
                if best_url:
                    req2 = urllib.request.Request(best_url, headers=headers or {"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req2, timeout=8) as r2:
                        vtxt = r2.read().decode("utf-8", errors="ignore")
                    durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", vtxt)]
                    if durs:
                        return {"duration": round(sum(durs), 2), "width": best_w, "height": best_h, "has_audio": True, "audio_tracks": audio_tracks}
            else:
                durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", txt)]
                if durs:
                    return {"duration": round(sum(durs), 2), "width": 1920, "height": 1080, "has_audio": True, "audio_tracks": audio_tracks}
        except Exception:
            pass

    cmd = [
        "ffprobe",
        "-v", "error",
        *_ffmpeg_header_args(headers),
        "-show_entries", "format=duration:stream=codec_type,width,height",
        "-of", "json",
        stream_url,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        if res.returncode != 0:
            return {"duration": 5400.0, "width": 1920, "height": 1080, "has_audio": True}
        data = json.loads(res.stdout or "{}")
        duration = float(data.get("format", {}).get("duration") or 5400.0)
        width, height, has_audio = 1920, 1080, False
        for s in data.get("streams", []):
            if s.get("codec_type") == "video":
                width = int(s.get("width") or 1920)
                height = int(s.get("height") or 1080)
            elif s.get("codec_type") == "audio":
                has_audio = True
        return {"duration": duration, "width": width, "height": height, "has_audio": has_audio or True}
    except Exception:
        return {"duration": 5400.0, "width": 1920, "height": 1080, "has_audio": True}


def download_m3u8_slice_sync(stream_url: str, headers: dict, start: float, duration: float, out_path: Path, audio_index: int = 0) -> Path:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        *_ffmpeg_header_args(headers),
        "-ss", f"{max(0.0, start):.3f}",
        "-t", f"{max(1.0, duration):.3f}",
        "-i", stream_url,
        "-map", "0:v:0",
        "-map", f"0:a:{max(0, audio_index)}?",
        "-c", "copy",
    ]
    if ".m3u8" in stream_url.lower():
        cmd.extend(["-bsf:a", "aac_adtstoasc"])
    cmd.append(str(out_path))
    subprocess.run(cmd, check=True, timeout=180)
    if not out_path.exists() or out_path.stat().st_size < 10000:
        raise RuntimeError("Website stream slice download returned empty file.")
    return out_path


def _match_hls_audio_index(audio_tracks: List[dict], lang: str) -> int:
    if not audio_tracks or not lang:
        return 0
    low = lang.lower().strip()
    aliases = {
        "hi": ("hi", "hin", "hindi"),
        "en": ("en", "eng", "english"),
        "ta": ("ta", "tam", "tamil"),
        "te": ("te", "tel", "telugu"),
        "es": ("es", "spa", "spanish"),
        "fr": ("fr", "fre", "fra", "french"),
        "ja": ("ja", "jpn", "japanese"),
        "ko": ("ko", "kor", "korean"),
        "ar": ("ar", "ara", "arabic"),
    }
    keys = aliases.get(low, (low,))
    for tr in audio_tracks:
        if any(k in tr.get("lang", "") or k in tr.get("name", "") for k in keys):
            return int(tr.get("index", 0))
    return 0


def inspect_website_movie_sync(job_id: str, req: IngestWebsiteMovieRequest):
    job = JOBS[job_id]
    try:
        job["status"] = "analyzing"
        job["progress"] = 20
        job["message"] = f"Connecting to movie website for {req.title}..."

        stream_url, headers = resolve_website_movie_stream_sync(
            tmdb_id=req.tmdb_id,
            media_type=req.media_type,
            season=req.season,
            episode=req.episode,
            lang=req.lang,
        )

        job["progress"] = 50
        job["message"] = "Reading full movie stream metadata..."
        meta = probe_remote_stream(stream_url, headers)
        duration = meta["duration"]
        audio_idx = _match_hls_audio_index(meta.get("audio_tracks", []), req.lang)

        job["progress"] = 70
        job["message"] = "Scanning movie audio peaks for viral climax moments..."
        sparse_scores = probe_sparse_audio_energy(stream_url, headers, duration, num_probes=16)

        highlights = detect_remote_highlights(
            duration=duration,
            target_duration=req.target_duration,
            heatmap=None,
            chapters=None,
            sparse_scores=sparse_scores,
            transcript=None,
            title=req.title,
        )

        job["source_mode"] = "website_m3u8"
        job["source_url"] = stream_url
        job["preview_url"] = stream_url
        job["preview_headers"] = headers
        job["audio_track_index"] = audio_idx
        job["has_direct_preview"] = (".mp4" in stream_url.lower() and ".m3u8" not in stream_url.lower())
        job["website_meta"] = {
            "tmdb_id": req.tmdb_id,
            "media_type": req.media_type,
            "season": req.season,
            "episode": req.episode,
            "lang": req.lang,
        }
        job["title"] = f"{req.title} ({req.year})" if req.year else req.title
        job["duration"] = duration
        job["width"] = meta["width"]
        job["height"] = meta["height"]
        job["has_audio"] = meta["has_audio"]
        job["highlights"] = highlights
        job["status"] = "ready"
        job["progress"] = 100
        job["message"] = f"Movie website stream ready! Found {len(highlights)} viral moment(s) to clip."
        save_state()
    except Exception as exc:
        job["status"] = "error"
        job["message"] = f"Website stream failed: {exc}"
        save_state()


def download_full_cached_sync(job_id: str, url: str) -> Path:
    """Download <=12min clip/scene once at full speed so clipping is fast & reusable."""
    import yt_dlp

    out_tmpl = str(DOWNLOADS_DIR / f"{job_id}.%(ext)s")
    opts = get_ydl_base_opts({
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
        "outtmpl": out_tmpl,
        "merge_output_format": "mp4",
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    mp4 = DOWNLOADS_DIR / f"{job_id}.mp4"
    if mp4.exists():
        return mp4
    matches = [p for p in DOWNLOADS_DIR.glob(f"{job_id}.*") if not p.name.endswith(".part")]
    if not matches:
        raise RuntimeError("Download completed but video file was missing.")
    return matches[0]


def download_range_slice_sync(url: str, start: float, end: float, out_prefix: Path) -> Tuple[Path, float]:
    """Fast keyframe-copy slice download with 3s pre-roll padding (avoids slow 0.18x remote re-encoding)."""
    import yt_dlp
    from yt_dlp.utils import download_range_func

    pad_before = min(3.0, max(0.0, start))
    dl_start = max(0.0, start - pad_before)
    dl_end = max(dl_start + 2.0, end + 2.0)

    out_tmpl = str(out_prefix) + ".%(ext)s"
    opts = get_ydl_base_opts({
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
        "outtmpl": out_tmpl,
        "merge_output_format": "mp4",
        "download_ranges": download_range_func(None, [(dl_start, dl_end)]),
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    mp4 = Path(str(out_prefix) + ".mp4")
    if mp4.exists() and mp4.stat().st_size > 10000:
        return mp4, pad_before
    matches = [p for p in out_prefix.parent.glob(f"{out_prefix.name}.*") if not p.name.endswith(".part")]
    if not matches:
        raise RuntimeError("Range download completed but slice file was missing.")
    return matches[0], pad_before


def download_from_url_sync(job_id: str, url: str, target_duration: int):
    job = JOBS[job_id]
    try:
        import yt_dlp

        out_tmpl = str(DOWNLOADS_DIR / f"{job_id}.%(ext)s")

        def progress_hook(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                dl = d.get("downloaded_bytes") or 0
                if total > 0:
                    pct = int(min(65, (dl / total) * 65))
                    job["progress"] = pct
                    job["message"] = f"Downloading video... {int(dl / (1024 * 1024))} MB"

        ydl_opts = get_ydl_base_opts({
            "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
            "outtmpl": out_tmpl,
            "merge_output_format": "mp4",
            "progress_hooks": [progress_hook],
        })

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get("title") or "Clipped Video"
            heatmap = info.get("heatmap")
            downloaded_path = Path(ydl.prepare_filename(info))
            mp4_path = downloaded_path.with_suffix(".mp4")
            final_path = mp4_path if mp4_path.exists() else downloaded_path

        if not final_path.exists():
            matches = list(DOWNLOADS_DIR.glob(f"{job_id}.*"))
            if not matches:
                raise RuntimeError("Download finished but output file was not found.")
            final_path = matches[0]

        job["title"] = title
        job["source_mode"] = "local"
        job["has_direct_preview"] = True
        job["file_path"] = str(final_path)
        analyze_job_sync(job_id, final_path, target_duration, heatmap)
    except Exception as exc:
        job["status"] = "error"
        job["message"] = f"Failed to fetch link: {exc}"
        save_state()


def analyze_job_sync(job_id: str, file_path: Path, target_duration: int, heatmap: Optional[List[dict]] = None):
    job = JOBS[job_id]
    try:
        job["status"] = "analyzing"
        job["progress"] = 75
        job["message"] = "Analyzing audio peaks & viral moments..."

        meta = probe_video(file_path)
        highlights = detect_viral_highlights(
            file_path, meta, target_duration, heatmap, title=job.get("title", "")
        )

        job["duration"] = meta["duration"]
        job["width"] = meta["width"]
        job["height"] = meta["height"]
        job["has_audio"] = meta["has_audio"]
        job["highlights"] = highlights
        job["status"] = "ready"
        job["progress"] = 100
        job["message"] = f"Ready! Found {len(highlights)} viral highlight candidate(s)."
        save_state()
    except Exception as exc:
        job["status"] = "error"
        job["message"] = f"Analysis failed: {exc}"
        save_state()


def render_clip_sync(clip_id: str, job_id: str, req: ExportRequest):
    clip = CLIPS[clip_id]
    job = JOBS[job_id]
    out_filename = f"{clip_id}.mp4"
    out_path = CLIPS_DIR / out_filename
    temp_wav = CLIPS_DIR / f"{clip_id}_audio.wav"
    temp_mix_wav = CLIPS_DIR / f"{clip_id}_mix.wav"
    temp_ass = CLIPS_DIR / f"{clip_id}_overlay.ass"
    temp_raw: Optional[Path] = None

    try:
        total_dur = float(job.get("duration") or 0)
        start = max(0.0, float(req.start))
        end = min(total_dur, float(req.end)) if total_dur > 0 else float(req.end)
        duration = max(1.0, end - start)

        if job.get("file_path") and Path(job["file_path"]).exists():
            src_path = Path(job["file_path"])
            clip_start = start
            clip["progress"] = 15
            clip["message"] = "Preparing local video segment..."
        elif job.get("source_mode") == "website_m3u8":
            clip["progress"] = 12
            clip["message"] = f"Fetching {int(round(duration))}s clip from movie website stream..."
            temp_raw = CLIPS_DIR / f"{clip_id}_raw.mp4"
            headers = job.get("preview_headers") or {}
            audio_idx = int(job.get("audio_track_index") or 0)
            try:
                download_m3u8_slice_sync(job["source_url"], headers, start, duration, temp_raw, audio_index=audio_idx)
            except Exception:
                wm = job.get("website_meta") or {}
                if wm.get("tmdb_id"):
                    clip["message"] = "Refreshing movie website stream token..."
                    new_url, new_headers = resolve_website_movie_stream_sync(
                        tmdb_id=str(wm["tmdb_id"]),
                        media_type=wm.get("media_type", "movie"),
                        season=int(wm.get("season", 1)),
                        episode=int(wm.get("episode", 1)),
                        lang=wm.get("lang", ""),
                    )
                    job["source_url"] = new_url
                    job["preview_url"] = new_url
                    job["preview_headers"] = new_headers
                    save_state()
                    download_m3u8_slice_sync(new_url, new_headers, start, duration, temp_raw, audio_index=audio_idx)
                else:
                    raise
            src_path = temp_raw
            clip_start = 0.0
        elif 0 < total_dur <= 720:
            clip["progress"] = 12
            clip["message"] = "Downloading video for fast clipping (cached for instant re-clips)..."
            cached_path = download_full_cached_sync(job_id, job["source_url"])
            job["file_path"] = str(cached_path)
            job["source_mode"] = "local"
            job["has_direct_preview"] = True
            save_state()
            src_path = cached_path
            clip_start = start
        else:
            clip["progress"] = 10
            clip["message"] = f"Fast-fetching {int(round(duration))}s clip segment..."
            raw_prefix = CLIPS_DIR / f"{clip_id}_raw"
            temp_raw, clip_start = download_range_slice_sync(job["source_url"], start, end, raw_prefix)
            src_path = temp_raw

        use_pro_audio = bool(req.enable_commentary or req.pro_audio_norm or req.add_sfx)
        mixed_audio_path: Optional[Path] = None
        if use_pro_audio and (job.get("has_audio", True) or req.enable_commentary):
            clip["progress"] = 25
            clip["message"] = (
                "Generating AI commentary & mixing -14 LUFS audio..."
                if req.enable_commentary
                else "Mastering audio (-14 LUFS + intro SFX)..."
            )
            mixed_audio_path = audio_studio.build_pro_audio_mix(
                src_path=src_path,
                clip_start=clip_start,
                duration=duration,
                out_wav=temp_mix_wav,
                has_movie_audio=bool(job.get("has_audio", True)),
                enable_commentary=req.enable_commentary,
                commentary_text=req.commentary_text,
                commentary_voice=req.commentary_voice,
                title=job.get("title", ""),
                add_sfx=req.add_sfx,
                pro_audio_norm=req.pro_audio_norm,
                temp_dir=CLIPS_DIR,
            )

        caption_events: List[dict] = []
        if req.burn_captions and (mixed_audio_path or job.get("has_audio", True)):
            clip["progress"] = 38
            clip["message"] = "Transcribing audio for viral captions..."
            if mixed_audio_path and mixed_audio_path.exists():
                wav_cmd = [
                    "ffmpeg", "-y", "-v", "error",
                    "-i", str(mixed_audio_path),
                    "-ac", "1", "-ar", "16000",
                    str(temp_wav),
                ]
            else:
                wav_cmd = [
                    "ffmpeg", "-y", "-v", "error",
                    "-ss", f"{clip_start:.3f}",
                    "-t", f"{duration:.3f}",
                    "-i", str(src_path),
                    "-vn", "-ac", "1", "-ar", "16000",
                    str(temp_wav),
                ]
            subprocess.run(wav_cmd, check=True)
            if temp_wav.exists() and temp_wav.stat().st_size > 1000:
                caption_events = transcribe_segment_chunks(temp_wav)

        if req.aspect_mode in ("9:16_blur", "9:16_crop"):
            out_w, out_h = 1080, 1920
        else:
            src_w = int(job.get("width", 1920))
            src_h = int(job.get("height", 1080))
            out_w = src_w - (src_w % 2)
            out_h = src_h - (src_h % 2)

        need_ass = bool(req.hook_text.strip() or req.cta_text.strip() or caption_events)
        if need_ass:
            build_ass_overlay(temp_ass, duration, out_w, out_h, req.hook_text, req.cta_text, caption_events)

        clip["progress"] = 60
        clip["message"] = "Rendering MP4 with FFmpeg..."

        if req.aspect_mode == "9:16_blur":
            vf = (
                "[0:v]split=2[bg][fg];"
                "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:3[bg_b];"
                "[fg]scale=1080:-2[fg_s];"
                "[bg_b][fg_s]overlay=(W-w)/2:(H-h)/2"
            )
            if need_ass:
                vf += f"[vbase];[vbase]ass={temp_ass.name}[vout]"
            else:
                vf += "[vout]"
        elif req.aspect_mode == "9:16_crop":
            vf = "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
            if need_ass:
                vf += f",ass={temp_ass.name}"
            vf += "[vout]"
        else:
            vf = "[0:v]scale=trunc(iw/2)*2:trunc(ih/2)*2"
            if need_ass:
                vf += f",ass={temp_ass.name}"
            vf += "[vout]"

        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{clip_start:.3f}",
            "-t", f"{duration:.3f}",
            "-i", str(src_path),
        ]
        if mixed_audio_path and mixed_audio_path.exists():
            cmd.extend(["-i", str(mixed_audio_path)])
            cmd.extend(["-filter_complex", vf, "-map", "[vout]", "-map", "1:a", "-c:a", "aac", "-b:a", "192k"])
        elif job.get("has_audio", True):
            cmd.extend(["-filter_complex", vf, "-map", "[vout]", "-map", "0:a?", "-c:a", "aac", "-b:a", "160k"])
        else:
            cmd.extend(["-filter_complex", vf, "-map", "[vout]", "-an"])

        cmd.extend([
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(out_path),
        ])

        # Run inside CLIPS_DIR so relative ass={temp_ass.name} avoids Windows drive colon escaping
        subprocess.run(cmd, cwd=str(CLIPS_DIR), check=True)

        size_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
        clip["status"] = "done"
        clip["progress"] = 100
        clip["message"] = "Clip ready!"
        clip["filename"] = out_filename
        clip["file_path"] = str(out_path)
        clip["size_mb"] = size_mb
        clip["duration"] = round(duration, 2)
        clip["download_url"] = f"/media/clip/{out_filename}"
        clip.setdefault("uploads", {})
        save_state()

        auto_platforms = []
        if req.auto_upload_youtube:
            auto_platforms.append("youtube")
        if req.auto_upload_tiktok:
            auto_platforms.append("tiktok")
        if auto_platforms:
            upload_title = req.upload_title.strip() or req.hook_text.strip() or job.get("title", "Clipped Short")
            run_social_uploads_sync(
                clip_id=clip_id,
                platforms=auto_platforms,
                title=upload_title,
                description=req.upload_description,
                tags=req.upload_tags,
                yt_privacy=req.yt_privacy,
                tiktok_mode=req.tiktok_mode,
                tiktok_privacy=req.tiktok_privacy,
            )
    except Exception as exc:
        clip["status"] = "error"
        clip["message"] = f"Render failed: {exc}"
        save_state()
    finally:
        for tmp in (temp_wav, temp_mix_wav, temp_ass, temp_raw):
            if tmp and tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass


def stream_file_range(file_path: Path, request: Request, download_name: Optional[str] = None):
    file_size = file_path.stat().st_size
    range_header = request.headers.get("range")
    headers = {"Accept-Ranges": "bytes"}
    if download_name:
        headers["Content-Disposition"] = f'attachment; filename="{download_name}"'

    if range_header:
        match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else file_size - 1
            end = min(end, file_size - 1)
            length = end - start + 1

            def iter_range():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        data = f.read(min(65536, remaining))
                        if not data:
                            break
                        remaining -= len(data)
                        yield data

            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(length)
            return StreamingResponse(iter_range(), status_code=206, media_type="video/mp4", headers=headers)

    return FileResponse(path=str(file_path), media_type="video/mp4", headers=headers)


@app.get("/", response_class=HTMLResponse)
async def home():
    index_file = STATIC_DIR / "index.html"
    return HTMLResponse(index_file.read_text(encoding="utf-8"))


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/youtube/cookies/status")
async def youtube_cookies_status():
    configured = COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 20
    return {"configured": configured}


@app.post("/api/youtube/cookies")
async def save_youtube_cookies(request: Request):
    body = await request.json()
    cookies_txt = (body.get("cookies") or "").strip()
    if not cookies_txt:
        if COOKIES_FILE.exists():
            COOKIES_FILE.unlink()
        return {"configured": False, "message": "YouTube cookies cleared."}
    COOKIES_FILE.write_text(cookies_txt, encoding="utf-8")
    return {"configured": True, "message": "YouTube cookies saved! Cloud YouTube extraction is now authenticated."}


@app.get("/api/gemini/key/status")
async def gemini_key_status():
    return {"configured": bool(audio_studio.get_gemini_api_key())}


@app.post("/api/gemini/key")
async def save_gemini_key(request: Request):
    body = await request.json()
    saved = audio_studio.set_gemini_api_key(body.get("api_key") or "")
    return {
        "configured": saved,
        "message": "Gemini API key saved! Gemini 2.5 Studio Voices are now active." if saved else "Gemini API key cleared.",
    }


@app.get("/api/movie-clips/search")
async def movie_clips_search(q: str = Query(..., min_length=1), lang: str = Query("")):
    """Search YouTube for movie scene clips by movie name and optional language using yt-dlp."""
    import yt_dlp

    lang_names = {
        "hi": "Hindi",
        "en": "English",
        "ta": "Tamil",
        "te": "Telugu",
        "es": "Spanish",
        "fr": "French",
        "ja": "Japanese",
        "ko": "Korean",
        "ar": "Arabic",
    }
    lang_label = lang_names.get(lang.lower().strip(), lang.strip())

    def _search():
        if lang_label:
            queries = [
                f"{q} {lang_label} movie scene clip",
                f"{q} {lang_label} dubbed scene",
            ]
        else:
            queries = [
                f"{q} best scene movie clip",
                f"{q} movie scene HD",
            ]
        seen_ids = set()
        results = []

        ydl_opts = get_ydl_base_opts({
            "extract_flat": True,
            "skip_download": True,
        })

        for search_q in queries:
            if len(results) >= 10:
                break
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(f"ytsearch8:{search_q}", download=False)
                    for entry in (info or {}).get("entries", []) or []:
                        vid = entry.get("id", "")
                        if not vid or vid in seen_ids:
                            continue
                        dur = entry.get("duration") or 0
                        # Keep clips between 30s and 600s (skip full movies & too-short)
                        if dur < 30 or dur > 600:
                            continue
                        seen_ids.add(vid)
                        thumb = entry.get("thumbnail") or entry.get("thumbnails", [{}])[-1].get("url", "") if entry.get("thumbnails") else ""
                        if not thumb:
                            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                        results.append({
                            "id": vid,
                            "url": f"https://www.youtube.com/watch?v={vid}",
                            "title": entry.get("title", "Unknown Clip"),
                            "duration": dur,
                            "duration_str": f"{dur // 60}:{dur % 60:02d}",
                            "view_count": entry.get("view_count") or 0,
                            "channel": entry.get("channel") or entry.get("uploader") or "",
                            "thumbnail": thumb,
                        })
                        if len(results) >= 10:
                            break
            except Exception:
                continue

        # Sort by view count (most popular scenes first)
        results.sort(key=lambda x: x.get("view_count", 0), reverse=True)
        return results[:8]

    loop = asyncio.get_running_loop()
    try:
        clips = await loop.run_in_executor(None, _search)
    except Exception:
        clips = []
    return JSONResponse({"results": clips, "query": q})


@app.get("/api/tmdb/search")
async def tmdb_search(q: str = Query(..., min_length=1)):
    def _fetch():
        qs = urllib.parse.urlencode({"api_key": TMDB_API_KEY, "query": q, "include_adult": "false"})
        results = []
        try:
            with urllib.request.urlopen(f"https://api.themoviedb.org/3/search/multi?{qs}", timeout=8) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception:
            return results

        for item in data.get("results", []):
            mtype = item.get("media_type")
            if mtype not in ("movie", "tv"):
                continue
            tid = item["id"]
            title = item.get("title") or item.get("name") or "Unknown"
            year = (item.get("release_date") or item.get("first_air_date") or "")[:4]
            poster = f"https://image.tmdb.org/t/p/w200{item['poster_path']}" if item.get("poster_path") else None
            
            trailer_url = None
            try:
                vqs = urllib.parse.urlencode({"api_key": TMDB_API_KEY})
                with urllib.request.urlopen(f"https://api.themoviedb.org/3/{mtype}/{tid}/videos?{vqs}", timeout=4) as vr:
                    vdata = json.loads(vr.read().decode("utf-8"))
                for v in vdata.get("results", []):
                    if v.get("site") == "YouTube" and v.get("type") in ("Trailer", "Teaser"):
                        trailer_url = f"https://www.youtube.com/watch?v={v['key']}"
                        if v.get("type") == "Trailer":
                            break
            except Exception:
                pass

            worker_stream = f"https://cinelyx-api.surajjsingh0111.workers.dev/api/source?id={tid}&type={mtype}"

            results.append({
                "id": tid,
                "tmdb_id": tid,
                "type": mtype,
                "media_type": mtype,
                "title": title,
                "year": year,
                "poster": poster,
                "trailer_url": trailer_url or worker_stream,
                "worker_stream": worker_stream,
                "has_trailer": bool(trailer_url),
            })
            if len(results) >= 8:
                break
        return results

    loop = asyncio.get_running_loop()
    try:
        items = await loop.run_in_executor(None, _fetch)
    except Exception:
        items = []
    return JSONResponse({"results": items})


@app.post("/api/ingest/url")
async def ingest_url(req: IngestUrlRequest):
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Please enter a valid http/https video URL.")

    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {
        "job_id": job_id,
        "source_url": url,
        "source_mode": "local" if req.full_download else "remote",
        "title": "Loading video...",
        "status": "downloading" if req.full_download else "analyzing",
        "progress": 5,
        "message": "Starting full download..." if req.full_download else "Fetching metadata (no full download)...",
        "highlights": [],
        "created_at": time.time(),
    }
    save_state()

    loop = asyncio.get_running_loop()
    worker_fn = download_from_url_sync if req.full_download else inspect_url_sync
    loop.run_in_executor(None, worker_fn, job_id, url, req.target_duration)
    return {"job_id": job_id}


@app.post("/api/ingest/local")
async def ingest_local(req: IngestLocalRequest):
    file_path = Path(req.file_path.strip().strip('"'))
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Local video file not found.")

    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {
        "job_id": job_id,
        "source_mode": "local",
        "has_direct_preview": True,
        "title": file_path.stem,
        "file_path": str(file_path),
        "status": "analyzing",
        "progress": 50,
        "message": "Scanning local movie for viral moments...",
        "highlights": [],
        "created_at": time.time(),
    }
    save_state()

    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, analyze_job_sync, job_id, file_path, req.target_duration)
    return {"job_id": job_id}


@app.post("/api/ingest/website-movie")
async def ingest_website_movie(req: IngestWebsiteMovieRequest):
    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {
        "job_id": job_id,
        "source_mode": "website_m3u8",
        "title": f"{req.title} ({req.year})" if req.year else req.title,
        "status": "analyzing",
        "progress": 10,
        "message": f"Resolving movie website stream for {req.title}...",
        "highlights": [],
        "created_at": time.time(),
    }
    save_state()

    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, inspect_website_movie_sync, job_id, req)
    return {"job_id": job_id}


@app.post("/api/ingest/upload")
async def ingest_upload(request: Request):
    raw_name = request.headers.get("x-filename", "uploaded_video.mp4")
    safe_name = Path(raw_name).name
    ext = Path(safe_name).suffix.lower() or ".mp4"
    target_duration = int(request.headers.get("x-target-duration", "75") or 75)

    job_id = uuid.uuid4().hex[:10]
    dest = DOWNLOADS_DIR / f"{job_id}{ext}"

    with open(dest, "wb") as f:
        async for chunk in request.stream():
            f.write(chunk)

    JOBS[job_id] = {
        "job_id": job_id,
        "source_url": safe_name,
        "source_mode": "local",
        "has_direct_preview": True,
        "title": Path(safe_name).stem,
        "file_path": str(dest),
        "status": "analyzing",
        "progress": 60,
        "message": "Uploaded! Analyzing video highlights...",
        "highlights": [],
        "created_at": time.time(),
    }
    save_state()

    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, analyze_job_sync, job_id, dest, target_duration, None)
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job_clips = [c for c in CLIPS.values() if c.get("job_id") == job_id]
    job_clips.sort(key=lambda c: c.get("created_at", 0), reverse=True)
    return {**job, "clips": job_clips}


@app.get("/api/history")
async def get_history():
    jobs = sorted(JOBS.values(), key=lambda j: j.get("created_at", 0), reverse=True)[:10]
    clips = sorted(CLIPS.values(), key=lambda c: c.get("created_at", 0), reverse=True)[:20]
    return {"jobs": jobs, "clips": clips}


@app.get("/media/source/{job_id}")
async def media_source(job_id: str, request: Request):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Source video not found")

    if job.get("file_path") and Path(job["file_path"]).exists():
        return stream_file_range(Path(job["file_path"]), request)

    preview_url = job.get("preview_url")
    if preview_url:
        import requests as req_lib

        fwd_headers = dict(job.get("preview_headers") or {})
        if request.headers.get("range"):
            fwd_headers["Range"] = request.headers["range"]

        r = req_lib.get(preview_url, headers=fwd_headers, stream=True, timeout=15)
        resp_headers = {"Accept-Ranges": "bytes"}
        for h in ("Content-Range", "Content-Length", "Content-Type"):
            if r.headers.get(h):
                resp_headers[h] = r.headers[h]
        return StreamingResponse(
            r.iter_content(chunk_size=65536),
            status_code=r.status_code,
            media_type=r.headers.get("Content-Type", "video/mp4"),
            headers=resp_headers,
        )

    raise HTTPException(status_code=404, detail="Source preview stream unavailable")


@app.post("/api/jobs/{job_id}/export")
async def export_clip(job_id: str, req: ExportRequest):
    job = JOBS.get(job_id)
    if not job or job.get("status") != "ready":
        raise HTTPException(status_code=400, detail="Video is not ready for clipping yet.")
    if req.end <= req.start:
        raise HTTPException(status_code=400, detail="End time must be greater than start time.")

    clip_id = f"clip_{uuid.uuid4().hex[:8]}"
    CLIPS[clip_id] = {
        "clip_id": clip_id,
        "job_id": job_id,
        "title": job.get("title", "Clip"),
        "start": req.start,
        "end": req.end,
        "aspect_mode": req.aspect_mode,
        "status": "rendering",
        "progress": 5,
        "message": "Queued for FFmpeg render...",
        "created_at": time.time(),
    }
    save_state()

    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, render_clip_sync, clip_id, job_id, req)
    return {"clip_id": clip_id}


@app.post("/api/jobs/{job_id}/auto-clip")
async def auto_clip_viral_moments(job_id: str, req: AutoClipRequest):
    """Automatically render the top N highest-scoring viral moments for this video."""
    job = JOBS.get(job_id)
    if not job or job.get("status") != "ready":
        raise HTTPException(status_code=400, detail="Video is not ready for clipping yet.")
    highlights = job.get("highlights") or []
    if not highlights:
        raise HTTPException(status_code=400, detail="No viral highlights detected for this video.")

    top_n = highlights[: max(1, min(5, req.count))]
    clip_ids = []
    loop = asyncio.get_running_loop()

    for h in top_n:
        clip_id = f"clip_{uuid.uuid4().hex[:8]}"
        hook = h.get("suggested_hook") or build_suggested_hook(job.get("title", ""), "", h.get("viral_tag", ""))
        CLIPS[clip_id] = {
            "clip_id": clip_id,
            "job_id": job_id,
            "title": job.get("title", "Clip"),
            "start": float(h["start"]),
            "end": float(h["end"]),
            "aspect_mode": req.aspect_mode,
            "status": "rendering",
            "progress": 5,
            "message": f"Queued Viral #{h['id']} ({h.get('viral_tag', 'Peak')})...",
            "created_at": time.time(),
        }
        clip_ids.append(clip_id)
        exp_req = ExportRequest(
            start=float(h["start"]),
            end=float(h["end"]),
            aspect_mode=req.aspect_mode,
            hook_text=hook,
            cta_text=req.cta_text,
            burn_captions=req.burn_captions,
            enable_commentary=req.enable_commentary,
            commentary_voice=req.commentary_voice,
            add_sfx=req.add_sfx,
            pro_audio_norm=req.pro_audio_norm,
        )
        loop.run_in_executor(None, render_clip_sync, clip_id, job_id, exp_req)

    save_state()
    return {"clip_ids": clip_ids, "count": len(clip_ids)}


@app.get("/api/clips/{clip_id}")
async def get_clip(clip_id: str):
    clip = CLIPS.get(clip_id)
    if not clip:
        raise HTTPException(status_code=404, detail="Clip not found")
    return clip


@app.get("/media/clip/{filename}")
async def media_clip(filename: str, request: Request, download: int = 0):
    safe_name = Path(filename).name
    path = CLIPS_DIR / safe_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="Clip file not found")
    return stream_file_range(path, request, download_name=safe_name if download else None)


def run_social_uploads_sync(
    clip_id: str,
    platforms: List[str],
    title: str,
    description: str = "",
    tags: str = "",
    yt_privacy: str = "private",
    tiktok_mode: str = "draft",
    tiktok_privacy: str = "SELF_ONLY",
):
    clip = CLIPS.get(clip_id)
    if not clip or not clip.get("file_path"):
        return
    file_path = Path(clip["file_path"])
    uploads = clip.setdefault("uploads", {})
    tag_list = [t.strip().lstrip("#") for t in tags.split(",") if t.strip()]

    if "youtube" in platforms:
        uploads["youtube"] = {"status": "uploading", "message": "Uploading to YouTube..."}
        save_state()
        try:
            res = social_upload.upload_to_youtube(
                file_path=file_path,
                title=title,
                description=description,
                tags=tag_list,
                privacy_status=yt_privacy,
            )
            uploads["youtube"] = {
                "status": "done",
                "message": f"Uploaded ({res['privacy_status']})",
                "url": res["url"],
                "video_id": res["video_id"],
            }
        except Exception as exc:
            uploads["youtube"] = {"status": "error", "message": str(exc)}
        save_state()

    if "tiktok" in platforms:
        uploads["tiktok"] = {"status": "uploading", "message": "Uploading to TikTok..."}
        save_state()
        try:
            tt_title = title
            if tag_list:
                tt_title = f"{title} " + " ".join(f"#{t}" for t in tag_list[:5])
            res = social_upload.upload_to_tiktok(
                file_path=file_path,
                title=tt_title,
                mode=tiktok_mode,
                privacy_level=tiktok_privacy,
            )
            uploads["tiktok"] = {
                "status": "done",
                "message": f"TikTok {res['mode']} ({res['status']})",
                "publish_id": res["publish_id"],
            }
        except Exception as exc:
            uploads["tiktok"] = {"status": "error", "message": str(exc)}
        save_state()


def _oauth_done_html(title: str, message: str, success: bool = True) -> HTMLResponse:
    color = "#00ffa3" if success else "#f87171"
    return HTMLResponse(
        f"""<!DOCTYPE html><html><body style="background:#0f1014;color:#fff;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
        <div style="text-align:center;max-width:420px;padding:24px;background:#15171e;border:1px solid #242736;border-radius:16px">
          <h2 style="color:{color};margin-top:0">{title}</h2>
          <p style="color:#d1d5db;font-size:14px">{message}</p>
          <a href="/" style="display:inline-block;margin-top:12px;padding:10px 18px;background:#00ffa3;color:#000;border-radius:10px;text-decoration:none;font-weight:700">Return to Clip Studio</a>
        </div>
        <script>if(window.opener){{window.opener.postMessage({{type:'social_connected'}},'*');setTimeout(()=>window.close(),1200);}}</script>
        </body></html>"""
    )


@app.get("/api/social/status")
async def social_status():
    return social_upload.get_public_status()


@app.post("/api/social/config")
async def social_save_config(req: SocialConfigRequest):
    social_upload.update_credentials(
        google_client_id=req.google_client_id,
        google_client_secret=req.google_client_secret,
        tiktok_client_key=req.tiktok_client_key,
        tiktok_client_secret=req.tiktok_client_secret,
    )
    return social_upload.get_public_status()


@app.post("/api/social/disconnect/{platform}")
async def social_disconnect(platform: str):
    if platform not in ("youtube", "tiktok"):
        raise HTTPException(status_code=400, detail="Unknown platform")
    social_upload.disconnect_platform(platform)
    return social_upload.get_public_status()


@app.get("/api/social/youtube/auth")
async def youtube_auth(request: Request):
    redirect_uri = str(request.url_for("youtube_callback"))
    try:
        auth_url = social_upload.build_youtube_auth_url(redirect_uri)
        return RedirectResponse(auth_url)
    except ValueError as exc:
        return _oauth_done_html("YouTube Setup Required", str(exc), success=False)


@app.get("/api/social/youtube/callback")
async def youtube_callback(code: str = "", state: str = "", error: str = ""):
    if error:
        return _oauth_done_html("YouTube Auth Cancelled", error, success=False)
    try:
        channel = social_upload.handle_youtube_callback(code, state)
        return _oauth_done_html("YouTube Connected!", f"Connected channel: {channel}")
    except Exception as exc:
        return _oauth_done_html("YouTube Auth Error", str(exc), success=False)


@app.get("/api/social/tiktok/auth")
async def tiktok_auth(request: Request, direct: int = 0):
    redirect_uri = str(request.url_for("tiktok_callback"))
    try:
        auth_url = social_upload.build_tiktok_auth_url(redirect_uri, include_direct_publish=bool(direct))
        return RedirectResponse(auth_url)
    except ValueError as exc:
        return _oauth_done_html("TikTok Setup Required", str(exc), success=False)


@app.get("/api/social/tiktok/callback")
async def tiktok_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    if error:
        return _oauth_done_html("TikTok Auth Cancelled", error_description or error, success=False)
    try:
        name = social_upload.handle_tiktok_callback(code, state)
        return _oauth_done_html("TikTok Connected!", f"Connected account: {name}")
    except Exception as exc:
        return _oauth_done_html("TikTok Auth Error", str(exc), success=False)


@app.post("/api/clips/{clip_id}/upload")
async def upload_clip_to_social(clip_id: str, req: UploadClipRequest):
    clip = CLIPS.get(clip_id)
    if not clip or clip.get("status") != "done":
        raise HTTPException(status_code=400, detail="Clip must finish rendering before uploading.")
    platforms = [p for p in req.platforms if p in ("youtube", "tiktok")]
    if not platforms:
        raise HTTPException(status_code=400, detail="Select at least one platform (youtube or tiktok).")

    title = req.title.strip() or clip.get("title", "Clipped Short")
    loop = asyncio.get_running_loop()
    loop.run_in_executor(
        None,
        run_social_uploads_sync,
        clip_id,
        platforms,
        title,
        req.description,
        req.tags,
        req.yt_privacy,
        req.tiktok_mode,
        req.tiktok_privacy,
    )
    return {"status": "started", "platforms": platforms}


class LiveStreamStartRequest(BaseModel):
    rtmp_url: str
    stream_key: str
    source_type: str = "clip"  # "clip" | "local_file" | "stream_url"
    clip_ids: Optional[List[str]] = None
    file_path: Optional[str] = None
    stream_url: Optional[str] = None
    movie_title: Optional[str] = ""
    audio_track_index: Optional[int] = 0
    audio_language: Optional[str] = "Default"
    website_cta: Optional[str] = "cinelyx.blogspot.com"
    top_banner: Optional[str] = "🔴 LIVE STREAM"
    bottom_cta: Optional[str] = "🍿 WATCH FULL MOVIE IN 4K (LINK IN BIO)"
    aspect_mode: str = "9:16_branded"  # 9:16_branded | 9:16_blur | 16:9
    loop_stream: bool = True
    bitrate_kbps: int = 2500


LIVE_STREAM = {
    "status": "idle",  # idle | streaming | stopped | error
    "proc": None,
    "started_at": None,
    "playlist_path": None,
    "source_type": "",
    "stream_label": "",
    "clip_count": 0,
    "rtmp_server": "",
    "masked_key": "",
    "last_error": "",
}


def _stop_live_stream_proc():
    proc = LIVE_STREAM.get("proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    LIVE_STREAM["proc"] = None
    pl = LIVE_STREAM.get("playlist_path")
    if pl:
        try:
            Path(pl).unlink(missing_ok=True)
        except Exception:
            pass
        LIVE_STREAM["playlist_path"] = None


atexit.register(_stop_live_stream_proc)


def _monitor_live_stream(proc: subprocess.Popen, secret_key: str):
    stderr_lines: List[str] = []
    try:
        if proc.stderr:
            for raw in proc.stderr:
                line = raw.decode(errors="ignore").strip()
                if line:
                    stderr_lines.append(line)
                    if len(stderr_lines) > 12:
                        stderr_lines.pop(0)
        rc = proc.wait()
    except Exception as exc:
        rc = -1
        stderr_lines.append(str(exc))

    if LIVE_STREAM.get("proc") is proc:
        LIVE_STREAM["proc"] = None
        if LIVE_STREAM.get("status") == "streaming":
            if rc == 0:
                LIVE_STREAM["status"] = "stopped"
            else:
                tail = " | ".join(stderr_lines[-3:]) or f"FFmpeg exited with code {rc}"
                if secret_key:
                    tail = tail.replace(secret_key, "***")
                LIVE_STREAM["status"] = "error"
                LIVE_STREAM["last_error"] = tail


@app.get("/api/media/local-files")
async def list_local_media_files(folder: Optional[str] = None):
    """Scan downloads, clips, and optional custom local directory for playable/streamable movies."""
    folders_to_scan = [
        ("Downloads / Movies", DOWNLOADS_DIR),
        ("Exported Clips", CLIPS_DIR),
    ]
    if folder:
        p = Path(folder.strip())
        if p.exists() and p.is_dir():
            folders_to_scan.append((f"Custom: {p.name}", p))

    exts = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".ts", ".m4v"}
    results = []
    for label, d in folders_to_scan:
        if not d.exists():
            continue
        for f in d.iterdir():
            if f.is_file() and f.suffix.lower() in exts:
                try:
                    stat = f.stat()
                    size_mb = round(stat.st_size / (1024 * 1024), 1)
                    results.append({
                        "name": f.name,
                        "path": str(f.resolve()),
                        "size_mb": size_mb,
                        "category": label,
                        "ext": f.suffix.lower().replace(".", "").upper(),
                        "is_clip": "clip" in label.lower(),
                        "modified": int(stat.st_mtime),
                    })
                except Exception:
                    pass

    results.sort(key=lambda x: x["modified"], reverse=True)
    return {"files": results}


@app.get("/api/media/probe-audio")
async def probe_media_audio(file_path: str = Query(...)):
    """Extract all available audio streams and languages from a video file."""
    p = Path(file_path.strip())
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_streams",
        "-select_streams", "a",
        "-of", "json",
        str(p.resolve())
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        info = json.loads(res.stdout)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to probe audio tracks: {exc}")

    tracks = []
    streams = info.get("streams", [])
    lang_names = {
        "hin": "Hindi (हिंदी)",
        "eng": "English",
        "spa": "Spanish (Español)",
        "fre": "French (Français)",
        "fra": "French (Français)",
        "ger": "German (Deutsch)",
        "deu": "German (Deutsch)",
        "ita": "Italian",
        "jpn": "Japanese (日本語)",
        "kor": "Korean (한국어)",
        "rus": "Russian",
        "tam": "Tamil (தமிழ்)",
        "tel": "Telugu (తెలుగు)",
        "kan": "Kannada (ಕನ್ನಡ)",
        "mal": "Malayalam (മലയാളം)",
        "ben": "Bengali (বাংলা)",
        "pan": "Punjabi (ਪੰਜਾਬੀ)",
        "mar": "Marathi (मराठी)",
        "und": "Unknown / Original",
    }

    for idx, s in enumerate(streams):
        lang = s.get("tags", {}).get("language", "") or s.get("tags", {}).get("LANGUAGE", "") or ""
        title = s.get("tags", {}).get("title", "") or s.get("tags", {}).get("handler_name", "") or ""
        channels = s.get("channels", 2)
        ch_layout = s.get("channel_layout", "stereo")
        codec = s.get("codec_name", "aac").upper()

        human_lang = lang_names.get(lang.lower(), lang.upper() if lang else f"Track {idx + 1}")
        label = f"Track {idx + 1}: {human_lang}"
        if title and title != "handler_name":
            label += f" — {title}"
        label += f" ({codec}, {ch_layout})"

        tracks.append({
            "track_index": idx,
            "stream_index": s.get("index"),
            "language_code": lang,
            "language_name": human_lang,
            "channels": channels,
            "codec": codec,
            "label": label,
        })

    if not tracks:
        tracks.append({
            "track_index": 0,
            "stream_index": 0,
            "language_code": "und",
            "language_name": "Default Audio",
            "channels": 2,
            "codec": "AAC",
            "label": "Track 1: Default Audio",
        })

    return {"tracks": tracks, "total": len(tracks)}


@app.get("/api/stream/status")
async def get_stream_status():
    proc = LIVE_STREAM.get("proc")
    running = bool(proc and proc.poll() is None)
    uptime = int(time.time() - LIVE_STREAM["started_at"]) if running and LIVE_STREAM.get("started_at") else 0
    return {
        "status": LIVE_STREAM["status"],
        "running": running,
        "uptime_sec": uptime,
        "source_type": LIVE_STREAM.get("source_type", ""),
        "stream_label": LIVE_STREAM.get("stream_label", ""),
        "clip_count": LIVE_STREAM["clip_count"],
        "rtmp_server": LIVE_STREAM["rtmp_server"],
        "masked_key": LIVE_STREAM["masked_key"],
        "last_error": LIVE_STREAM["last_error"],
    }


def _clean_drawtext_str(s: str) -> str:
    """Escape text safely for ffmpeg drawtext filter."""
    if not s:
        return ""
    # Remove chars that break ffmpeg filter graph
    s = s.replace("\\", "/").replace("'", "").replace(":", " - ").replace("%", " pct ")
    return s[:45].strip()


@app.post("/api/stream/start")
async def start_live_stream(req: LiveStreamStartRequest):
    rtmp_base = req.rtmp_url.strip().rstrip("/")
    stream_key = req.stream_key.strip().lstrip("/")
    if not rtmp_base.startswith(("rtmp://", "rtmps://")):
        raise HTTPException(status_code=400, detail="RTMP Server URL must start with rtmp:// or rtmps://")
    if not stream_key:
        raise HTTPException(status_code=400, detail="Stream Key is required.")

    _stop_live_stream_proc()

    bitrate = max(1000, min(6000, int(req.bitrate_kbps or 2500)))
    target_url = f"{rtmp_base}/{stream_key}"
    source_type = req.source_type or "clip"

    input_args: List[str] = []
    stream_label = ""
    clip_count = 0
    playlist_file = None

    if source_type == "clip":
        files: List[Path] = []
        for cid in (req.clip_ids or []):
            c = CLIPS.get(cid)
            if c and c.get("status") == "done" and c.get("file_path"):
                p = Path(c["file_path"])
                if p.exists():
                    files.append(p)
        if not files:
            raise HTTPException(status_code=400, detail="Select at least one finished exported clip to stream.")
        clip_count = len(files)
        stream_label = f"{clip_count} Clip(s)"

        playlist_file = CLIPS_DIR / f"live_playlist_{uuid.uuid4().hex[:6]}.txt"
        escaped_lines = []
        for p in files:
            safe_path = str(p.resolve()).replace("\\", "/").replace("'", "'\\''")
            escaped_lines.append(f"file '{safe_path}'\n")
        playlist_file.write_text("".join(escaped_lines), encoding="utf-8")

        if req.loop_stream:
            input_args.extend(["-stream_loop", "-1"])
        input_args.extend(["-f", "concat", "-safe", "0", "-i", str(playlist_file)])

    elif source_type == "local_file":
        if not req.file_path:
            raise HTTPException(status_code=400, detail="Local video file path is required.")
        p = Path(req.file_path.strip())
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail=f"Local video file not found: {req.file_path}")
        clip_count = 1
        stream_label = f"Local Movie: {p.name}"

        if req.loop_stream:
            input_args.extend(["-stream_loop", "-1"])
        input_args.extend(["-i", str(p.resolve())])

    elif source_type == "stream_url":
        if not req.stream_url:
            raise HTTPException(status_code=400, detail="Remote video stream URL is required.")
        url = req.stream_url.strip()
        clip_count = 1
        stream_label = req.movie_title or "Website Movie Stream"

        if req.loop_stream:
            input_args.extend(["-stream_loop", "-1"])
        input_args.extend(["-i", url])
    else:
        raise HTTPException(status_code=400, detail=f"Unknown source_type: {source_type}")

    # Build layout filter & audio stream mapping
    aspect = req.aspect_mode or "9:16_branded"
    lang_tag = f" ({req.audio_language})" if req.audio_language and req.audio_language not in ("Default", "") else ""
    safe_title = _clean_drawtext_str(f"{req.movie_title or 'LIVE MOVIE'}{lang_tag}")
    safe_top = _clean_drawtext_str(f"{req.top_banner or 'LIVE STREAM'}{lang_tag}")
    safe_cta = _clean_drawtext_str(req.bottom_cta or "WATCH FULL MOVIE IN 4K")
    safe_web = _clean_drawtext_str(req.website_cta or "cinelyx.blogspot.com")
    if req.audio_language and req.audio_language not in ("Default", ""):
        stream_label = f"{stream_label} [{req.audio_language}]"

    filter_complex = ""
    if aspect == "9:16_branded":
        # Viral 9:16 Vertical TikTok live layout with Monetag & Website CTA banner
        filter_complex = (
            "split=2[v_bg][v_fg];"
            "[v_bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5,eq=brightness=-0.3[bg];"
            "[v_fg]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2[base];"
            f"[base]drawbox=y=110:w=1080:h=90:color=red@0.85:t=fill,"
            f"drawtext=text='{safe_top}':fontcolor=white:fontsize=38:x=(w-text_w)/2:y=135,"
            f"drawbox=y=1380:w=1080:h=230:color=black@0.88:t=fill,"
            f"drawtext=text='{safe_cta}':fontcolor=yellow:fontsize=34:x=(w-text_w)/2:y=1405,"
            f"drawtext=text='{safe_web}':fontcolor=white:fontsize=48:x=(w-text_w)/2:y=1455,"
            f"drawtext=text='LINK IN BIO':fontcolor=lime:fontsize=28:x=(w-text_w)/2:y=1520[v_out]"
        )
    elif aspect == "9:16_blur":
        filter_complex = (
            "split=2[v_bg][v_fg];"
            "[v_bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5,eq=brightness=-0.25[bg];"
            "[v_fg]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2[v_out]"
        )
    else:
        # 16:9 Landscape with website watermark
        filter_complex = (
            "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
            f"drawbox=x=w-440:y=30:w=410:h=60:color=black@0.75:t=fill,"
            f"drawtext=text='{safe_web}':fontcolor=white:fontsize=28:x=w-420:y=48[v_out]"
        )

    audio_track = int(req.audio_track_index or 0)
    audio_map = f"0:a:{audio_track}?" if source_type != "clip" else "0:a:0?"

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-re"]
    cmd.extend(input_args)
    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[v_out]",
        "-map", audio_map,
        "-r", "30",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        "-b:v", f"{bitrate}k",
        "-maxrate", f"{bitrate}k",
        "-bufsize", f"{bitrate * 2}k",
        "-g", "60",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "44100",
        "-f", "flv",
        target_url,
    ])

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    LIVE_STREAM.update({
        "status": "streaming",
        "proc": proc,
        "started_at": time.time(),
        "playlist_path": str(playlist_file) if playlist_file else None,
        "source_type": source_type,
        "stream_label": stream_label,
        "clip_count": clip_count,
        "rtmp_server": rtmp_base,
        "masked_key": ("****" + stream_key[-4:]) if len(stream_key) > 4 else "****",
        "last_error": "",
    })
    threading.Thread(target=_monitor_live_stream, args=(proc, stream_key), daemon=True).start()
    return await get_stream_status()


@app.post("/api/stream/stop")
async def stop_live_stream():
    LIVE_STREAM["status"] = "stopped"
    _stop_live_stream_proc()
    return await get_stream_status()


# =================== AUTONOMOUS SELF-LEARNING BOT API ===================

class BotConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    preferred_language: Optional[str] = None
    post_to_youtube: Optional[bool] = None
    post_to_tiktok: Optional[bool] = None
    yt_privacy: Optional[str] = None
    tiktok_mode: Optional[str] = None
    tiktok_privacy: Optional[str] = None
    cta_text: Optional[str] = None
    burn_captions: Optional[bool] = None
    enable_commentary: Optional[bool] = None
    add_sfx: Optional[bool] = None
    pro_audio_norm: Optional[bool] = None


@app.get("/api/bot/status")
async def get_bot_status():
    return JSONResponse(auto_bot.get_bot_dashboard())


@app.post("/api/bot/config")
async def update_bot_config(req: BotConfigRequest):
    mem = auto_bot.load_memory()
    for field, val in req.dict(exclude_none=True).items():
        if field == "preferred_language":
            val = auto_bot.normalize_lang_code(val)
        mem["config"][field] = val
    auto_bot.save_memory(mem)
    return JSONResponse({"status": "saved", "config": mem["config"]})


@app.post("/api/bot/run")
async def trigger_bot_run(dry_run: bool = False, learn_only: bool = False):
    if auto_bot.BOT_RUNTIME.get("running"):
        return JSONResponse({"status": "busy", "message": "Bot cycle already running."}, status_code=409)
    threading.Thread(
        target=auto_bot.run_bot_cycle,
        kwargs={"dry_run": dry_run, "learn_only": learn_only},
        daemon=True,
    ).start()
    return JSONResponse({"status": "started", "dry_run": dry_run, "learn_only": learn_only})


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    uvicorn.run(app, host=host, port=port)
