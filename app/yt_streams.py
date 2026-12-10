"""
YouTube multi-quality direct stream extractor for Itachi Universe backend.

Extracts progressive (combined video+audio), DASH video-only (144p..4K), and
best audio-only direct stream URLs along with their exact GoogleVideo `expire`
timestamp, plus thread-safe caching, forced refresh, and multi-client fallback
tuned for cloud/Render servers (avoids "Requested format is not available").
"""

from __future__ import annotations

import base64
import logging
import os
import re
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

DEFAULT_EXPIRY_SECONDS = 6 * 3600  # YouTube direct URLs typically expire in ~6h
CACHE_REFRESH_BUFFER_SECONDS = 90  # Treat cached URLs as stale 90s before expiry

_cache_lock = threading.Lock()
_stream_cache: dict[str, dict[str, Any]] = {}
_cookie_file_lock = threading.Lock()
_resolved_cookie_path: str | None = None


def _resolve_cookie_file() -> str | None:
    """Resolve optional YouTube cookies file from env or local cookies.txt."""
    global _resolved_cookie_path
    with _cookie_file_lock:
        if _resolved_cookie_path and os.path.isfile(_resolved_cookie_path) and os.path.getsize(_resolved_cookie_path) > 0:
            return _resolved_cookie_path

        b64 = os.environ.get("YT_COOKIES_B64", "").strip()
        raw = os.environ.get("YT_COOKIES_TXT", "").strip()
        if b64 or raw:
            try:
                content = base64.b64decode(b64).decode("utf-8", "ignore") if b64 else raw
                if content.strip():
                    path = os.path.join(tempfile.gettempdir(), "itachi_yt_cookies.txt")
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(content)
                    _resolved_cookie_path = path
                    return path
            except Exception as exc:
                logger.warning("Failed to decode YT cookies env: %s", exc)

        for candidate in (
            os.environ.get("YT_COOKIES_PATH", "").strip(),
            os.path.join(os.getcwd(), "cookies.txt"),
            os.path.join(os.path.dirname(os.path.dirname(__file__)), "cookies.txt"),
        ):
            if candidate and os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                _resolved_cookie_path = candidate
                return candidate
        return None


