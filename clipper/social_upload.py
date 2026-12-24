import base64
import hashlib
import json
import math
import os
import secrets
import time
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlencode

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "social_config.json"

# In-memory PKCE / OAuth CSRF state store
OAUTH_STATES: Dict[str, dict] = {}

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


def _default_config() -> dict:
    yt_refresh = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    tt_refresh = os.environ.get("TIKTOK_REFRESH_TOKEN", "").strip()
    return {
        "youtube": {
            "client_id": os.environ.get("GOOGLE_CLIENT_ID", ""),
            "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""),
            "tokens": (
                {"refresh_token": yt_refresh, "access_token": "", "expires_at": 0}
                if yt_refresh
                else None
            ),
            "channel_title": "",
        },
        "tiktok": {
            "client_key": os.environ.get("TIKTOK_CLIENT_KEY", ""),
            "client_secret": os.environ.get("TIKTOK_CLIENT_SECRET", ""),
            "tokens": (
                {"refresh_token": tt_refresh, "access_token": "", "expires_at": 0}
                if tt_refresh
                else None
            ),
            "display_name": "",
            "scopes": [],
        },
    }


def load_social_config() -> dict:
    cfg = _default_config()
    env_json = os.environ.get("SOCIAL_CONFIG_JSON", "").strip()
    if env_json:
        try:
            saved = json.loads(env_json)
            for plat in ("youtube", "tiktok"):
                if plat in saved and isinstance(saved[plat], dict):
                    for k, v in saved[plat].items():
                        if v is not None and v != "":
                            cfg[plat][k] = v
        except Exception:
            pass
    if CONFIG_FILE.exists():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            for plat in ("youtube", "tiktok"):
                if plat in saved and isinstance(saved[plat], dict):
                    for k, v in saved[plat].items():
                        if v is not None and v != "":
                            cfg[plat][k] = v
        except Exception:
            pass
    return cfg


def save_social_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def get_public_status() -> dict:
    cfg = load_social_config()
    yt = cfg["youtube"]
    tt = cfg["tiktok"]
    return {
        "youtube": {
            "configured": bool(yt.get("client_id") and yt.get("client_secret")),
            "connected": bool(yt.get("tokens") and yt["tokens"].get("access_token")),
            "channel_title": yt.get("channel_title", ""),
        },
        "tiktok": {
            "configured": bool(tt.get("client_key") and tt.get("client_secret")),
            "connected": bool(tt.get("tokens") and tt["tokens"].get("access_token")),
            "display_name": tt.get("display_name", ""),
            "scopes": tt.get("scopes", []),
        },
    }


def update_credentials(
    google_client_id: str = "",
    google_client_secret: str = "",
    tiktok_client_key: str = "",
    tiktok_client_secret: str = "",
):
    cfg = load_social_config()
    if google_client_id.strip():
        cfg["youtube"]["client_id"] = google_client_id.strip()
    if google_client_secret.strip():
        cfg["youtube"]["client_secret"] = google_client_secret.strip()
    if tiktok_client_key.strip():
        cfg["tiktok"]["client_key"] = tiktok_client_key.strip()
    if tiktok_client_secret.strip():
        cfg["tiktok"]["client_secret"] = tiktok_client_secret.strip()
    save_social_config(cfg)


def disconnect_platform(platform: str):
    cfg = load_social_config()
    if platform == "youtube":
        cfg["youtube"]["tokens"] = None
        cfg["youtube"]["channel_title"] = ""
    elif platform == "tiktok":
        cfg["tiktok"]["tokens"] = None
        cfg["tiktok"]["display_name"] = ""
        cfg["tiktok"]["scopes"] = []
    save_social_config(cfg)


# =================== YOUTUBE OAUTH & UPLOAD ===================

def build_youtube_auth_url(redirect_uri: str) -> str:
    cfg = load_social_config()["youtube"]
    if not cfg.get("client_id") or not cfg.get("client_secret"):
        raise ValueError("Set Google Client ID and Client Secret first.")

    state = secrets.token_urlsafe(24)
    OAUTH_STATES[state] = {"platform": "youtube", "redirect_uri": redirect_uri, "ts": time.time()}

    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(YOUTUBE_SCOPES),
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent",
        "state": state,
    }
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)


