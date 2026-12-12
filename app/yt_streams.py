"""
YouTube multi-quality direct stream extractor + proactive background pre-warmer
for Itachi Universe backend.

How it works:
1. Shared 2-level cache (RAM + DB table `lecture_stream_cache`) so ALL users
   receive the exact same pre-extracted multi-quality stream URLs instantly
   (<20ms) with zero extraction delay on Play.
2. A background daemon worker scans all YouTube lectures in the database on
   startup and every 60 seconds, automatically pre-extracting missing streams
   and refreshing any stream 5 minutes before its GoogleVideo URL expires.
3. Per-video locking ensures that even on a cold cache, concurrent users for
   the same lecture trigger only one yt-dlp extraction.
"""

from __future__ import annotations

import base64
import json
import gc
import logging
import os
import re
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

DEFAULT_EXPIRY_SECONDS = 6 * 3600       # YouTube direct URLs typically expire in ~6h
CACHE_REFRESH_BUFFER_SECONDS = 30       # Treat cached URLs as stale 30s before expiry
PROACTIVE_REFRESH_BUFFER_SECONDS = 60   # Auto-revoke & refresh exact 60s before expiry
WORKER_IDLE_FALLBACK_SECONDS = 3600     # Sleep 1h if no YouTube lectures exist yet
WORKER_DELAY_BETWEEN_VIDEOS = 1.5       # Gentle pacing to avoid YouTube rate limits

_cache_lock = threading.Lock()
_stream_cache: dict[str, dict[str, Any]] = {}
_video_locks_guard = threading.Lock()
_video_locks: dict[str, threading.Lock] = {}

_cookie_file_lock = threading.Lock()
_resolved_cookie_path: str | None = None

_worker_stop = threading.Event()
_worker_wake = threading.Event()
_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()
_priority_queue: list[tuple[str, str]] = []  # [(video_id, youtube_url), ...]
_priority_lock = threading.Lock()

_YT_ID_RE = re.compile(r"(?:youtu\.be/|[?&]v=|/embed/|/shorts/|/live/)([A-Za-z0-9_-]{11})")


def youtube_id(url: str | None) -> str | None:
    m = _YT_ID_RE.search(url or "")
    return m.group(1) if m else None


def _get_video_lock(video_id: str) -> threading.Lock:
    with _video_locks_guard:
        lk = _video_locks.get(video_id)
        if lk is None:
            lk = threading.Lock()
            _video_locks[video_id] = lk
        return lk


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

        # Check PostgreSQL Setting("yt_cookies_txt") uploaded via Telegram Stream Bot
        try:
            from .db import SessionLocal, Setting
            with SessionLocal() as db:
                row = db.get(Setting, "yt_cookies_txt")
                if row and (row.value or "").strip():
                    path = os.path.join(tempfile.gettempdir(), "itachi_yt_cookies.txt")
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(row.value)
                    _resolved_cookie_path = path
                    return path
        except Exception as exc:
            logger.debug("DB cookies lookup skipped: %s", exc)

        for candidate in (
            os.environ.get("YT_COOKIES_PATH", "").strip(),
            os.path.join(os.getcwd(), "cookies.txt"),
            os.path.join(os.path.dirname(os.path.dirname(__file__)), "cookies.txt"),
        ):
            if candidate and os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                _resolved_cookie_path = candidate
                return candidate
        return None


def save_cookies_text(content: str) -> int:
    """Persist Netscape cookies.txt in PostgreSQL DB & temp file for immediate yt-dlp use."""
    global _resolved_cookie_path
    cleaned = (content or "").strip()
    if not cleaned:
        raise ValueError("Empty cookies file.")
    from .db import SessionLocal, Setting

    with SessionLocal() as db:
        row = db.get(Setting, "yt_cookies_txt")
        if row is None:
            db.add(Setting(key="yt_cookies_txt", value=cleaned))
        else:
            row.value = cleaned
        db.commit()

    path = os.path.join(tempfile.gettempdir(), "itachi_yt_cookies.txt")
    with _cookie_file_lock:
        with open(path, "w", encoding="utf-8") as f:
            f.write(cleaned)
        _resolved_cookie_path = path
    lines = sum(1 for ln in cleaned.splitlines() if ln.strip() and not ln.startswith("#"))
    logger.info("Saved %d YouTube cookie entries to DB.", lines)
    return lines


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