def format_size(num_bytes: int | float | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    units = ("B", "KB", "MB", "GB")
    size = float(num_bytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return ""


def extract_expire_timestamp(url: str) -> int | None:
    """Extract Unix expiry timestamp from a YouTube/GoogleVideo stream URL."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        if "expire" in qs and qs["expire"]:
            return int(qs["expire"][0])
        m = re.search(r"/expire/(\d+)", parsed.path)
        if m:
            return int(m.group(1))
    except Exception:
        return None
    return None


def _has_playable_video(info: dict[str, Any] | None) -> bool:
    """Return True only if extracted metadata contains at least one real playable video stream."""
    if not info:
        return False
    for fmt in info.get("formats") or []:
        url = fmt.get("url")
        if not url:
            continue
        protocol = fmt.get("protocol") or ""
        if protocol not in ("https", "http", "m3u8_native", "m3u8"):
            continue
        vcodec = fmt.get("vcodec") or "none"
        ext = (fmt.get("ext") or "").lower()
        if vcodec != "none" and ext != "mhtml":
            return True
    return bool(info.get("url"))


def _run_yt_dlp(youtube_url: str) -> dict[str, Any]:
    import yt_dlp

    cookie_path = _resolve_cookie_file()

    def _build_opts(
        clients: list[str] | None = None,
        use_cookies: bool = False,
        with_js: bool = False,
    ) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": False,
            # Never fail with "Requested format is not available" during format listing:
            "ignore_no_formats_error": True,
            "check_formats": False,
            "socket_timeout": 20,
            "retries": 2,
        }
        if with_js:
            opts["js_runtimes"] = {"node": {}, "deno": {}}
            opts["remote_components"] = ["ejs:github"]
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        if use_cookies and cookie_path:
            opts["cookiefile"] = cookie_path
        return opts

    attempts: list[tuple[str, list[str] | None, bool, bool]] = []
    if cookie_path:
        attempts.extend([
            ("tv+web+mweb (cookies)", ["tv", "web", "mweb"], True, False),
            ("tv_embedded+web (cookies+js)", ["tv_embedded", "web"], True, True),
            ("default (cookies)", None, True, False),
        ])
    # Cloud-friendly clients that do not require JS challenges or PO tokens:
    attempts.extend([
        ("android_vr", ["android_vr"], False, False),
        ("tv_embedded+android_vr", ["tv_embedded", "android_vr"], False, False),
        ("ios", ["ios"], False, False),
        ("mweb+web", ["mweb", "web"], False, False),
        ("default (no cookies)", None, False, False),
    ])

    last_err: Exception | None = None
    best_fallback: dict[str, Any] | None = None

    for label, clients, use_cookies, with_js in attempts:
        try:
            with yt_dlp.YoutubeDL(_build_opts(clients=clients, use_cookies=use_cookies, with_js=with_js)) as ydl:
                info = ydl.extract_info(youtube_url, download=False)
                if _has_playable_video(info):
                    return info
                if info and (info.get("formats") or info.get("url")) and best_fallback is None:
                    best_fallback = info
        except Exception as exc:
            last_err = exc
            logger.warning("yt-dlp attempt [%s] failed: %s", label, exc)

    if best_fallback is not None:
        return best_fallback

    raise RuntimeError(f"Could not extract YouTube streams: {last_err or 'No playable formats found'}")


def _extract_sync(youtube_url: str, video_id: str) -> dict[str, Any]:
    info = _run_yt_dlp(youtube_url)
    formats = info.get("formats") or []
    title = info.get("title") or "YouTube Video"
    duration = int(info.get("duration") or 0)
    thumbnail = info.get("thumbnail") or ""

    combined_by_height: dict[int, tuple[tuple, dict[str, Any]]] = {}
    video_by_height: dict[int, tuple[tuple, dict[str, Any]]] = {}
    audio_by_ext: dict[str, tuple[tuple, dict[str, Any]]] = {}

    for fmt in formats:
        url = fmt.get("url")
        if not url:
            continue
        protocol = fmt.get("protocol") or ""
        if protocol not in ("https", "http", "m3u8_native", "m3u8"):
            continue

        vcodec = fmt.get("vcodec") or "none"
        acodec = fmt.get("acodec") or "none"
        ext = (fmt.get("ext") or "").lower()
        if ext == "mhtml":
            continue
        height = int(fmt.get("height") or 0)
        fps = int(fmt.get("fps") or 0)
        tbr = float(fmt.get("tbr") or 0)
        abr = float(fmt.get("abr") or 0)
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        is_https = 1 if protocol in ("https", "http") else 0
        is_mp4 = 1 if ext == "mp4" else 0
        is_avc = 1 if "avc" in vcodec.lower() or "h264" in vcodec.lower() else 0

        if vcodec != "none" and acodec != "none":
            score = (is_https, is_mp4, is_avc, tbr)
            key = height or 0
            if key not in combined_by_height or score > combined_by_height[key][0]:
                combined_by_height[key] = (
                    score,
                    {
                        "key": f"combined_{key}",
                        "kind": "combined",
                        "height": key,
                        "fps": fps,
                        "ext": ext or "mp4",
                        "size": format_size(size),
                        "size_bytes": int(size or 0),
                        "label": f"{key}p" if key else "Default",
                        "url": url,
                    },
                )
        elif vcodec != "none" and acodec == "none" and height > 0:
            # Prefer HTTPS MP4 (H.264/AVC) for smoothest hardware decoding in ExoPlayer
            score = (is_https, is_mp4, is_avc, fps, tbr)
            if height not in video_by_height or score > video_by_height[height][0]:
                video_by_height[height] = (
                    score,
                    {
                        "key": f"video_{height}",
                        "kind": "video",
                        "height": height,
                        "fps": fps,
                        "ext": ext or "mp4",
                        "size": format_size(size),
                        "size_bytes": int(size or 0),
                        "label": f"{height}p",
                        "url": url,
                    },
                )
        elif vcodec == "none" and acodec != "none":
            bucket = "m4a" if ext in ("m4a", "mp4") else "webm"
            score = (is_https, abr, tbr)
            if bucket not in audio_by_ext or score > audio_by_ext[bucket][0]:
                audio_by_ext[bucket] = (
                    score,
                    {
                        "key": f"audio_{bucket}",
                        "kind": "audio",
                        "height": 0,
                        "fps": 0,
                        "ext": ext or bucket,
                        "abr": int(abr),
                        "size": format_size(size),
                        "size_bytes": int(size or 0),
                        "label": f"Audio ({bucket.upper()})",
                        "url": url,
                    },
                )

    best_audio = None
    if "m4a" in audio_by_ext:
        best_audio = audio_by_ext["m4a"][1]
    elif "webm" in audio_by_ext:
        best_audio = audio_by_ext["webm"][1]
    best_audio_url = best_audio["url"] if best_audio else ""

    # Combine heights cleanly: prefer combined progressive when available at that height,
    # otherwise use DASH video-only (which ExoPlayer merges with best_audio_url).
    all_heights = sorted(set(combined_by_height.keys()) | set(video_by_height.keys()), reverse=True)
    streams: list[dict[str, Any]] = []
    for h in all_heights:
        if h in combined_by_height:
            item = dict(combined_by_height[h][1])
            streams.append(item)
        elif h in video_by_height and best_audio_url:
            item = dict(video_by_height[h][1])
            streams.append(item)

    # Fallback if yt-dlp returned only a top-level direct URL
    if not streams and info.get("url"):
        streams.append(
            {
                "key": "direct_0",
                "kind": "combined",
                "height": int(info.get("height") or 0),
                "fps": int(info.get("fps") or 0),
                "ext": (info.get("ext") or "mp4").lower(),
                "size": "",
                "size_bytes": 0,
                "label": f"{info.get('height')}p" if info.get("height") else "Default",
                "url": info["url"],
            }
        )

    # Pick best progressive/combined URL for one-tap offline downloads
    download_url = ""
    for h in sorted(combined_by_height.keys(), reverse=True):
        candidate = combined_by_height[h][1]["url"]
        if ".m3u8" not in candidate.lower():
            download_url = candidate
            break
    if not download_url:
        for s in streams:
            if ".m3u8" not in s["url"].lower():
                download_url = s["url"]
                break

    # Earliest expire timestamp across all returned URLs
    now = int(time.time())
    expires = [
        ts
        for ts in (
            [extract_expire_timestamp(s["url"]) for s in streams]
            + [extract_expire_timestamp(best_audio_url)]
        )
        if ts and ts > now
    ]
    expires_at = min(expires) if expires else now + DEFAULT_EXPIRY_SECONDS

    return {
        "kind": "youtube_streams",
        "video_id": video_id,
        "title": title,
        "duration": duration,
        "thumbnail": thumbnail,
        "expires_at": expires_at,
        "expires_at_ms": expires_at * 1000,
        "audio_url": best_audio_url,
        "audio": best_audio,
        "download_url": download_url,
        "streams": streams,
    }


def get_youtube_streams(youtube_url: str, video_id: str, force_refresh: bool = False) -> dict[str, Any]:
    """Return cached or freshly extracted multi-quality YouTube streams."""
    now = time.time()
    if not force_refresh:
        with _cache_lock:
            cached = _stream_cache.get(video_id)
            if cached and cached.get("expires_at", 0) > now + CACHE_REFRESH_BUFFER_SECONDS:
                return cached

    fresh = _extract_sync(youtube_url, video_id)
    with _cache_lock:
        _stream_cache[video_id] = fresh
    return fresh