def handle_youtube_callback(code: str, state: str) -> str:
    st = OAUTH_STATES.pop(state, None)
    if not st or st.get("platform") != "youtube":
        raise ValueError("Invalid or expired YouTube OAuth state.")

    cfg = load_social_config()
    yt = cfg["youtube"]
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": code,
            "client_id": yt["client_id"],
            "client_secret": yt["client_secret"],
            "redirect_uri": st["redirect_uri"],
            "grant_type": "authorization_code",
        },
        timeout=15,
    )
    tok = resp.json()
    if "access_token" not in tok:
        raise ValueError(tok.get("error_description") or tok.get("error") or "Google token exchange failed.")

    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    if not tok.get("refresh_token") and yt.get("tokens", {}).get("refresh_token"):
        tok["refresh_token"] = yt["tokens"]["refresh_token"]
    yt["tokens"] = tok

    # Fetch connected channel name
    ch_title = "Connected YouTube Channel"
    try:
        ch_resp = requests.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {tok['access_token']}"},
            timeout=10,
        )
        items = ch_resp.json().get("items", [])
        if items:
            ch_title = items[0]["snippet"]["title"]
    except Exception:
        pass
    yt["channel_title"] = ch_title
    save_social_config(cfg)
    return ch_title


def _get_valid_youtube_token() -> str:
    cfg = load_social_config()
    yt = cfg["youtube"]
    tokens = yt.get("tokens")
    if not tokens or (not tokens.get("access_token") and not tokens.get("refresh_token")):
        raise ValueError("YouTube account is not connected.")

    if not tokens.get("access_token") or time.time() >= float(tokens.get("expires_at", 0)):
        refresh = tokens.get("refresh_token")
        if not refresh:
            raise ValueError("YouTube token expired. Reconnect YouTube account.")
        resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": yt["client_id"],
                "client_secret": yt["client_secret"],
                "refresh_token": refresh,
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        new_tok = resp.json()
        if "access_token" not in new_tok:
            raise ValueError(new_tok.get("error_description") or "Failed to refresh YouTube token.")
        tokens["access_token"] = new_tok["access_token"]
        tokens["expires_at"] = time.time() + int(new_tok.get("expires_in", 3600)) - 60
        yt["tokens"] = tokens
        save_social_config(cfg)

    return tokens["access_token"]