def _resolve_js_runtimes() -> dict[str, dict[str, str]]:
    """Locate Deno (including the PyPI `deno` wheel) and/or Node for yt-dlp-ejs."""
    import shutil

    runtimes: dict[str, dict[str, str]] = {}
    deno_path = None
    try:
        import deno  # type: ignore
        deno_path = deno.find_deno_bin()
    except Exception:
        deno_path = shutil.which("deno")
    if deno_path:
        runtimes["deno"] = {"path": str(deno_path)}
    else:
        runtimes["deno"] = {}

    node_path = shutil.which("node")
    if node_path:
        runtimes["node"] = {"path": str(node_path)}
    return runtimes


_ytdlp_sem = threading.Semaphore(1)


def _run_yt_dlp(youtube_url: str) -> dict[str, Any]:
    os.environ.setdefault("DENO_V8_FLAGS", "--max-old-space-size=96")
    with _ytdlp_sem:
        try:
            return _run_yt_dlp_inner(youtube_url)
        finally:
            gc.collect()


def _resolve_proxy() -> str:
    return (
        os.environ.get("YT_PROXY", "").strip()
        or os.environ.get("DL_PROXY", "").strip()
        or os.environ.get("HTTPS_PROXY", "").strip()
    )


def _run_yt_dlp_inner(youtube_url: str) -> dict[str, Any]:
    cookie_path = _resolve_cookie_file()
    vid = youtube_id(youtube_url)
    # When cookies are NOT configured, try fast direct InnerTube first.
    if vid and not cookie_path:
        it_info = _extract_via_innertube(vid)
        if _has_playable_video(it_info):
            logger.info("Direct InnerTube API succeeded for %s", vid)
            return it_info

    import yt_dlp

    js_runtimes = _resolve_js_runtimes()

    def _build_opts(
        clients: list[str] | None = None,
        use_cookies: bool = False,
        with_js: bool = True,
    ) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": False,
            "format": "b/bv*+ba/bv*/ba",
            "socket_timeout": 25,
            "retries": 2,
        }
        if with_js:
            opts["js_runtimes"] = js_runtimes
            opts["remote_components"] = ["ejs:github"]
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        if use_cookies and cookie_path:
            opts["cookiefile"] = cookie_path
        proxy = _resolve_proxy()
        if proxy:
            opts["proxy"] = proxy
        return opts

    attempts: list[tuple[str, list[str] | None, bool, bool]] = []
    if cookie_path:
        # Exact working config from youtube_stream_telegram_bot first: default client + cookies + deno/node + ejs:github
        attempts.extend([
            ("default (cookies+deno)", None, True, True),
            ("web_safari (cookies+deno)", ["web_safari"], True, True),
            ("tv+web (cookies+deno)", ["tv", "web"], True, True),
        ])
    attempts.extend([
        ("android_vr", ["android_vr"], False, False),
        ("tv_embedded (deno)", ["tv_embedded"], False, True),
        ("ios", ["ios"], False, False),
        ("web_embedded (deno)", ["web_embedded"], False, True),
        ("default (deno)", None, False, True),
    ])

    last_err: Exception | None = None
    for label, clients, use_cookies, with_js in attempts:
        try:
            with yt_dlp.YoutubeDL(_build_opts(clients=clients, use_cookies=use_cookies, with_js=with_js)) as ydl:
                info = ydl.extract_info(youtube_url, download=False)
                if _has_playable_video(info):
                    logger.info("yt-dlp succeeded via [%s]", label)
                    return info
        except Exception as exc:
            last_err = exc
            logger.warning("yt-dlp attempt [%s] failed: %s", label, exc)

    if vid and cookie_path:
        it_info = _extract_via_innertube(vid)
        if _has_playable_video(it_info):
            logger.info("Direct InnerTube API fallback succeeded for %s", vid)
            return it_info

    raise RuntimeError(f"Could not extract YouTube streams: {last_err or 'No playable formats found'}")


