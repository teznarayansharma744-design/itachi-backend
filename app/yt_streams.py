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


def _run_yt_dlp(youtube_url: str) -> dict[str, Any]:
    import yt_dlp

    cookie_path = _resolve_cookie_file()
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
            # Never fail with "Requested format is not available" during format listing:
            "ignore_no_formats_error": True,
            "check_formats": False,
            "socket_timeout": 20,
            "retries": 2,
        }
        if with_js:
            opts["js_runtimes"] = js_runtimes
            opts["remote_components"] = ["ejs:github"]
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        if use_cookies and cookie_path:
            opts["cookiefile"] = cookie_path
        return opts

    attempts: list[tuple[str, list[str] | None, bool, bool]] = []
    if cookie_path:
        attempts.extend([
            ("default (cookies+deno)", None, True, True),
            ("web+mweb (cookies+deno)", ["web", "mweb"], True, True),
        ])
    attempts.extend([
        ("default (deno)", None, False, True),
        ("web+mweb (deno)", ["web", "mweb"], False, True),
        ("ios+mweb (no cookies)", ["ios", "mweb"], False, True),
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
        _scan_and_prewarm_all()
        sleep_for = _seconds_until_next_refresh()
        logger.info("Next automatic stream refresh scheduled in %.0fs (60s before earliest expiry).", sleep_for)
        _worker_wake.wait(timeout=sleep_for)


def start_background_worker() -> None:
    """Start the proactive background stream pre-warmer thread (idempotent)."""
    global _worker_thread
    with _worker_lock:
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