def upload_to_youtube(
    file_path: Path,
    title: str,
    description: str = "",
    tags: Optional[List[str]] = None,
    privacy_status: str = "private",
) -> dict:
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    access_token = _get_valid_youtube_token()
    cfg = load_social_config()["youtube"]
    creds = Credentials(
        token=access_token,
        refresh_token=cfg["tokens"].get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
    )

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    clean_privacy = privacy_status if privacy_status in ("private", "unlisted", "public") else "private"

    body = {
        "snippet": {
            "title": (title or "Clipped Short")[:100],
            "description": description or "",
            "tags": tags or [],
            "categoryId": "24",  # Entertainment
        },
        "status": {
            "privacyStatus": clean_privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(file_path), mimetype="video/mp4", chunksize=4 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _, response = request.next_chunk()

    video_id = response["id"]
    actual_privacy = response.get("status", {}).get("privacyStatus", clean_privacy)
    return {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "privacy_status": actual_privacy,
    }


# =================== TIKTOK OAUTH & UPLOAD ===================

def _make_pkce():
    verifier = base64.urlsafe_b64encode(os.urandom(48)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def build_tiktok_auth_url(redirect_uri: str, include_direct_publish: bool = False) -> str:
    cfg = load_social_config()["tiktok"]
    if not cfg.get("client_key") or not cfg.get("client_secret"):
        raise ValueError("Set TikTok Client Key and Client Secret first.")

    state = secrets.token_urlsafe(24)
    verifier, challenge = _make_pkce()
    scopes = ["user.info.basic", "video.upload"]
    if include_direct_publish:
        scopes.append("video.publish")

    OAUTH_STATES[state] = {
        "platform": "tiktok",
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "scopes": scopes,
        "ts": time.time(),
    }

    params = {
        "client_key": cfg["client_key"],
        "scope": ",".join(scopes),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return "https://www.tiktok.com/v2/auth/authorize/?" + urlencode(params)


def handle_tiktok_callback(code: str, state: str) -> str:
    st = OAUTH_STATES.pop(state, None)
    if not st or st.get("platform") != "tiktok":
        raise ValueError("Invalid or expired TikTok OAuth state.")

    cfg = load_social_config()
    tt = cfg["tiktok"]
    resp = requests.post(
        "https://open.tiktokapis.com/v2/oauth/token/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": tt["client_key"],
            "client_secret": tt["client_secret"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": st["redirect_uri"],
            "code_verifier": st["code_verifier"],
        },
        timeout=15,
    )
    tok = resp.json()
    if "access_token" not in tok:
        raise ValueError(tok.get("error_description") or tok.get("error") or "TikTok token exchange failed.")

    tok["expires_at"] = time.time() + int(tok.get("expires_in", 86400)) - 60
    tt["tokens"] = tok
    tt["scopes"] = [s.strip() for s in (tok.get("scope") or ",".join(st["scopes"])).split(",") if s.strip()]

    display_name = "Connected TikTok Account"
    try:
        u_resp = requests.get(
            "https://open.tiktokapis.com/v2/user/info/",
            params={"fields": "display_name"},
            headers={"Authorization": f"Bearer {tok['access_token']}"},
            timeout=10,
        )
        u_data = u_resp.json().get("data", {}).get("user", {})
        if u_data.get("display_name"):
            display_name = u_data["display_name"]
    except Exception:
        pass

    tt["display_name"] = display_name
    save_social_config(cfg)
    return display_name


def _get_valid_tiktok_token() -> str:
    cfg = load_social_config()
    tt = cfg["tiktok"]
    tokens = tt.get("tokens")
    if not tokens or (not tokens.get("access_token") and not tokens.get("refresh_token")):
        raise ValueError("TikTok account is not connected.")

    if not tokens.get("access_token") or time.time() >= float(tokens.get("expires_at", 0)):
        refresh = tokens.get("refresh_token")
        if not refresh:
            raise ValueError("TikTok token expired. Reconnect TikTok account.")
        resp = requests.post(
            "https://open.tiktokapis.com/v2/oauth/token/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_key": tt["client_key"],
                "client_secret": tt["client_secret"],
                "grant_type": "refresh_token",
                "refresh_token": refresh,
            },
            timeout=15,
        )
        new_tok = resp.json()
        if "access_token" not in new_tok:
            raise ValueError(new_tok.get("error_description") or "Failed to refresh TikTok token.")
        new_tok["expires_at"] = time.time() + int(new_tok.get("expires_in", 86400)) - 60
        tt["tokens"] = new_tok
        save_social_config(cfg)

    return tt["tokens"]["access_token"]


def upload_to_tiktok(
    file_path: Path,
    title: str = "",
    mode: str = "draft",  # "draft" (video.upload inbox) | "direct" (video.publish)
    privacy_level: str = "SELF_ONLY",
) -> dict:
    access_token = _get_valid_tiktok_token()
    video_size = file_path.stat().st_size

    # TikTok FILE_UPLOAD allows single chunk up to 64 MB; otherwise 10 MB chunks
    max_single = 64 * 1024 * 1024
    if video_size <= max_single:
        chunk_size = video_size
        total_chunks = 1
    else:
        chunk_size = 10 * 1024 * 1024
        total_chunks = math.ceil(video_size / chunk_size)

    source_info = {
        "source": "FILE_UPLOAD",
        "video_size": video_size,
        "chunk_size": chunk_size,
        "total_chunk_count": total_chunks,
    }

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
    }

    if mode == "direct":
        init_url = "https://open.tiktokapis.com/v2/post/publish/video/init/"
        payload = {
            "post_info": {
                "title": (title or "")[:2200],
                "privacy_level": privacy_level or "SELF_ONLY",
                "disable_duet": False,
                "disable_comment": False,
                "disable_stitch": False,
            },
            "source_info": source_info,
        }
    else:
        init_url = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
        payload = {"source_info": source_info}

    init_resp = requests.post(init_url, headers=headers, json=payload, timeout=20).json()
    err = init_resp.get("error", {})
    if err.get("code") and err.get("code") != "ok":
        raise ValueError(f"TikTok init error ({err.get('code')}): {err.get('message')}")

    data = init_resp.get("data", {})
    upload_url = data.get("upload_url")
    publish_id = data.get("publish_id")
    if not upload_url or not publish_id:
        raise ValueError("TikTok did not return upload_url/publish_id.")

    with open(file_path, "rb") as f:
        for idx in range(total_chunks):
            start = idx * chunk_size
            chunk = f.read(chunk_size)
            end = start + len(chunk) - 1
            put_headers = {
                "Content-Range": f"bytes {start}-{end}/{video_size}",
                "Content-Type": "video/mp4",
            }
            put_resp = requests.put(upload_url, headers=put_headers, data=chunk, timeout=120)
            if put_resp.status_code not in (200, 201, 204, 206):
                raise ValueError(f"TikTok chunk upload failed: HTTP {put_resp.status_code} {put_resp.text[:200]}")

    # Poll publish status briefly
    final_status = "PROCESSING_UPLOAD"
    for _ in range(5):
        time.sleep(2)
        st_resp = requests.post(
            "https://open.tiktokapis.com/v2/post/publish/status/fetch/",
            headers=headers,
            json={"publish_id": publish_id},
            timeout=15,
        ).json()
        st_data = st_resp.get("data", {})
        final_status = st_data.get("status", final_status)
        if final_status in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX", "FAILED"):
            if final_status == "FAILED":
                raise ValueError(st_data.get("fail_reason") or "TikTok processing failed.")
            break

    return {
        "publish_id": publish_id,
        "status": final_status,
        "mode": mode,
    }


# =================== ANALYTICS FOR SELF-LEARNING BOT ===================

def fetch_youtube_video_stats(video_ids: List[str]) -> Dict[str, dict]:
    """Fetch real views/likes/comments for up to 50 YouTube videos per call."""
    clean_ids = [vid.strip() for vid in video_ids if vid and vid.strip()]
    if not clean_ids:
        return {}
    try:
        access_token = _get_valid_youtube_token()
    except Exception:
        return {}

    results: Dict[str, dict] = {}
    for i in range(0, len(clean_ids), 50):
        batch = clean_ids[i : i + 50]
        try:
            resp = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "statistics", "id": ",".join(batch)},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=15,
            )
            data = resp.json()
            for item in data.get("items", []):
                vid = item.get("id", "")
                st = item.get("statistics", {})
                if vid:
                    views = int(st.get("viewCount", 0) or 0)
                    likes = int(st.get("likeCount", 0) or 0)
                    comments = int(st.get("commentCount", 0) or 0)
                    results[vid] = {
                        "views": views,
                        "likes": likes,
                        "comments": comments,
                        "engagement_rate": round(((likes + comments * 2) / max(views, 1)) * 100, 2),
                    }
        except Exception:
            continue
    return results