def _extract_via_innertube(video_id: str) -> dict[str, Any] | None:
    """Direct YouTube InnerTube /youtubei/v1/player using modern PO-token-resilient clients + DL_PROXY."""
    import urllib.request

    clients = [
        (
            "ANDROID_VR",
            "28",
            "1.61.48",
            {
                "clientName": "ANDROID_VR",
                "clientVersion": "1.61.48",
                "deviceMake": "Oculus",
                "deviceModel": "Quest 3",
                "osName": "Android",
                "osVersion": "12L",
                "androidSdkVersion": 32,
                "hl": "en",
                "gl": "IN",
            },
            "com.google.android.apps.youtube.vr.oculus/1.61.48 (Linux; U; Android 12L; eureka-user Build/SQ3A.220605.009.A1) gzip",
            False,
        ),
        (
            "TVHTML5_SIMPLY_EMBEDDED_PLAYER",
            "85",
            "2.0",
            {"clientName": "TVHTML5_SIMPLY_EMBEDDED_PLAYER", "clientVersion": "2.0", "hl": "en", "gl": "IN"},
            "Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version",
            True,
        ),
        (
            "IOS",
            "5",
            "20.11.6",
            {
                "clientName": "IOS",
                "clientVersion": "20.11.6",
                "deviceMake": "Apple",
                "deviceModel": "iPhone16,2",
                "osName": "iPhone",
                "osVersion": "18.3.2.22D82",
                "hl": "en",
                "gl": "IN",
            },
            "com.google.ios.youtube/20.11.6 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X)",
            False,
        ),
        (
            "WEB_EMBEDDED_PLAYER",
            "56",
            "1.20250310.01.00",
            {"clientName": "WEB_EMBEDDED_PLAYER", "clientVersion": "1.20250310.01.00", "hl": "en", "gl": "IN"},
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            True,
        ),
        (
            "ANDROID",
            "3",
            "20.10.38",
            {"clientName": "ANDROID", "clientVersion": "20.10.38", "androidSdkVersion": 34, "hl": "en", "gl": "IN"},
            "com.google.android.youtube/20.10.38 (Linux; U; Android 14) gzip",
            False,
        ),
    ]

    proxy = _resolve_proxy()
    proxy_modes = [True, False] if proxy else [False]

    for use_px in proxy_modes:
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            if (use_px and proxy) else urllib.request.build_opener()
        )
        for name, cid, cver, ctx, ua, is_embed in clients:
            try:
                context_obj: dict[str, Any] = {"client": ctx}
                if is_embed:
                    context_obj["thirdParty"] = {"embedUrl": "https://www.youtube.com/"}
                payload = {
                    "videoId": video_id,
                    "contentCheckOk": True,
                    "racyCheckOk": True,
                    "context": context_obj,
                }
                req = urllib.request.Request(
                    "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "User-Agent": ua,
                        "X-YouTube-Client-Name": cid,
                        "X-YouTube-Client-Version": cver,
                        "Origin": "https://www.youtube.com",
                    },
                )
                with opener.open(req, timeout=14) as resp:
                    data = json.loads(resp.read().decode("utf-8", "ignore"))
                sd = data.get("streamingData") or {}
                raw_fmts = (sd.get("formats") or []) + (sd.get("adaptiveFormats") or [])
                fmts = []
                for f in raw_fmts:
                    u = f.get("url")
                    if not u:
                        continue
                    mime = str(f.get("mimeType") or "")
                    is_video = mime.startswith("video/")
                    is_audio = mime.startswith("audio/")
                    if not is_video and not is_audio:
                        continue
                    ext = "mp4" if "mp4" in mime else ("webm" if "webm" in mime else ("m4a" if is_audio else "mp4"))
                    has_audio = is_audio or ("mp4a" in mime) or ("opus" in mime) or bool(f.get("audioQuality"))
                    fmts.append({
                        "url": u,
                        "protocol": "https",
                        "ext": ext,
                        "height": f.get("height") or 0,
                        "fps": f.get("fps") or 30,
                        "tbr": (f.get("bitrate") or 0) / 1000.0,
                        "filesize": int(f["contentLength"]) if str(f.get("contentLength") or "").isdigit() else None,
                        "vcodec": mime.split("codecs=")[-1].strip('"') if is_video else "none",
                        "acodec": mime.split("codecs=")[-1].strip('"') if has_audio else "none",
                    })
                hls_url = str(sd.get("hlsManifestUrl") or "").strip()
                if not fmts and hls_url.startswith("http"):
                    fmts.append({
                        "url": hls_url,
                        "protocol": "m3u8_native",
                        "ext": "mp4",
                        "height": 720,
                        "fps": 30,
                        "tbr": 2500.0,
                        "vcodec": "avc1",
                        "acodec": "mp4a",
                    })
                if fmts:
                    vd = data.get("videoDetails") or {}
                    return {
                        "id": video_id,
                        "title": vd.get("title") or "YouTube Video",
                        "duration": int(vd.get("lengthSeconds") or 0),
                        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                        "formats": fmts,
                        "http_headers": {"User-Agent": ua},
                    }
            except Exception as exc:
                logger.debug("InnerTube [%s] (proxy=%s) failed for %s: %s", name, use_px, video_id, exc)
    return None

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

    all_heights = sorted(set(combined_by_height.keys()) | set(video_by_height.keys()), reverse=True)
    streams: list[dict[str, Any]] = []
    for h in all_heights:
        if h in combined_by_height:
            streams.append(dict(combined_by_height[h][1]))
        elif h in video_by_height and best_audio_url:
            streams.append(dict(video_by_height[h][1]))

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

    now = int(time.time())
    expires = [
        ts
        for ts in (
            [extract_expire_timestamp(s["url"]) for s in streams]
            + [extract_expire_timestamp(best_audio_url)]
        )
        if ts and ts > now
    ]
    if duration > 0:
        _update_lecture_duration_in_db(video_id, duration)

    if not streams:
        raise RuntimeError(f"No playable video streams found for {video_id}")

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


