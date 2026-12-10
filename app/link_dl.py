"""
Zero-Storage Link Extractor & 1-Hour Expiry Stream URL Engine.
==============================================================
- Free for ALL users (no login/premium required).
- ZERO server disk storage (0 MB on Render!): never downloads files to disk.
- Uses yt-dlp (download=False) to extract the original direct stream URLs for
  1000+ sites (YouTube, TikTok, Instagram, Facebook, X, Reddit, Vimeo, etc.)
  plus direct media links.
- Also issues a 1-hour (3600s) HMAC-signed zero-storage pass-through stream URL
  (`/dl/stream/{token}`) that forwards required origin headers (Referer, UA)
  and supports HTTP 206 Range seeking — streaming chunk-by-chunk from the
  origin CDN straight to the user's phone with 0 bytes written to disk.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import mimetypes
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import config, yt_streams

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/dl")

DL_EXPIRE_SECONDS = int(os.environ.get("DL_EXPIRE_SECONDS", "3600"))   # 1 hour
DL_MAX_TOKENS = int(os.environ.get("DL_MAX_TOKENS", "300"))            # RAM-only cap


def _proxy_url() -> str:
    """Optional HTTP/SOCKS proxy from Render env var DL_PROXY (never hardcoded in repo)."""
    return (os.environ.get("DL_PROXY") or "").strip()

DIRECT_FILE_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".mp3", ".m4a", ".wav", ".ogg", ".flac",
    ".apk", ".pdf", ".zip", ".rar", ".7z", ".txt", ".doc", ".docx", ".ppt", ".pptx", ".png", ".jpg", ".jpeg",
}

_tokens_lock = threading.Lock()
_tokens: dict[str, dict[str, Any]] = {}
_cleanup_started = False


def _sign(token: str, exp: int) -> str:
    key = (config.SECRET_KEY or "itachi-dl-secret").encode("utf-8")
    msg = f"dl:{token}:{exp}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:24]


def _verify_sig(token: str, exp: int, sig: str) -> None:
    if not sig or exp < int(time.time()):
        raise HTTPException(410, "This stream link has expired (1-hour limit).")
    expected = _sign(token, exp)
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(403, "Invalid stream signature.")


def _public_base(request: Request) -> str:
    if config.PUBLIC_URL:
        return config.PUBLIC_URL.rstrip("/")
    return str(request.base_url).rstrip("/")


def _is_direct_file_url(url: str) -> bool:
    ext = Path(unquote(urlsplit(url).path)).suffix.lower()
    return ext in DIRECT_FILE_EXTS


def _fmt_size(size: Any) -> str:
    try:
        n = int(size or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024 * 1024):.2f} GB"
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{max(1, n // 1024)} KB"


def _safe_filename(title: str, ext: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (title or "video").strip())[:80].strip(" ._")
    if not clean:
        clean = "video"
    ext_clean = re.sub(r"[^a-zA-Z0-9]", "", ext or "mp4").lower() or "mp4"
    return f"{clean}.{ext_clean}"


def _cleanup_tokens() -> int:
    """Prune expired in-memory tokens (0 disk usage)."""
    now = int(time.time())
    removed = 0
    with _tokens_lock:
        expired = [t for t, v in _tokens.items() if int(v.get("expires_at") or 0) <= now]
        for t in expired:
            _tokens.pop(t, None)
            removed += 1
        if len(_tokens) > DL_MAX_TOKENS:
            oldest = sorted(_tokens.items(), key=lambda kv: kv[1].get("created_at", 0))
            for t, _ in oldest[: len(_tokens) - DL_MAX_TOKENS]:
                _tokens.pop(t, None)
                removed += 1
    return removed


def start_cleanup_worker() -> None:
    global _cleanup_started
    if _cleanup_started:
        return
    _cleanup_started = True

    def _loop() -> None:
        while True:
            try:
                _cleanup_tokens()
            except Exception as e:
                logger.warning("link_dl token cleanup error: %s", e)
            time.sleep(60)

    threading.Thread(target=_loop, daemon=True, name="link-dl-token-cleanup").start()


def _register_token(
    base_url: str,
    direct_url: str,
    headers: dict[str, str],
    title: str,
    ext: str,
) -> tuple[str, str, int]:
    """Create a 1-hour signed zero-storage stream URL & download URL in RAM."""
    now = int(time.time())
    exp = now + DL_EXPIRE_SECONDS
    token = secrets.token_urlsafe(9).replace("-", "a").replace("_", "b")[:12]
    sig = _sign(token, exp)

    clean_headers: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if not k or v is None:
            continue
        kl = k.lower()
        if kl in ("user-agent", "referer", "origin", "cookie", "accept", "accept-language"):
            clean_headers[k] = str(v)
    if "User-Agent" not in clean_headers and "user-agent" not in {k.lower() for k in clean_headers}:
        clean_headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )

    with _tokens_lock:
        _tokens[token] = {
            "url": direct_url,
            "headers": clean_headers,
            "title": title,
            "ext": ext or "mp4",
            "created_at": now,
            "expires_at": exp,
        }
        if len(_tokens) > DL_MAX_TOKENS:
            oldest = sorted(_tokens.items(), key=lambda kv: kv[1].get("created_at", 0))
            for old_t, _ in oldest[: len(_tokens) - DL_MAX_TOKENS]:
                _tokens.pop(old_t, None)

    stream_url = f"{base_url}/dl/stream/{token}?exp={exp}&sig={sig}"
    download_url = f"{stream_url}&download=1"
    return stream_url, download_url, exp


def _validate_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        raise HTTPException(400, "Please paste a valid link.")
    if not re.match(r"^https?://", u, re.IGNORECASE):
        u = "https://" + u
    parsed = urlsplit(u)
    host = (parsed.hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        raise HTTPException(400, "Invalid or unsupported URL.")
    return u


def _extract_info(url: str) -> dict[str, Any]:
    """Run yt-dlp metadata/URL extraction with download=False (0 bytes on disk)."""
    import yt_dlp

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 2,
        "extractor_retries": 2,
        "geo_bypass": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }

    proxy = _proxy_url()
    if proxy:
        opts["proxy"] = proxy

    # Apply YouTube cookies if configured on the server
    if "youtube.com" in url.lower() or "youtu.be" in url.lower():
        cookie_path = yt_streams._cookie_file() if hasattr(yt_streams, "_cookie_file") else None
        if cookie_path:
            opts["cookiefile"] = cookie_path

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict):
            raise HTTPException(422, "Could not extract media information from this link.")
        if info.get("_type") == "playlist" and info.get("entries"):
            first = next((e for e in info["entries"] if isinstance(e, dict)), None)
            if first:
                info = first
        return info


def _build_qualities(info: dict[str, Any], base_url: str, title: str) -> list[dict[str, Any]]:
    """Build clean quality list with original direct_url + 1-hour signed stream_url."""
    formats = info.get("formats") or []
    top_headers = info.get("http_headers") or {}
    combined_by_h: dict[int, dict[str, Any]] = {}
    video_by_h: dict[int, dict[str, Any]] = {}
    best_audio: dict[str, Any] | None = None

    for f in formats:
        if not isinstance(f, dict):
            continue
        f_url = f.get("url") or ""
        if not f_url or not f_url.startswith("http"):
            continue
        proto = str(f.get("protocol") or "").lower()
        if proto.startswith("m3u8") or "dash" in proto:
            # Keep m3u8 only if nothing else exists later
            pass
        vcodec = str(f.get("vcodec") or "none")
        acodec = str(f.get("acodec") or "none")
        height = int(f.get("height") or 0)
        ext = str(f.get("ext") or "mp4")
        size = f.get("filesize") or f.get("filesize_approx") or 0
        tbr = float(f.get("tbr") or f.get("abr") or 0)
        f_headers = f.get("http_headers") or top_headers

        entry = {
            "format_id": str(f.get("format_id") or ""),
            "height": height,
            "ext": ext,
            "size": _fmt_size(size),
            "size_bytes": int(size or 0),
            "tbr": tbr,
            "direct_url": f_url,
            "headers": f_headers,
            "proto": proto,
        }

        if vcodec != "none" and acodec != "none":
            # Prefer non-HLS direct mp4 over m3u8 at same height
            cur = combined_by_h.get(height)
            is_better = cur is None or (
                (cur["proto"].startswith("m3u8") and not proto.startswith("m3u8"))
                or (cur["ext"] != "mp4" and ext == "mp4")
                or (cur["ext"] == ext and tbr > cur["tbr"])
            )
            if is_better:
                combined_by_h[height] = entry
        elif vcodec != "none" and height > 0:
            cur = video_by_h.get(height)
            if cur is None or (cur["ext"] != "mp4" and ext == "mp4") or (cur["ext"] == ext and tbr > cur["tbr"]):
                video_by_h[height] = entry
        elif acodec != "none":
            if best_audio is None or tbr > best_audio["tbr"]:
                best_audio = entry

    qualities: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _add(item: dict[str, Any], label: str, kind: str) -> None:
        u = item["direct_url"]
        if u in seen_urls:
            return
        seen_urls.add(u)
        stream_url, dl_url, exp = _register_token(base_url, u, item.get("headers") or {}, title, item["ext"])
        qualities.append({
            "format_id": item["format_id"],
            "label": label,
            "ext": item["ext"],
            "size": item["size"],
            "kind": kind,
            "direct_url": u,
            "stream_url": stream_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    # 1. Combined video+audio formats (best for direct play & download)
    for h in sorted(combined_by_h.keys(), reverse=True):
        item = combined_by_h[h]
        label = f"{h}p" if h > 0 else "Best Video"
        _add(item, label, "combined")

    # 2. High-res video streams not already in combined
    for h in sorted(video_by_h.keys(), reverse=True):
        if h in combined_by_h or h < 360:
            continue
        item = video_by_h[h]
        _add(item, f"{h}p (Video)", "video")
        if len(qualities) >= 6:
            break

    # 3. Fallback to top-level info["url"] if formats list yielded nothing
    if not qualities and info.get("url") and str(info["url"]).startswith("http"):
        ext = str(info.get("ext") or "mp4")
        u = str(info["url"])
        stream_url, dl_url, exp = _register_token(base_url, u, top_headers, title, ext)
        qualities.append({
            "format_id": str(info.get("format_id") or "best"),
            "label": f"{info.get('height')}p" if info.get("height") else "Best Quality",
            "ext": ext,
            "size": _fmt_size(info.get("filesize") or info.get("filesize_approx")),
            "kind": "combined",
            "direct_url": u,
            "stream_url": stream_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    # 4. Audio-only option
    if best_audio:
        _add(best_audio, "Audio Only", "audio")

    return qualities


class UrlRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=2000)


@router.get("/health")
def dl_health() -> dict[str, Any]:
    _cleanup_tokens()
    with _tokens_lock:
        active = len(_tokens)
    return {
        "ok": True,
        "storage_mb": 0,
        "mode": "zero-storage-extract",
        "active_tokens": active,
        "expire_seconds": DL_EXPIRE_SECONDS,
        "proxy_enabled": bool(_proxy_url()),
    }


@router.post("/extract")
@router.post("/probe")
def dl_extract(body: UrlRequest, request: Request) -> dict[str, Any]:
    """Extract original direct stream URLs + 1-hour signed stream URLs (0 MB server storage)."""
    url = _validate_url(body.url)
    base = _public_base(request)

    # Direct file URL (e.g. .mp4 / .mkv / .mp3 / .pdf link)
    if _is_direct_file_url(url):
        fname = Path(unquote(urlsplit(url).path)).name or "media.mp4"
        ext = Path(fname).suffix.lstrip(".").lower() or "mp4"
        title = Path(fname).stem or "Direct Media"
        stream_url, dl_url, exp = _register_token(base, url, {}, title, ext)
        return {
            "title": title,
            "site": urlsplit(url).hostname or "Direct Link",
            "duration": 0,
            "thumbnail": "",
            "storage_mb": 0,
            "expires_in": DL_EXPIRE_SECONDS,
            "qualities": [
                {
                    "format_id": "direct",
                    "label": f"Original ({ext.upper()})",
                    "ext": ext,
                    "size": "",
                    "kind": "combined",
                    "direct_url": url,
                    "stream_url": stream_url,
                    "download_url": dl_url,
                    "expires_at": exp,
                    "expires_in": DL_EXPIRE_SECONDS,
                }
            ],
        }

    try:
        info = _extract_info(url)
    except HTTPException:
        raise
    except Exception as e:
        msg = str(e)
        if "Sign in to confirm" in msg or "bot" in msg.lower():
            raise HTTPException(
                422,
                "Site blocked server IP (bot check). For YouTube, use Extract Stream URL on your phone.",
            )
        raise HTTPException(422, f"Could not extract stream URL: {msg[:180]}")

    title = str(info.get("title") or "Video").strip()
    site = str(info.get("extractor_key") or info.get("extractor") or urlsplit(url).hostname or "Web")
    duration = int(info.get("duration") or 0)
    thumbnail = str(info.get("thumbnail") or "")
    qualities = _build_qualities(info, base, title)

    if not qualities:
        raise HTTPException(422, "No playable stream URL found for this link.")

    return {
        "title": title,
        "site": site,
        "duration": duration,
        "thumbnail": thumbnail,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }


@router.get("/stream/{token}")
def dl_stream(
    token: str,
    exp: int,
    sig: str,
    request: Request,
    download: int = 0,
) -> StreamingResponse:
    """
    Zero-storage live stream pass-through from the original CDN URL.
    - Never writes a single byte to Render disk.
    - Enforces 1-hour expiry via HMAC signature.
    - Forwards HTTP Range header (206 Partial Content) for smooth seeking in ExoPlayer.
    - Automatically passes origin Referer / User-Agent headers (needed for TikTok, IG, etc.).
    """
    _verify_sig(token, exp, sig)
    with _tokens_lock:
        entry = _tokens.get(token)
    if not entry or int(entry.get("expires_at") or 0) < int(time.time()):
        raise HTTPException(410, "This stream link has expired (1-hour limit).")

    target_url = entry["url"]
    req_headers = dict(entry.get("headers") or {})
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    req = urllib.request.Request(target_url, headers=req_headers, method="GET")
    proxy = _proxy_url()
    try:
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            upstream = opener.open(req, timeout=25)
        else:
            upstream = urllib.request.urlopen(req, timeout=25)
    except urllib.error.HTTPError as e:
        raise HTTPException(502, f"Origin CDN returned HTTP {e.code}. Please re-extract the link.")
    except Exception as e:
        raise HTTPException(502, f"Could not reach origin stream: {str(e)[:120]}")

    status_code = getattr(upstream, "status", 200) or 200
    ctype = upstream.headers.get("Content-Type") or mimetypes.guess_type(f"a.{entry.get('ext', 'mp4')}")[0] or "video/mp4"
    resp_headers: dict[str, str] = {
        "Accept-Ranges": upstream.headers.get("Accept-Ranges") or "bytes",
        "Cache-Control": "no-store",
    }
    for h in ("Content-Length", "Content-Range"):
        val = upstream.headers.get(h)
        if val:
            resp_headers[h] = val

    if download:
        fname = _safe_filename(entry.get("title", "video"), entry.get("ext", "mp4"))
        resp_headers["Content-Disposition"] = f'attachment; filename="{fname}"'

    def _iter_chunks() -> Iterator[bytes]:
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    return StreamingResponse(
        _iter_chunks(),
        status_code=status_code,
        media_type=ctype,
        headers=resp_headers,
    )
