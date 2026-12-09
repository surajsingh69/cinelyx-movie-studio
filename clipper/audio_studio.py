import asyncio
import base64
import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
SFX_DIR = BASE_DIR / "assets" / "sfx"
GEMINI_KEY_FILE = BASE_DIR / "gemini_key.txt"

GEMINI_LANG_NAMES = {
    "en": "English",
    "hi": "Hindi",
    "ur": "Urdu",
    "ta": "Tamil",
    "te": "Telugu",
    "es": "Spanish",
    "fr": "French",
}

EDGE_FALLBACK_MAP = {
    ("Charon", "en"): "en-US-ChristopherNeural",
    ("Kore", "en"): "en-US-JennyNeural",
    ("Charon", "hi"): "hi-IN-MadhurNeural",
    ("Kore", "hi"): "hi-IN-SwaraNeural",
}


def get_gemini_api_key() -> str:
    env_k = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_k:
        return env_k
    if GEMINI_KEY_FILE.exists():
        return GEMINI_KEY_FILE.read_text(encoding="utf-8").strip()
    return ""


def set_gemini_api_key(key: str):
    cleaned = (key or "").strip()
    if not cleaned:
        if GEMINI_KEY_FILE.exists():
            GEMINI_KEY_FILE.unlink()
        return False
    GEMINI_KEY_FILE.write_text(cleaned, encoding="utf-8")
    return True


def _clean_movie_title(title: str) -> str:
    clean = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", title or "").split("|")[0].split("-")[0].strip()
    return clean or "this movie"


def generate_commentary_script(
    title: str,
    viral_tag: str = "",
    reason: str = "",
    voice: str = "en-US-ChristopherNeural",
) -> str:
    """Create a short, punchy transformative voiceover commentary for the clip."""
    movie = _clean_movie_title(title)
    is_hindi = voice.lower().startswith("hi-") or voice.lower().endswith(":hi")

    if is_hindi:
        if "climax" in viral_tag.lower() or "surge" in viral_tag.lower():
            return (
                f"{movie} ke is scene ko dhyaan se dekho. "
                "Yahan jo tension build hoti hai, agle kuch seconds mein poori kahani palat jaati hai. "
                "End tak zaroor dekhna."
            )
        return (
            f"{movie} ka yeh moment sabse zyada replay kiya gaya hai. "
            "Dekho kaise ek chhoti si detail poora scene badal deti hai. "
            "Full movie ke liye bio mein link check karo."
        )

    if "climax" in viral_tag.lower() or "surge" in viral_tag.lower():
        return (
            f"Watch closely at what happens right here in {movie}. "
            "The tension builds quietly, and in just a few seconds everything changes. "
            "Pay attention to the reaction at the end."
        )
    if "dialogue" in viral_tag.lower() or "twist" in viral_tag.lower():
        return (
            f"This exchange in {movie} is one of the sharpest moments in the whole film. "
            "Listen to the subtle clue hidden right in the dialogue."
        )
    return (
        f"Most people completely miss this detail in {movie}. "
        "Watch how the pacing shifts right before the payoff, and check the link in bio for the full breakdown."
    )


def synthesize_gemini_tts_sync(text: str, voice_name: str, lang: str, out_wav: Path, api_key: str) -> Path:
    """Generate expressive commentary via Gemini 2.5 TTS (from SHAHG_Video_Studio) and convert 24kHz PCM -> 48kHz stereo WAV."""
    lang_label = GEMINI_LANG_NAMES.get(lang, "English")
    style = "energetic, engaging movie commentator, clear, medium-fast"
    prompt = (
        f"Read the text aloud in {lang_label}, as an {style}. "
        f"Read every word naturally with short dramatic pauses:\n{text.strip()}"
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}},
        },
    }

    last_err = None
    pcm_bytes = b""
    for model in ("gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"):
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for part in data["candidates"][0]["content"]["parts"]:
                if part.get("inlineData") and part["inlineData"].get("data"):
                    pcm_bytes = base64.b64decode(part["inlineData"]["data"])
                    break
            if pcm_bytes:
                break
        except Exception as exc:
            last_err = exc
            continue

    if not pcm_bytes:
        raise RuntimeError(f"Gemini TTS failed: {last_err}")

    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0",
            "-af", "silenceremove=start_periods=1:start_threshold=-45dB",
            "-ar", "48000", "-ac", "2",
            str(out_wav),
        ],
        input=pcm_bytes,
        check=True,
        timeout=30,
    )
    return out_wav