# ---------- Shared DB + RAM cache persistence ----------

def _load_from_db(video_id: str) -> dict[str, Any] | None:
    try:
        from .db import LectureStreamCache, SessionLocal

        with SessionLocal() as db:
            row = db.get(LectureStreamCache, video_id)
            if not row or not row.payload_json:
                return None
            data = json.loads(row.payload_json)
            if isinstance(data, dict) and data.get("streams"):
                return data
    except Exception as exc:
        logger.debug("DB stream cache read skipped for %s: %s", video_id, exc)
    return None


def _save_to_db(video_id: str, payload: dict[str, Any]) -> None:
    try:
        from .db import LectureStreamCache, SessionLocal

        now = int(time.time())
        serialized = json.dumps(payload, separators=(",", ":"))
        with SessionLocal() as db:
            row = db.get(LectureStreamCache, video_id)
            if row:
                row.payload_json = serialized
                row.expires_at = int(payload.get("expires_at") or 0)
                row.updated_at = now
            else:
                db.add(
                    LectureStreamCache(
                        video_id=video_id,
                        payload_json=serialized,
                        expires_at=int(payload.get("expires_at") or 0),
                        updated_at=now,
                    )
                )
            db.commit()
    except Exception as exc:
        logger.warning("DB stream cache write failed for %s: %s", video_id, exc)