def fetch_tiktok_video_stats(video_ids: List[str]) -> Dict[str, dict]:
    """Fetch TikTok stats when the connected token has video.list scope."""
    clean_ids = [vid.strip() for vid in video_ids if vid and vid.strip()]
    if not clean_ids:
        return {}
    try:
        access_token = _get_valid_tiktok_token()
    except Exception:
        return {}

    results: Dict[str, dict] = {}
    for i in range(0, len(clean_ids), 20):
        batch = clean_ids[i : i + 20]
        try:
            resp = requests.post(
                "https://open.tiktokapis.com/v2/video/query/",
                params={"fields": "id,view_count,like_count,comment_count,share_count"},
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json={"filters": {"video_ids": batch}},
                timeout=15,
            )
            data = resp.json()
            for v in data.get("data", {}).get("videos", []) or []:
                vid = str(v.get("id", ""))
                if not vid:
                    continue
                views = int(v.get("view_count", 0) or 0)
                likes = int(v.get("like_count", 0) or 0)
                comments = int(v.get("comment_count", 0) or 0)
                shares = int(v.get("share_count", 0) or 0)
                results[vid] = {
                    "views": views,
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "engagement_rate": round(((likes + comments * 2 + shares * 3) / max(views, 1)) * 100, 2),
                }
        except Exception:
            continue
    return results