def synthesize_commentary_sync(text: str, voice: str, out_path: Path) -> Path:
    """Synthesize neural TTS commentary via Gemini 2.5 TTS (with automatic edge-tts fallback)."""
    if voice.startswith("gemini:"):
        parts = voice.split(":")
        g_voice = parts[1] if len(parts) > 1 else "Charon"
        g_lang = parts[2] if len(parts) > 2 else "en"
        key = get_gemini_api_key()
        if key:
            try:
                return synthesize_gemini_tts_sync(text, g_voice, g_lang, out_path, key)
            except Exception:
                pass
        voice = EDGE_FALLBACK_MAP.get((g_voice, g_lang), "en-US-ChristopherNeural")

    import edge_tts

    async def _run():
        comm = edge_tts.Communicate(text.strip(), voice, rate="+6%")
        await comm.save(str(out_path))

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_run())
        loop.close()
    except Exception:
        asyncio.run(_run())

    if not out_path.exists() or out_path.stat().st_size < 500:
        raise RuntimeError("Commentary TTS generation produced an empty file.")
    return out_path


def build_pro_audio_mix(
    src_path: Path,
    clip_start: float,
    duration: float,
    out_wav: Path,
    has_movie_audio: bool = True,
    enable_commentary: bool = False,
    commentary_text: str = "",
    commentary_voice: str = "en-US-ChristopherNeural",
    title: str = "",
    viral_tag: str = "",
    add_sfx: bool = True,
    pro_audio_norm: bool = True,
    temp_dir: Optional[Path] = None,
) -> Path:
    """
    Build a broadcast-grade (-14 LUFS) audio mix inspired by SHAHG_Video_Studio/engine/mix.py:
    - Extracts movie clip audio at 48kHz stereo
    - Generates optional AI voiceover commentary and smoothly ducks movie audio underneath it
    - Mixes subtle intro impact SFX
    - Normalizes final output with loudnorm=I=-14:TP=-1.5:LRA=11
    """
    work_dir = temp_dir or out_wav.parent
    vo_audio = work_dir / f"{out_wav.stem}_vo.wav"
    impact_sfx = SFX_DIR / "impact.mp3"
    use_sfx = add_sfx and impact_sfx.exists()
    use_vo = False

    if enable_commentary:
        script = (commentary_text or "").strip() or generate_commentary_script(title, viral_tag, "", commentary_voice)
        synthesize_commentary_sync(script, commentary_voice, vo_audio)
        use_vo = vo_audio.exists() and vo_audio.stat().st_size > 500

    try:
        inputs = []
        filter_parts = []
        idx = 0

        # Input 0: movie audio (or silence if video has no audio stream)
        if has_movie_audio:
            inputs.extend(["-ss", f"{clip_start:.3f}", "-t", f"{duration:.3f}", "-i", str(src_path)])
            movie_idx = idx
            idx += 1
            filter_parts.append(
                f"[{movie_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,apad=whole_dur={duration:.3f},atrim=0:{duration:.3f}[mov]"
            )
        else:
            inputs.extend(["-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=r=48000:cl=stereo"])
            movie_idx = idx
            idx += 1
            filter_parts.append(f"[{movie_idx}:a]atrim=0:{duration:.3f}[mov]")

        mix_labels = []

        if use_vo:
            inputs.extend(["-i", str(vo_audio)])
            vo_idx = idx
            idx += 1
            # Delay voiceover 0.35s so intro impact breathes, pad to full clip duration
            filter_parts.append(
                f"[{vo_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,adelay=350|350,apad=whole_dur={duration:.3f},atrim=0:{duration:.3f},asplit=2[vo_sc][vo_mix]"
            )
            # Smoothly duck movie audio under commentary voice (SHAHG-style ducking)
            filter_parts.append(
                "[mov][vo_sc]sidechaincompress=threshold=0.02:ratio=6:attack=80:release=450:makeup=1,volume=0.85[mov_ducked]"
            )
            mix_labels.extend(["[mov_ducked]", "[vo_mix]"])
        else:
            mix_labels.append("[mov]")

        if use_sfx:
            inputs.extend(["-i", str(impact_sfx)])
            sfx_idx = idx
            idx += 1
            filter_parts.append(
                f"[{sfx_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.35,apad=whole_dur={duration:.3f},atrim=0:{duration:.3f}[sfx]"
            )
            mix_labels.append("[sfx]")

        if len(mix_labels) > 1:
            filter_parts.append(
                f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:normalize=0[pre_norm]"
            )
            last_lbl = "[pre_norm]"
        else:
            last_lbl = mix_labels[0]

        if pro_audio_norm:
            filter_parts.append(f"{last_lbl}loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
        else:
            filter_parts.append(f"{last_lbl}anull[aout]")

        cmd = [
            "ffmpeg", "-y", "-v", "error",
            *inputs,
            "-filter_complex", ";".join(filter_parts),
            "-map", "[aout]",
            "-ar", "48000", "-ac", "2",
            str(out_wav),
        ]
        subprocess.run(cmd, check=True, timeout=120)
        return out_wav
    finally:
        if vo_audio.exists():
            try:
                vo_audio.unlink()
            except Exception:
                pass