def _hydrate_ram_from_db() -> int:
    """Load all unexpired stream caches from DB into RAM on startup for instant Play."""
    loaded = 0
    try:
        from sqlalchemy import select
        from .db import LectureStreamCache, SessionLocal

        now = int(time.time())
        with SessionLocal() as db:
            rows = db.scalars(
                select(LectureStreamCache).where(LectureStreamCache.expires_at > now + CACHE_REFRESH_BUFFER_SECONDS)
            ).all()
            with _cache_lock:
                for row in rows:
                    try:
                        data = json.loads(row.payload_json)
                        if isinstance(data, dict) and data.get("streams"):
                            _stream_cache[row.video_id] = data
                            loaded += 1
                    except Exception:
                        pass
    except Exception as exc:
        logger.warning("Failed to hydrate stream cache from DB: %s", exc)
    return loaded


def get_youtube_streams(youtube_url: str, video_id: str, force_refresh: bool = False) -> dict[str, Any]:
    """Return shared pre-extracted YouTube streams instantly from RAM/DB cache,
    extracting on-demand only if missing or genuinely near expiry."""
    now = time.time()
    min_valid_exp = now + (PROACTIVE_REFRESH_BUFFER_SECONDS if force_refresh else CACHE_REFRESH_BUFFER_SECONDS)

    # 1. Fast path: RAM cache (serves all users in <1ms)
    with _cache_lock:
        cached = _stream_cache.get(video_id)
        if cached and cached.get("expires_at", 0) > min_valid_exp:
            return cached

    # 2. Second path: DB cache (survives Render restarts/sleeps, ~10ms)
    db_cached = _load_from_db(video_id)
    if db_cached and db_cached.get("expires_at", 0) > min_valid_exp:
        with _cache_lock:
            _stream_cache[video_id] = db_cached
        return db_cached

    # 3. Cold/near-expiry path: serialize per video_id so 50 concurrent users only extract ONCE
    vlock = _get_video_lock(video_id)
    with vlock:
        now2 = time.time()
        min_valid_exp2 = now2 + (PROACTIVE_REFRESH_BUFFER_SECONDS if force_refresh else CACHE_REFRESH_BUFFER_SECONDS)
        with _cache_lock:
            cached2 = _stream_cache.get(video_id)
            if cached2 and cached2.get("expires_at", 0) > min_valid_exp2:
                return cached2

        fresh = _extract_sync(youtube_url, video_id)
        with _cache_lock:
            _stream_cache[video_id] = fresh
        _save_to_db(video_id, fresh)
        return fresh


# ---------- Proactive Background Pre-Extractor & Auto-Refresher ----------

def trigger_background_extract(video_url: str | None) -> None:
    """Queue a newly added/edited YouTube lecture for immediate background pre-extraction."""
    vid = youtube_id(video_url)
    if not vid or not video_url:
        return
    with _priority_lock:
        _priority_queue.append((vid, video_url))
    _worker_wake.set()


def _refresh_one_background(video_id: str, youtube_url: str) -> None:
    now = time.time()
    with _cache_lock:
        cached = _stream_cache.get(video_id)
        if cached and cached.get("expires_at", 0) > now + PROACTIVE_REFRESH_BUFFER_SECONDS:
            return
    vlock = _get_video_lock(video_id)
    with vlock:
        now2 = time.time()
        with _cache_lock:
            cached2 = _stream_cache.get(video_id)
            if cached2 and cached2.get("expires_at", 0) > now2 + PROACTIVE_REFRESH_BUFFER_SECONDS:
                return
        try:
            fresh = _extract_sync(youtube_url, video_id)
            with _cache_lock:
                _stream_cache[video_id] = fresh
            _save_to_db(video_id, fresh)
            logger.info("Pre-extracted streams for %s (expires_at=%s)", video_id, fresh.get("expires_at"))
        except Exception as exc:
            logger.warning("Background stream pre-extract failed for %s: %s", video_id, exc)


