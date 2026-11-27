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
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import social_upload

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
CLIPS_DIR = BASE_DIR / "clips"
STATIC_DIR = BASE_DIR / "static"
CACHE_DIR = BASE_DIR / "cache"
TEMP_DIR = BASE_DIR / "temp"
JOBS_FILE = BASE_DIR / "jobs_state.json"

for d in (DOWNLOADS_DIR, CLIPS_DIR, STATIC_DIR, CACHE_DIR, TEMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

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


def detect_viral_highlights(
    file_path: Path,
    meta: dict,
    target_duration: int = 75,
    heatmap: Optional[List[dict]] = None,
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
                "reason": "Full short clip",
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

    # Dynamic contrast: compare each second to surrounding 20s baseline
    contrast = []
    for i in range(n_secs):
        lo = max(0, i - 10)
        hi = min(n_secs, i + 10)
        local_avg = sum(norm_e[lo:hi]) / max(1, hi - lo)
        spike = max(0.0, norm_e[i] - local_avg * 0.7)
        contrast.append(0.55 * norm_e[i] + 0.45 * min(1.0, spike * 2.0))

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
            combined.append(0.6 * heat_sec[i] + 0.4 * contrast[i])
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
        total_raw = 0.45 * avg_score + 0.35 * peak_score + 0.20 * hook_score
        candidates.append((total_raw, start, end, peak_score, hook_score, has_heatmap and max(heat_sec[start:end]) > 0.5))

    if not candidates:
        candidates.append((0.8, 0, min(n_secs, win), 0.8, 0.8, False))

    candidates.sort(key=lambda x: x[0], reverse=True)
    top_raw = candidates[0][0] or 1.0

    selected = []
    for raw, start, end, peak, hook, is_hot in candidates:
        # Avoid overlapping already picked windows by > 25%
        overlap = False
        for s in selected:
            ov = min(end, s["end"]) - max(start, s["start"])
            if ov > win * 0.25:
                overlap = True
                break
        if overlap:
            continue

        rel = int(round(72 + 26 * (raw / top_raw)))
        score = max(70, min(99, rel))
        if is_hot:
            reason = "High replay spike + strong audio intensity"
        elif hook > 0.55:
            reason = "Strong opening hook + sustained energy"
        else:
            reason = "Dynamic audio climax & pacing peak"

        selected.append(
            {
                "id": len(selected) + 1,
                "start": float(start),
                "end": float(min(round(duration, 2), end)),
                "duration": round(min(duration, end) - start, 2),
                "score": score,
                "reason": reason,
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


def probe_sparse_audio_energy(audio_url: str, headers: dict, duration: float, num_probes: int = 10) -> Dict[int, float]:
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

    step = max(10.0, (duration - 5.0) / num_probes)
    scores: Dict[int, float] = {}
    started_at = time.time()

    for idx in range(num_probes):
        if time.time() - started_at > 10.0:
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
) -> List[dict]:
    if duration <= 5:
        return [{"id": 1, "start": 0.0, "end": round(duration, 2), "duration": round(duration, 2), "score": 90, "reason": "Full short clip"}]

    win = max(15, int(duration)) if duration <= 120 else max(60, min(120, int(target_duration)))
    n_secs = max(1, int(duration))

    # 1. Use YouTube Most-Replayed heatmap if available
    if heatmap:
        heat_sec = [0.0] * n_secs
        for pt in heatmap:
            s_idx = max(0, min(n_secs - 1, int(pt.get("start_time", 0))))
            e_idx = max(s_idx + 1, min(n_secs, int(pt.get("end_time", s_idx + 1))))
            val = float(pt.get("value", 0) or 0)
            for idx in range(s_idx, e_idx):
                heat_sec[idx] = max(heat_sec[idx], val)

        step = 5 if n_secs > win + 20 else 2
        candidates = []
        for start in range(0, max(0, n_secs - win) + 1, step):
            end = min(n_secs, start + win)
            seg = heat_sec[start:end]
            if seg:
                raw = 0.55 * (sum(seg) / len(seg)) + 0.45 * max(seg)
                candidates.append((raw, start, end))
        candidates.sort(key=lambda x: x[0], reverse=True)
        top_raw = candidates[0][0] or 1.0
        selected = []
        for raw, start, end in candidates:
            if any(min(end, s["end"]) - max(start, s["start"]) > win * 0.25 for s in selected):
                continue
            selected.append({
                "id": len(selected) + 1,
                "start": float(start),
                "end": float(min(round(duration, 2), end)),
                "duration": round(min(duration, end) - start, 2),
                "score": max(75, min(99, int(round(75 + 24 * (raw / top_raw))))),
                "reason": "High YouTube viewer replay retention peak",
            })
            if len(selected) >= 5:
                break
        if selected:
            return selected

    # 2. Use sparse audio energy probes if available
    if sparse_scores:
        ranked = sorted(sparse_scores.items(), key=lambda x: x[1], reverse=True)
        top_rms = ranked[0][1] or 1.0
        selected = []
        for ts, rms in ranked:
            start = max(0, min(max(0, int(duration) - win), ts - int(win * 0.35)))
            end = min(duration, start + win)
            if any(min(end, s["end"]) - max(start, s["start"]) > win * 0.25 for s in selected):
                continue
            selected.append({
                "id": len(selected) + 1,
                "start": float(start),
                "end": float(round(end, 2)),
                "duration": round(end - start, 2),
                "score": max(74, min(97, int(round(74 + 23 * (rms / top_rms))))),
                "reason": "High audio energy peak (sampled without full download)",
            })
            if len(selected) >= 4:
                break
        if selected:
            return selected

    # 3. Fallback: chapters or balanced pacing segments across the video
    anchors = []
    if chapters:
        for ch in chapters[:6]:
            st = float(ch.get("start_time", 0) or 0)
            title = ch.get("title") or "Chapter highlight"
            anchors.append((st, f"Chapter: {title[:40]}", 86))
    else:
        max_st = max(0.0, duration - win)
        fractions = [(0.0, "Opening hook", 88), (0.25, "Early buildup", 85), (0.55, "Midpoint climax", 91), (0.78, "Late finale peak", 89)]
        for frac, label, sc in fractions:
            st = round(min(max_st, max_st * frac), 1)
            anchors.append((st, label, sc))

    selected = []
    for st, reason, sc in anchors:
        end = min(duration, st + win)
        if any(min(end, s["end"]) - max(st, s["start"]) > win * 0.25 for s in selected):
            continue
        selected.append({
            "id": len(selected) + 1,
            "start": float(st),
            "end": float(round(end, 2)),
            "duration": round(end - st, 2),
            "score": sc,
            "reason": reason,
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

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "cachedir": str(CACHE_DIR / "yt-dlp"),
        }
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
            job["progress"] = 60
            job["message"] = "Sampling audio peaks (streaming only ~1 MB)..."
            sparse_scores = probe_sparse_audio_energy(audio_url, audio_headers, duration)

        highlights = detect_remote_highlights(duration, target_duration, heatmap, chapters, sparse_scores)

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
        job["message"] = f"Ready in fast stream mode! Found {len(highlights)} highlight(s) without downloading full movie."
        save_state()
    except Exception as exc:
        job["status"] = "error"
        job["message"] = f"Failed to fetch link: {exc}"
        save_state()


def download_range_slice_sync(url: str, start: float, end: float, out_prefix: Path) -> Path:
    import yt_dlp
    from yt_dlp.utils import download_range_func

    out_tmpl = str(out_prefix) + ".%(ext)s"
    opts = {
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
        "outtmpl": out_tmpl,
        "merge_output_format": "mp4",
        "download_ranges": download_range_func(None, [(max(0.0, start), max(start + 1.0, end))]),
        "force_keyframes_at_cuts": True,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "cachedir": str(CACHE_DIR / "yt-dlp"),
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    mp4 = Path(str(out_prefix) + ".mp4")
    if mp4.exists():
        return mp4
    matches = list(out_prefix.parent.glob(f"{out_prefix.name}.*"))
    if not matches:
        raise RuntimeError("Range download completed but slice file was missing.")
    return matches[0]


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

        ydl_opts = {
            "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
            "outtmpl": out_tmpl,
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "cachedir": str(CACHE_DIR / "yt-dlp"),
            "progress_hooks": [progress_hook],
        }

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
        highlights = detect_viral_highlights(file_path, meta, target_duration, heatmap)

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
        else:
            clip["progress"] = 10
            clip["message"] = f"Downloading only {int(round(duration))}s clip segment..."
            raw_prefix = CLIPS_DIR / f"{clip_id}_raw"
            temp_raw = download_range_slice_sync(job["source_url"], start, end, raw_prefix)
            src_path = temp_raw
            clip_start = 0.0

        caption_events: List[dict] = []
        if req.burn_captions and job.get("has_audio", True):
            clip["progress"] = 30
            clip["message"] = "Transcribing audio for viral captions..."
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
            "-filter_complex", vf,
            "-map", "[vout]",
        ]
        if job.get("has_audio", True):
            cmd.extend(["-map", "0:a?", "-c:a", "aac", "-b:a", "160k"])
        else:
            cmd.append("-an")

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
        for tmp in (temp_wav, temp_ass, temp_raw):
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


@app.get("/api/movie-clips/search")
async def movie_clips_search(q: str = Query(..., min_length=1)):
    """Search YouTube for movie scene clips by movie name using yt-dlp."""
    import yt_dlp

    def _search():
        queries = [
            f"{q} best scene movie clip",
            f"{q} movie scene HD",
        ]
        seen_ids = set()
        results = []

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "cachedir": str(CACHE_DIR / "yt-dlp"),
        }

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


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    uvicorn.run(app, host=host, port=port)