def _scan_and_prewarm_all() -> None:
    """Scan all YouTube lectures in DB and refresh any missing or expiring within 5 minutes."""
    # First process any newly added/edited priority lectures
    while not _worker_stop.is_set():
        item = None
        with _priority_lock:
            if _priority_queue:
                item = _priority_queue.pop(0)
        if not item:
            break
        vid, url = item
        _refresh_one_background(vid, url)
        _worker_stop.wait(WORKER_DELAY_BETWEEN_VIDEOS)

    try:
        from sqlalchemy import select
        from .db import Lecture, SessionLocal

        with SessionLocal() as db:
            urls = db.scalars(select(Lecture.video_url).where(Lecture.video_url.is_not(None))).all()
    except Exception as exc:
        logger.warning("Background worker DB scan failed: %s", exc)
        return

    seen: set[str] = set()
    now = time.time()
    for url in urls:
        if _worker_stop.is_set():
            return
        vid = youtube_id(url)
        if not vid or vid in seen:
            continue
        seen.add(vid)

        with _cache_lock:
            cached = _stream_cache.get(vid)
            if cached and cached.get("expires_at", 0) > now + PROACTIVE_REFRESH_BUFFER_SECONDS:
                continue

        _refresh_one_background(vid, url)
        _worker_stop.wait(WORKER_DELAY_BETWEEN_VIDEOS)


def _seconds_until_next_refresh() -> float:
    """Compute exact seconds to sleep until 60s before the earliest cached URL expires."""
    now = time.time()
    with _cache_lock:
        expiries = [
            float(v.get("expires_at") or 0)
            for v in _stream_cache.values()
            if (v.get("expires_at") or 0) > now
        ]
    if not expiries:
        return float(WORKER_IDLE_FALLBACK_SECONDS)
    earliest = min(expiries)
    wait_sec = (earliest - PROACTIVE_REFRESH_BUFFER_SECONDS) - now
    return max(5.0, wait_sec)


def _worker_loop() -> None:
    loaded = _hydrate_ram_from_db()
    logger.info("Stream pre-warmer started (%d cached videos loaded from DB).", loaded)
    while not _worker_stop.is_set():
        _worker_wake.clear()
        if not _is_external_bot_active():
            _scan_and_prewarm_all()
        sleep_for = _seconds_until_next_refresh()
        logger.info("Next automatic stream refresh scheduled in %.0fs (60s before earliest expiry).", sleep_for)
        _worker_wake.wait(timeout=sleep_for)


def _update_lecture_duration_in_db(video_id: str, duration: int) -> None:
    if not video_id or duration <= 0:
        return
    try:
        from sqlalchemy import select
        from .db import Lecture, SessionLocal

        with SessionLocal() as db:
            rows = db.scalars(
                select(Lecture).where(Lecture.video_url.is_not(None))
            ).all()
            changed = False
            for lec in rows:
                if (lec.duration or 0) <= 0 and youtube_id(lec.video_url) == video_id:
                    lec.duration = int(duration)
                    changed = True
            if changed:
                db.commit()
    except Exception as exc:
        logger.debug("Duration DB update skipped for %s: %s", video_id, exc)


def _fetch_duration_from_watch_page(video_id: str) -> int:
    """Fast lightweight fetch of YouTube video lengthSeconds from public watch page."""
    import urllib.request

    try:
        req = urllib.request.Request(
            f"https://www.youtube.com/watch?v={video_id}",
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", "ignore")
        m = re.search(r'"lengthSeconds":"(\d+)"', html)
        if m:
            return int(m.group(1))
    except Exception as exc:
        logger.debug("Duration fetch failed for %s: %s", video_id, exc)
    return 0


def backfill_missing_durations() -> int:
    """Populate Lecture.duration in DB for all YouTube lectures missing duration so thumbnails show length."""
    updated = 0
    try:
        from sqlalchemy import select
        from .db import Lecture, SessionLocal

        with SessionLocal() as db:
            rows = db.scalars(
                select(Lecture).where(Lecture.video_url.is_not(None))
            ).all()
            missing = [(lec.id, youtube_id(lec.video_url)) for lec in rows if (lec.duration or 0) <= 0]
            missing = [(lid, vid) for lid, vid in missing if vid]

        if not missing:
            return 0
        logger.info("Backfilling thumbnail durations for %d YouTube lectures...", len(missing))
        seen_dur: dict[str, int] = {}
        for lid, vid in missing:
            if _worker_stop.is_set():
                break
            dur = seen_dur.get(vid)
            if dur is None:
                dur = _fetch_duration_from_watch_page(vid)
                seen_dur[vid] = dur
                time.sleep(0.25)
            if dur and dur > 0:
                with SessionLocal() as db:
                    lec = db.get(Lecture, lid)
                    if lec and (lec.duration or 0) <= 0:
                        lec.duration = dur
                        db.commit()
                        updated += 1
        logger.info("Duration backfill complete: updated %d / %d lectures.", updated, len(missing))
    except Exception as exc:
        logger.warning("Duration backfill error: %s", exc)
    return updated


def start_background_worker() -> None:
    """Hydrate cached streams from DB; only run heavy background yt-dlp prewarmer if ENABLE_STREAM_PREWARMER=1."""
    global _worker_thread
    with _worker_lock:
        loaded = _hydrate_ram_from_db()
        logger.info("Stream cache hydrated from DB (%d entries). Background prewarmer=%s",
                    loaded, os.getenv("ENABLE_STREAM_PREWARMER", "0"))
        if os.getenv("ENABLE_STREAM_PREWARMER", "0").strip() != "1":
            return
        if _worker_thread and _worker_thread.is_alive():
            return
        _worker_stop.clear()
        _worker_wake.clear()
        _worker_thread = threading.Thread(target=_worker_loop, name="yt-stream-prewarmer", daemon=True)
        _worker_thread.start()


def stop_background_worker() -> None:
    """Gracefully stop the background pre-warmer thread."""
    _worker_stop.set()
    _worker_wake.set()


# ---------- Admin management helpers ----------

def clear_all_streams() -> int:
    """Remove ALL cached stream URLs from both RAM and database."""
    with _cache_lock:
        ram_count = len(_stream_cache)
        _stream_cache.clear()
    db_count = 0
    try:
        from sqlalchemy import delete
        from .db import LectureStreamCache, SessionLocal

        with SessionLocal() as db:
            res = db.execute(delete(LectureStreamCache))
            db_count = int(res.rowcount or 0)
            db.commit()
    except Exception as exc:
        logger.warning("Failed to clear DB stream cache: %s", exc)
    logger.info("Admin cleared all cached stream URLs (ram=%d, db=%d).", ram_count, db_count)
    return max(ram_count, db_count)


def refresh_all_streams() -> None:
    """Clear current cache and wake background worker to re-extract all YouTube lectures immediately."""
    clear_all_streams()
    _worker_wake.set()


def get_streams_status() -> dict[str, Any]:
    with _cache_lock:
        count = len(_stream_cache)
    return {
        "cached_ram": count,
        "cookies_loaded": bool(_resolve_cookie_file()),
        "next_refresh_in_s": int(_seconds_until_next_refresh()),
        "worker_alive": bool(_worker_thread and _worker_thread.is_alive()),
    }


# ---------- External Automatic Stream Sync Bot helpers ----------

_external_bot_last_push: float = 0.0


def _is_external_bot_active() -> bool:
    """Pause Render's blocked datacenter pre-warmer for 12h when an external sync bot is pushing."""
    return (time.time() - _external_bot_last_push) < (12 * 3600)


def list_sync_targets() -> list[dict[str, Any]]:
    """Return every unique YouTube lecture video in DB with its current cache & expiry state."""
    from sqlalchemy import select
    from .db import Lecture, LectureStreamCache, SessionLocal

    now = int(time.time())
    by_vid: dict[str, dict[str, Any]] = {}
    with SessionLocal() as db:
        lectures = db.scalars(select(Lecture).where(Lecture.video_url.is_not(None))).all()
        for lec in lectures:
            vid = youtube_id(lec.video_url)
            if not vid:
                continue
            entry = by_vid.get(vid)
            if entry is None:
                entry = {
                    "video_id": vid,
                    "video_url": lec.video_url,
                    "lecture_ids": [],
                    "duration": int(lec.duration or 0),
                    "cached": False,
                    "expires_at": 0,
                    "needs_refresh": True,
                }
                by_vid[vid] = entry
            entry["lecture_ids"].append(lec.id)
            if (lec.duration or 0) > entry["duration"]:
                entry["duration"] = int(lec.duration or 0)

        cached_rows = db.scalars(select(LectureStreamCache)).all()
        for row in cached_rows:
            entry = by_vid.get(row.video_id)
            if not entry:
                continue
            try:
                payload = json.loads(row.payload_json or "{}")
                has_streams = bool(payload.get("streams"))
            except Exception:
                has_streams = False
            exp = int(row.expires_at or 0)
            entry["cached"] = has_streams and exp > now
            entry["expires_at"] = exp
            entry["needs_refresh"] = (not has_streams) or (exp <= now + PROACTIVE_REFRESH_BUFFER_SECONDS)

    return list(by_vid.values())


def prune_expired_streams() -> int:
    """Delete all expired or empty stream cache rows from both RAM and PostgreSQL DB."""
    from sqlalchemy import select
    from .db import LectureStreamCache, SessionLocal

    now = int(time.time())
    removed = 0
    with _cache_lock:
        stale_keys = [
            k for k, v in _stream_cache.items()
            if not v.get("streams") or int(v.get("expires_at") or 0) <= now
        ]
        for k in stale_keys:
            _stream_cache.pop(k, None)
            removed += 1

    db_removed = 0
    try:
        with SessionLocal() as db:
            rows = db.scalars(select(LectureStreamCache)).all()
            for row in rows:
                bad = int(row.expires_at or 0) <= now
                if not bad:
                    try:
                        p = json.loads(row.payload_json or "{}")
                        if not p.get("streams"):
                            bad = True
                    except Exception:
                        bad = True
                if bad:
                    db.delete(row)
                    db_removed += 1
            if db_removed:
                db.commit()
    except Exception as exc:
        logger.warning("Failed to prune expired DB streams: %s", exc)

    total = max(removed, db_removed)
    if total:
        logger.info("Pruned %d expired/empty cached stream entries (ram=%d, db=%d).", total, removed, db_removed)
    return total


def push_external_stream(video_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Revoke old URLs and save freshly extracted multi-quality stream URLs from the external sync bot."""
    global _external_bot_last_push
    if not video_id or not isinstance(payload, dict) or not payload.get("streams"):
        raise ValueError("Payload must include a non-empty 'streams' list.")

    now = int(time.time())
    exp = int(payload.get("expires_at") or 0)
    if exp <= now:
        exp = now + DEFAULT_EXPIRY_SECONDS
        payload["expires_at"] = exp
    payload["expires_at_ms"] = exp * 1000
    payload["video_id"] = video_id
    payload.setdefault("kind", "youtube_streams")

    with _cache_lock:
        _stream_cache[video_id] = payload
    _save_to_db(video_id, payload)

    dur = int(payload.get("duration") or 0)
    if dur > 0:
        _update_lecture_duration_in_db(video_id, dur)

    _external_bot_last_push = time.time()
    logger.info("Sync bot saved %d qualities for %s (expires_at=%d, dur=%ds).", len(payload["streams"]), video_id, exp, dur)
    return {"ok": True, "video_id": video_id, "qualities": len(payload["streams"]), "expires_at": exp}
