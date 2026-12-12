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

import base64
import gc
import hashlib
import hmac
import json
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
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import config, cookies_vault, yt_streams

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/dl")

DL_EXPIRE_SECONDS = int(os.environ.get("DL_EXPIRE_SECONDS", "3600"))   # 1 hour
DL_MAX_TOKENS = int(os.environ.get("DL_MAX_TOKENS", "300"))            # RAM-only cap


_proxy_disabled_until: float = 0.0


def _proxy_url() -> str:
    """Optional HTTP/SOCKS proxy from Render env var DL_PROXY (auto-bypassed if proxy returns 402/407/tunnel error)."""
    if time.time() < _proxy_disabled_until:
        return ""
    return (os.environ.get("DL_PROXY") or "").strip()


def _is_proxy_error(exc: Exception) -> bool:
    s = str(exc).lower()
    return any(
        k in s
        for k in (
            "connect tunnel failed",
            "response 402",
            "response 407",
            "402 payment",
            "407 proxy",
            "proxy",
            "curl: (7)",
            "curl: (56)",
        )
    )


def _mark_proxy_dead(exc: Exception) -> None:
    global _proxy_disabled_until
    _proxy_disabled_until = time.time() + 1800.0  # bypass dead/expired proxy for 30 min
    logger.warning("DL_PROXY failed (%s) — auto-switching to direct connection for 30 min.", exc)


def _cffi_request(method: str, url: str, use_proxy: bool = True, **kwargs):
    """Run curl_cffi request with optional DL_PROXY, automatically retrying direct (no proxy) on 402/407/tunnel failure."""
    from curl_cffi import requests as cffi_req

    proxy = _proxy_url() if use_proxy else ""
    fn = getattr(cffi_req, method)
    if proxy:
        try:
            return fn(url, proxies={"http": proxy, "https": proxy}, **kwargs)
        except Exception as exc:
            if _is_proxy_error(exc):
                _mark_proxy_dead(exc)
                return fn(url, proxies=None, **kwargs)
            raise
    return fn(url, proxies=None, **kwargs)

VIDEO_EXTS = {"mp4", "mkv", "webm", "mov", "m4v", "avi", "flv", "wmv", "ts", "m3u8", "3gp", "mpeg", "mpg"}
AUDIO_EXTS = {"mp3", "m4a", "wav", "ogg", "flac", "aac", "opus", "wma"}
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "bmp", "heic", "svg", "ico", "avif"}
DOC_EXTS = {"pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "txt", "csv", "md", "epub", "rtf", "odt", "ods", "odp", "json", "xml"}
ARCHIVE_EXTS = {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "apk", "xapk", "aab", "exe", "msi", "dmg", "iso", "deb", "rpm"}

DIRECT_FILE_EXTS = {
    "." + e for e in (VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS | DOC_EXTS | ARCHIVE_EXTS)
}


def _classify_media_type(ext: str = "", mime: str = "") -> str:
    e = (ext or "").lstrip(".").lower()
    m = (mime or "").split(";")[0].strip().lower()
    if e in VIDEO_EXTS or m.startswith("video/") or m in ("application/vnd.apple.mpegurl", "application/x-mpegurl"):
        return "video"
    if e in AUDIO_EXTS or m.startswith("audio/"):
        return "audio"
    if e in IMAGE_EXTS or m.startswith("image/"):
        return "image"
    if e in DOC_EXTS or m in ("application/pdf", "text/plain", "text/csv", "application/msword") or "officedocument" in m:
        return "document"
    if e in ARCHIVE_EXTS or m in ("application/zip", "application/x-rar-compressed", "application/x-7z-compressed", "application/vnd.android.package-archive"):
        return "archive"
    return "file"


def _rewrite_cloud_direct_url(url: str) -> str:
    """Convert Google Drive / Dropbox share links into direct file download URLs when applicable."""
    u = url.strip()
    low = u.lower()
    if "drive.google.com" in low:
        m = re.search(r"/file/d/([A-Za-z0-9_-]{10,})", u) or re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", u)
        if m:
            fid = m.group(1)
            return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
    if "dropbox.com/" in low:
        if "dl=0" in u:
            return u.replace("dl=0", "dl=1")
        if "dl=1" not in u:
            return u + ("&dl=1" if "?" in u else "?dl=1")
    return u


def _probe_direct_or_cloud_file(url: str, base_url: str, require_non_html: bool = True) -> dict[str, Any] | None:
    """Lightweight HEAD/Range probe for any direct file URL (PDF, APK, ZIP, Image, Audio, Video, Drive, etc.)."""
    target = _rewrite_cloud_direct_url(url)
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    site_ck = cookies_vault.get_cookie_file_for_url(target)
    if site_ck:
        sk = cookies_vault.site_for_url(target)
        ck_hdr = cookies_vault.get_cookie_header(sk)
        if ck_hdr:
            hdrs["Cookie"] = ck_hdr

    ctype = ""
    cdisp = ""
    clen = 0
    final_url = target
    try:
        resp = _cffi_request("head", target, headers=hdrs, impersonate="chrome", timeout=15, allow_redirects=True)
        if resp.status_code in (403, 405) or not resp.headers.get("content-type"):
            resp = _cffi_request(
                "get",
                target,
                headers={**hdrs, "Range": "bytes=0-0"},
                impersonate="chrome",
                timeout=15,
                allow_redirects=True,
                stream=True,
            )
            try:
                resp.close()
            except Exception:
                pass
        if resp.status_code >= 400:
            return None
        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        cdisp = resp.headers.get("content-disposition") or ""
        crange = resp.headers.get("content-range") or ""
        if "/" in crange:
            try:
                clen = int(crange.rsplit("/", 1)[-1])
            except ValueError:
                clen = 0
        if not clen:
            try:
                clen = int(resp.headers.get("content-length") or 0)
            except ValueError:
                clen = 0
        final_url = str(resp.url or target)
    except Exception:
        if not _is_direct_file_url(target):
            return None

    if require_non_html and ctype in ("text/html", "application/xhtml+xml"):
        return None

    fname = ""
    m_star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;\r\n]+)", cdisp)
    if m_star:
        fname = unquote(m_star.group(1).strip().strip('"'))
    else:
        m_fn = re.search(r'filename\s*=\s*"?([^";\r\n]+)"?', cdisp)
        if m_fn:
            fname = unquote(m_fn.group(1).strip())
    if not fname:
        fname = Path(unquote(urlsplit(final_url).path)).name or "download"

    ext = Path(fname).suffix.lstrip(".").lower()
    if not ext and ctype:
        guessed = mimetypes.guess_extension(ctype) or ""
        ext = guessed.lstrip(".").lower()
        if ctype == "application/vnd.android.package-archive":
            ext = "apk"
    if not ext:
        ext = "bin"

    media_type = _classify_media_type(ext, ctype)
    title = Path(fname).stem or "File"
    stream_url, dl_url, exp = _register_token(base_url, final_url, hdrs, title, ext)
    type_label = {
        "video": "Video",
        "audio": "Audio",
        "image": "Image",
        "document": "Document",
        "archive": "Archive",
        "file": "File",
    }.get(media_type, "File")
    return {
        "title": title,
        "site": urlsplit(url).hostname or "Direct Link",
        "media_type": media_type,
        "file_ext": ext,
        "mime_type": ctype or (mimetypes.guess_type(f"a.{ext}")[0] or "application/octet-stream"),
        "duration": 0,
        "thumbnail": "",
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": [
            {
                "format_id": "direct",
                "label": f"Original {type_label} ({ext.upper()})",
                "ext": ext,
                "size": _fmt_size(clen),
                "kind": "combined",
                "direct_url": final_url,
                "stream_url": stream_url,
                "download_url": dl_url,
                "expires_at": exp,
                "expires_in": DL_EXPIRE_SECONDS,
            }
        ],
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
    is_hls: bool = False,
    proxy_segments: bool = False,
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
        if len(_tokens) >= 250:
            now_t = int(time.time())
            expired_k = [k for k, v in _tokens.items() if int(v.get("expires_at") or 0) <= now_t]
            for k in expired_k:
                _tokens.pop(k, None)
            while len(_tokens) >= 250:
                _tokens.pop(next(iter(_tokens)), None)
        _tokens[token] = {
            "url": direct_url,
            "headers": clean_headers,
            "title": title,
            "ext": ext or "mp4",
            "proxy_segments": bool(proxy_segments),
            "created_at": now,
            "expires_at": exp,
        }
        if len(_tokens) > DL_MAX_TOKENS:
            oldest = sorted(_tokens.items(), key=lambda kv: kv[1].get("created_at", 0))
            for old_t, _ in oldest[: len(_tokens) - DL_MAX_TOKENS]:
                _tokens.pop(old_t, None)

    clean_ext = re.sub(r"[^a-zA-Z0-9]", "", ext or "mp4").lower() or "mp4"
    if is_hls:
        stream_url = f"{base_url}/dl/hls/{token}?exp={exp}&sig={sig}"
        download_url = f"{base_url}/dl/stream/{token}.{clean_ext}?exp={exp}&sig={sig}&download=1"
    else:
        stream_url = f"{base_url}/dl/stream/{token}.{clean_ext}?exp={exp}&sig={sig}"
        download_url = f"{stream_url}&download=1"
    return stream_url, download_url, exp


def _validate_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        raise HTTPException(400, "Please paste a valid link.")
    # Extract first URL if user pasted full share text (e.g. Douyin / RedNote / Kuaishou / TikTok captions)
    m_url = re.search(r"""https?://[^\s<>"'\]\)）}]+""", u, re.IGNORECASE)
    if m_url:
        u = m_url.group(0).rstrip(".,;:!?，。；：！？")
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

    # Enable Chrome TLS impersonation (fixes TikTok & Cloudflare-protected sites)
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        opts["impersonate"] = ImpersonateTarget("chrome")
    except Exception:
        pass

    # YouTube: prefer android_vr / tv_embedded + deno JS runtime + cookies if configured
    if "youtube.com" in url.lower() or "youtu.be" in url.lower():
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["android_vr", "tv_embedded", "web"],
            }
        }
        try:
            js_rt = yt_streams._resolve_js_runtimes()
            if js_rt:
                opts["js_runtimes"] = js_rt
                opts["remote_components"] = ["ejs:github"]
        except Exception:
            pass
        cookie_path = cookies_vault.get_cookie_file("youtube") or (
            yt_streams._resolve_cookie_file() if hasattr(yt_streams, "_resolve_cookie_file") else None
        )
        if cookie_path:
            opts["cookiefile"] = cookie_path
    else:
        site_ck = cookies_vault.get_cookie_file_for_url(url)
        if site_ck:
            opts["cookiefile"] = site_ck

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        if opts.get("proxy") and _is_proxy_error(exc):
            _mark_proxy_dead(exc)
            opts.pop("proxy", None)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        else:
            raise
    if True:
        if not isinstance(info, dict):
            raise HTTPException(422, "Could not extract media information from this link.")
        if info.get("_type") == "playlist" and info.get("entries"):
            first = next((e for e in info["entries"] if isinstance(e, dict)), None)
            if first:
                info = first
        gc.collect()
        return info


def _build_qualities(info: dict[str, Any], base_url: str, title: str) -> list[dict[str, Any]]:
    """
    Build clean quality list with original direct_url + 1-hour signed stream_url.
    - Strictly prefers direct progressive HTTP/HTTPS MP4 over HLS (.m3u8) (fixes Pinterest!).
    - Prefers H.264 (avc1) over HEVC/ByteVC1 at the same resolution (fixes TikTok playback!).
    - Marks true HLS formats with ext='m3u8' and kind='hls' so Android downloads segments cleanly.
    """
    formats = info.get("formats") or []
    top_headers = info.get("http_headers") or {}
    direct_by_h: dict[int, dict[str, Any]] = {}
    hls_by_h: dict[int, dict[str, Any]] = {}
    video_by_h: dict[int, dict[str, Any]] = {}
    best_audio: dict[str, Any] | None = None

    for f in formats:
        if not isinstance(f, dict):
            continue
        f_url = str(f.get("url") or "")
        if not f_url or not f_url.startswith("http"):
            continue
        proto = str(f.get("protocol") or "").lower()
        is_hls = proto.startswith("m3u8") or ".m3u8" in f_url.split("?")[0].lower()
        is_dash = "dash" in proto or ".mpd" in f_url.split("?")[0].lower()
        if is_dash:
            continue

        vcodec = str(f.get("vcodec") or "").lower()
        acodec = str(f.get("acodec") or "").lower()
        height = int(f.get("height") or 0)
        ext = "m3u8" if is_hls else str(f.get("ext") or "mp4").lower()
        size = f.get("filesize") or f.get("filesize_approx") or 0
        tbr = float(f.get("tbr") or f.get("vbr") or f.get("abr") or 0)
        f_headers = f.get("http_headers") or top_headers
        is_h264 = ("avc" in vcodec) or ("h264" in vcodec) or (vcodec in ("", "unknown"))

        entry = {
            "format_id": str(f.get("format_id") or ""),
            "height": height,
            "ext": ext,
            "size": _fmt_size(size),
            "size_bytes": int(size or 0),
            "tbr": tbr,
            "direct_url": f_url,
            "headers": f_headers,
            "is_hls": is_hls,
            "is_h264": is_h264,
        }

        has_video = vcodec not in ("none",)
        has_audio = acodec not in ("none",)

        # Pinterest / TikTok progressive MP4s sometimes omit acodec metadata even though they are muxed MP4s
        is_direct_mp4 = (not is_hls) and (ext == "mp4") and (proto in ("http", "https", ""))
        if not is_hls and ((has_video and has_audio) or (is_direct_mp4 and has_video and acodec == "")):
            cur = direct_by_h.get(height)
            is_better = cur is None or (
                (cur["ext"] != "mp4" and ext == "mp4")
                or (cur["ext"] == ext and not cur["is_h264"] and is_h264)
                or (cur["ext"] == ext and cur["is_h264"] == is_h264 and tbr > cur["tbr"])
            )
            if is_better:
                direct_by_h[height] = entry
        elif is_hls and has_video:
            cur = hls_by_h.get(height)
            if cur is None or tbr > cur["tbr"]:
                hls_by_h[height] = entry
        elif (not is_hls) and has_video and height > 0:
            cur = video_by_h.get(height)
            if cur is None or (cur["ext"] != "mp4" and ext == "mp4") or (cur["ext"] == ext and tbr > cur["tbr"]):
                video_by_h[height] = entry
        elif (not is_hls) and has_audio:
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

    # 1. Direct progressive MP4/WEBM (highest priority — plays & downloads cleanly everywhere!)
    for h in sorted(direct_by_h.keys(), reverse=True):
        item = direct_by_h[h]
        label = f"{h}p" if h > 0 else "Best MP4"
        _add(item, label, "combined")

    # 2. Direct video-only MP4 (e.g. Pinterest progressive MP4 when yt-dlp flags acodec=none)
    for h in sorted(video_by_h.keys(), reverse=True):
        if h in direct_by_h or h < 360:
            continue
        item = video_by_h[h]
        _add(item, f"{h}p (MP4)", "video")
        if len(qualities) >= 6:
            break

    # 3. HLS (.m3u8) fallback ONLY for resolutions without direct MP4 (or if no direct MP4 existed)
    for h in sorted(hls_by_h.keys(), reverse=True):
        if h in direct_by_h or h in video_by_h:
            continue
        item = hls_by_h[h]
        label = f"{h}p (HLS)" if h > 0 else "Auto (HLS)"
        _add(item, label, "hls")
        if len(qualities) >= 6:
            break

    # 4. Fallback to top-level info["url"] if formats list yielded nothing
    if not qualities and info.get("url") and str(info["url"]).startswith("http"):
        u = str(info["url"])
        is_hls = ".m3u8" in u.split("?")[0].lower()
        ext = "m3u8" if is_hls else str(info.get("ext") or "mp4")
        stream_url, dl_url, exp = _register_token(base_url, u, top_headers, title, ext)
        qualities.append({
            "format_id": str(info.get("format_id") or "best"),
            "label": f"{info.get('height')}p" if info.get("height") else "Best Quality",
            "ext": ext,
            "size": _fmt_size(info.get("filesize") or info.get("filesize_approx")),
            "kind": "hls" if is_hls else "combined",
            "direct_url": u,
            "stream_url": stream_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    # 5. Audio-only option
    if best_audio:
        _add(best_audio, "Audio Only", "audio")

    return qualities

_XH_HOST_RE = re.compile(r"(^|\.)xhamster\d*\.(com|desi|one|tv|xxx|live|porn|sex)$", re.IGNORECASE)
_XH_M3U8_RE = re.compile(r'https://[^"\'<>\s]*?_TPL_\.(?:h264|av1)\.mp4\.m3u8[^"\'<>\s]*')



def _is_mydesi_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return "mydesi" in host


def _is_pornoxo_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return "pornoxo" in host


def _parse_html_player_sources(page_html: str, page_url: str) -> dict[str, Any] | None:
    """
    Extract video qualities from HTML5 / JS / KVS / ahcdn players:
    - data-sources JSON (Mydesi, custom HTML5 players)
    - data-src / <source src> / <video src>
    - ahcdn.com HLS (.m3u8) & MP4 streams (Pornoxo & mirrors)
    - KVS flashvars (video_url / video_alt_url / video_alt_url2) & JS sources arrays
    - Generic embedded .m3u8 / .mp4 URLs in scripts
    """
    import html as _html
    import json as _json

    if not page_html:
        return None

    parsed = urlsplit(page_url)
    origin = f"{parsed.scheme}://{parsed.netloc}/" if parsed.scheme and parsed.netloc else ""

    title = ""
    m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.IGNORECASE | re.DOTALL)
    if m_h1:
        title = re.sub(r"<[^>]+>", "", _html.unescape(m_h1.group(1))).strip()
    if not title:
        m_og = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', page_html, re.IGNORECASE)
        if m_og:
            title = _html.unescape(m_og.group(1)).strip()
    if not title:
        m_t = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
        if m_t:
            title = _html.unescape(m_t.group(1)).strip()
    if title:
        title = re.sub(r"\s*[–—|-]\s*(?:Mydesi\d*\.net|Pornoxo\d*\.com|Pornoxo)\s*$", "", title, flags=re.IGNORECASE).strip()
    title = title or "Video"

    thumb = ""
    for pat in (
        r'data-poster=["\']([^"\']+)["\']',
        r'\bposter=["\']([^"\']+)["\']',
        r'preview_url\s*[:=]\s*["\']([^"\']+)["\']',
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    ):
        mt = re.search(pat, page_html, re.IGNORECASE)
        if mt:
            cand_t = _html.unescape(mt.group(1).strip()).replace("\\/", "/")
            if cand_t.startswith("//"):
                cand_t = "https:" + cand_t
            if cand_t.startswith(("http://", "https://")):
                thumb = cand_t
                break

    raw_sources: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add_src(lbl: str, u: str) -> None:
        u = _html.unescape((u or "").strip()).replace("\\/", "/")
        if u.startswith("//"):
            u = "https:" + u
        if not u.startswith(("http://", "https://")):
            return
        low = u.lower()
        if any(bad in low for bad in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".vtt", ".srt", "/seg-", "thumb", "sprite", "preview.mp4")):
            return
        if u in seen_urls:
            return
        seen_urls.add(u)
        raw_sources.append((lbl.strip(), u))

    # 1. data-sources="[{&quot;label&quot;:&quot;HD&quot;,&quot;src&quot;:&quot;https://...mp4&quot;},...]"
    for m_ds in re.finditer(r'data-sources=["\'](\[.*?\])["\']', page_html, re.IGNORECASE | re.DOTALL):
        try:
            arr = _json.loads(_html.unescape(m_ds.group(1)))
            if isinstance(arr, list):
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    u = str(item.get("src") or item.get("file") or item.get("url") or "").strip()
                    lbl = str(item.get("label") or item.get("quality") or item.get("res") or "").strip()
                    _add_src(lbl, u)
        except Exception:
            continue

    # 2. HTML5 data-src / <source> / <video>
    for pat in (
        r'data-src=["\']((?:https?:)?//[^"\']+\.(?:mp4|m3u8|webm)(?:\?[^"\']*)?)["\']',
        r'<source[^>]+src=["\']((?:https?:)?//[^"\']+\.(?:mp4|m3u8|webm)(?:\?[^"\']*)?)["\']',
        r'<video[^>]+src=["\']((?:https?:)?//[^"\']+\.(?:mp4|m3u8|webm)(?:\?[^"\']*)?)["\']',
    ):
        for m in re.finditer(pat, page_html, re.IGNORECASE):
            _add_src("", m.group(1))

    # 3. JS-unescaped scan for ahcdn.com HLS/MP4, KVS flashvars, JWPlayer/VideoJS sources, & embedded .m3u8
    js_html = page_html.replace("\\/", "/")

    # 3a. JS object sources: {src/file/url: "https://...", label/res/title: "720p"}
    for m_obj in re.finditer(
        r'\{[^{}]{0,260}?(?:"(?:src|file|url|video_url)"|\b(?:src|file|url|video_url))\s*:\s*["\']((?:https?:)?//[^"\']+\.(?:m3u8|mp4|webm)[^"\']*)["\'][^{}]{0,160}?\}',
        js_html,
        re.IGNORECASE,
    ):
        blk = m_obj.group(0)
        u = m_obj.group(1)
        ml = re.search(r'(?:"(?:label|res|quality|title)"|\b(?:label|res|quality|title))\s*:\s*["\']([^"\']{1,24})["\']', blk, re.IGNORECASE)
        _add_src(ml.group(1) if ml else "", u)

    # 3b. KVS player flashvars: video_url, video_alt_url, video_alt_url2, video_alt_url3
    for m_kvs in re.finditer(
        r'\b(video(?:_alt)?_url\d*)\s*[:=]\s*["\']((?:https?:)?//[^"\']+)["\']',
        js_html,
        re.IGNORECASE,
    ):
        key_name = m_kvs.group(1).lower()
        u = m_kvs.group(2)
        if ".m3u8" in u.lower() or ".mp4" in u.lower() or "ahcdn.com" in u.lower():
            lbl = ""
            m_txt = re.search(rf'{re.escape(key_name)}_text\s*[:=]\s*["\']([^"\']{{1,20}})["\']', js_html, re.IGNORECASE)
            if m_txt:
                lbl = m_txt.group(1)
            _add_src(lbl, u)

    # 3c. Explicit ahcdn.com HLS (.m3u8) and MP4 URLs (Pornoxo / AhCDN)
    for m_ah in re.finditer(
        r'((?:https?:)?//[a-z0-9.-]*ahcdn\.com/[^"\'\s<>\\]+?(?:\.m3u8|\.mp4)(?:\?[^"\'\s<>\\]*)?)',
        js_html,
        re.IGNORECASE,
    ):
        u = m_ah.group(1)
        if ".m3u8" in u.lower():
            _add_src("HLS Auto", u)
        elif "/media=hls" not in u.lower():
            _add_src("", u)

    # 3d. Generic embedded HLS .m3u8 playlists in page scripts
    if not raw_sources:
        for m_hls in re.finditer(
            r'((?:https?:)?//[^"\'\s<>\\]+\.m3u8(?:\?[^"\'\s<>\\]*)?)',
            js_html,
            re.IGNORECASE,
        ):
            _add_src("HLS Auto", m_hls.group(1))

    if not raw_sources:
        return None

    return {
        "title": title,
        "thumbnail": thumb,
        "origin": origin,
        "sources": raw_sources,
    }


def _extract_html_player_sources(url: str, base_url: str) -> dict[str, Any] | None:
    parsed_u = urlsplit(url)
    origin = f"{parsed_u.scheme}://{parsed_u.netloc}/" if parsed_u.scheme and parsed_u.netloc else ""
    fetch_hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if origin:
        fetch_hdrs["Referer"] = origin
    page_html = _http_get_text(url, fetch_hdrs, timeout=22)
    parsed_data = _parse_html_player_sources(page_html, url)
    if not parsed_data:
        return None

    title = parsed_data["title"]
    thumb = parsed_data["thumbnail"]
    origin = parsed_data["origin"] or origin
    host = (parsed_u.hostname or "Web").lower()
    if "mydesi" in host:
        site = "Mydesi"
    elif "pornoxo" in host:
        site = "Pornoxo"
    else:
        site = host.replace("www.", "").split(".")[0].capitalize()

    stream_hdrs: dict[str, str] = {
        "User-Agent": fetch_hdrs["User-Agent"],
        "Referer": url,
    }
    if origin:
        stream_hdrs["Origin"] = origin.rstrip("/")

    qualities: list[dict[str, Any]] = []
    for idx, (lbl, media_url) in enumerate(parsed_data["sources"]):
        low_m = media_url.lower()
        is_hls = ".m3u8" in low_m
        is_ahcdn = "ahcdn.com" in low_m
        ext = "m3u8" if is_hls else ("webm" if ".webm" in low_m else "mp4")
        kind = "hls" if is_hls else "combined"
        height = 0
        mh = re.search(r"(\d{3,4})p", (lbl + " " + media_url).lower())
        if mh:
            height = int(mh.group(1))
        elif lbl.upper() == "HD":
            height = 720
        elif lbl.upper() == "SD":
            height = 480
        label = lbl or (f"{height}p" if height else ("HLS Auto" if is_hls else "MP4"))
        s_url, dl_url, exp = _register_token(
            base_url,
            media_url,
            stream_hdrs,
            title,
            "mp4" if is_hls else ext,
            is_hls=is_hls,
            proxy_segments=is_ahcdn or is_hls,
        )
        qualities.append({
            "format_id": f"html_{idx}_{re.sub(r'[^a-z0-9]+', '_', label.lower()).strip('_') or 'v'}",
            "label": f"{label} ({ext.upper()})" if (not is_hls and ext.upper() not in label.upper()) else label,
            "height": height,
            "ext": ext,
            "size": "",
            "kind": kind,
            "direct_url": s_url if (is_ahcdn or is_hls) else media_url,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    return {
        "title": title,
        "site": site,
        "media_type": "video",
        "file_ext": qualities[0]["ext"] if qualities else "mp4",
        "duration": 0,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }


def _is_xhamster_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return bool(_XH_HOST_RE.search(host)) or "xhamster" in host


def _http_get_text(url: str, headers: dict[str, str], timeout: int = 22) -> str:
    """Fetch HTML/M3U8 with Chrome TLS impersonation (curl_cffi) + optional DL_PROXY (auto-direct fallback)."""
    proxy = _proxy_url()
    try:
        resp = _cffi_request(
            "get",
            url,
            headers=headers,
            impersonate="chrome",
            timeout=timeout,
            allow_redirects=True,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        return resp.text
    except ImportError:
        req = urllib.request.Request(url, headers=headers, method="GET")
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            with opener.open(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="ignore")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", errors="ignore")


def _http_get_text_with_url(url: str, headers: dict[str, str], timeout: int = 22) -> tuple[str, str]:
    """Fetch text and return (body, final_url) using curl_cffi Chrome impersonation + optional DL_PROXY (auto-direct fallback)."""
    proxy = _proxy_url()
    try:
        resp = _cffi_request(
            "get",
            url,
            headers=headers,
            impersonate="chrome",
            timeout=timeout,
            allow_redirects=True,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        return resp.text, str(resp.url or url)
    except ImportError:
        req = urllib.request.Request(url, headers=headers, method="GET")
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            with opener.open(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="ignore"), str(r.geturl() or url)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", errors="ignore"), str(r.geturl() or url)


def _extract_xhamster_fallback(url: str, base_url: str) -> dict[str, Any]:
    """
    Zero-storage xHamster extractor modeled on EchterAlsFake/unofficial-api-for-xhamster.
    Uses curl_cffi Chrome impersonation + DL_PROXY to extract direct MP4 and HLS (.m3u8) URLs.
    """
    xh_headers = {
        "Referer": "https://www.xhamster.com/",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    xh_ck = cookies_vault.get_cookie_header("xhamster")
    if xh_ck:
        xh_headers["Cookie"] = xh_ck
    html = _http_get_text(url, xh_headers)

    initials: dict[str, Any] = {}
    m_init = re.search(r"window\.initials\s*=\s*(\{.*?\})\s*;\s*</script>", html, re.DOTALL)
    if m_init:
        try:
            initials = json.loads(m_init.group(1))
        except Exception:
            initials = {}

    video_model = initials.get("videoModel") if isinstance(initials, dict) else {}
    if not isinstance(video_model, dict):
        video_model = {}

    title = str(video_model.get("title") or "").strip()
    if not title:
        mt = re.search(r"""<meta\s+property=["']og:title["']\s+content=["'](.*?)["']""", html, re.IGNORECASE)
        title = mt.group(1).strip() if mt else "xHamster Video"
    duration = int(video_model.get("duration") or 0)
    thumb = str(video_model.get("thumbURL") or "")
    if not thumb:
        mth = re.search(r"""<meta\s+property=["']og:image["']\s+content=["'](.*?)["']""", html, re.IGNORECASE)
        thumb = mth.group(1).strip() if mth else ""

    qualities: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add_q(fid: str, label: str, ext: str, direct_u: str) -> None:
        u = (direct_u or "").replace("\\/", "/").strip()
        if not u.startswith("http") or u in seen:
            return
        seen.add(u)
        stream_u, dl_u, exp = _register_token(base_url, u, xh_headers, title, ext)
        qualities.append({
            "format_id": fid,
            "label": label,
            "ext": ext,
            "size": "",
            "kind": "combined",
            "direct_url": u,
            "stream_url": stream_u,
            "download_url": dl_u,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    # 1. Direct MP4 qualities from xplayerSettings.sources.standard.h264 (best for Download & Play)
    xp = initials.get("xplayerSettings") if isinstance(initials, dict) else {}
    sources = xp.get("sources") if isinstance(xp, dict) else {}
    if isinstance(sources, dict):
        std = sources.get("standard")
        if isinstance(std, dict):
            h264_list = std.get("h264") or std.get("mp4") or []
            if isinstance(h264_list, list):
                def _q_sort(item: Any) -> int:
                    if not isinstance(item, dict):
                        return 0
                    qm = re.search(r"(\d+)", str(item.get("quality") or item.get("label") or "0"))
                    return int(qm.group(1)) if qm else 0
                for item in sorted(h264_list, key=_q_sort, reverse=True):
                    if not isinstance(item, dict):
                        continue
                    u = str(item.get("url") or item.get("fallback") or "")
                    lbl = str(item.get("label") or item.get("quality") or "MP4")
                    _add_q(f"xh_mp4_{lbl}", f"{lbl} (MP4)", "mp4", u)

        # 2. HLS (.m3u8) master URL from xplayerSettings.sources.hls
        hls = sources.get("hls")
        if isinstance(hls, dict):
            for codec in ("h264", "av1"):
                cobj = hls.get(codec)
                if isinstance(cobj, dict) and cobj.get("url"):
                    _add_q(f"xh_hls_{codec}", f"HLS Auto ({codec.upper()})", "m3u8", str(cobj["url"]))

    # 3. <link rel="preload" href="...m3u8"> and regex fallbacks (same as unofficial-api-for-xhamster)
    m_pre = re.search(r'<link[^>]+rel=["\']preload["\'][^>]+href=["\']([^"\']+\.m3u8[^"\']*)["\']', html, re.IGNORECASE)
    if m_pre:
        _add_q("xh_preload", "HLS Auto (Best)", "m3u8", m_pre.group(1))

    m_tpl = _XH_M3U8_RE.search(html)
    if m_tpl:
        _add_q("xh_tpl", "HLS Stream", "m3u8", m_tpl.group(0))

    if not qualities:
        m_broad = re.search(r'https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*', html)
        if m_broad:
            _add_q("xh_m3u8", "HLS Stream", "m3u8", m_broad.group(0))

    if not qualities:
        raise HTTPException(422, "Could not extract xHamster video streams. Verify DL_PROXY is active in Render.")

    return {
        "title": title,
        "site": "xHamster",
        "duration": duration,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }




def _is_tiktok_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return "tiktok.com" in host


def _is_telegram_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in ("t.me", "telegram.me", "telegram.dog") or host.endswith(".t.me")


_TERABOX_DOMAINS = (
    "terabox.com", "teraboxapp.com", "1024tera.com", "1024terabox.com",
    "teraboxlink.com", "terasharelink.com", "4funbox.com", "mirrobox.com",
    "nephobox.com", "freeterabox.com", "momerybox.com", "tibibox.com",
)


def _is_terabox_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in _TERABOX_DOMAINS)


_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)


def _extract_balanced_json(text: str, marker: str) -> Any:
    """Locate `marker` in HTML and parse the balanced JSON object following it."""
    idx = text.find(marker)
    if idx < 0:
        return None
    start = text.find("{", idx + len(marker))
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    end = -1
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
    if end <= start:
        return None
    raw = text[start:end]
    # RedNote / Vue SSR state occasionally embeds bare `undefined`
    raw = re.sub(r":\s*undefined\b", ":null", raw)
    return json.loads(raw)


def _direct_get_text_with_url(url: str, headers: dict[str, str], timeout: int = 20) -> tuple[str, str]:
    """Fetch HTML/JSON directly first (no proxy overhead), then fall back to proxy if blocked."""
    try:
        r = _cffi_request("GET", url, use_proxy=False, headers=headers, timeout=timeout, allow_redirects=True)
        if 200 <= r.status_code < 400 and r.text:
            return r.text, str(getattr(r, "url", "") or url)
    except Exception:
        pass
    return _http_get_text_with_url(url, headers, timeout=timeout)


def _is_douyin_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(h in host for h in ("douyin.com", "iesdouyin.com"))


def _is_rednote_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(h in host for h in ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com"))


def _is_kuaishou_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(h in host for h in ("kuaishou.com", "gifshow.com", "chenzhongtech.com", "kwai.com"))


def _resolve_tiktok_shortlink(url: str) -> tuple[str, str]:
    """Resolve vt.tiktok.com / vm.tiktok.com / tiktok.com/t/ short links to canonical URL + video_id."""
    vid_re = re.compile(r"/(?:video|photo)/(\d{15,22})")
    m = vid_re.search(url)
    if m:
        return url, m.group(1)

    resolved = url
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    for use_px in ((True, False) if _proxy_url() else (False,)):
        try:
            r = _cffi_request("GET", url, use_proxy=use_px, headers=hdrs, allow_redirects=True, timeout=14)
            final_u = str(getattr(r, "url", None) or url)
            if final_u.startswith("http"):
                resolved = final_u
                m2 = vid_re.search(resolved)
                if m2:
                    return resolved, m2.group(1)
                if r.text:
                    m3 = vid_re.search(r.text)
                    if m3:
                        return resolved, m3.group(1)
                break
        except Exception:
            continue
    return resolved, ""


def _extract_tiktok_tikwm(url: str, base_url: str) -> dict[str, Any]:
    """
    Multi-tier watermark-free HD TikTok extractor (0 MB server disk, India-ISP-safe):
    1. Resolves short links (vt.tiktok.com / vm.tiktok.com / tiktok.com/t/).
    2. Tier 1: TikWM POST + GET API with 1.15s rate-limit retry (direct + DL_PROXY).
    3. Tier 2: TikTok Mobile Feed API (/aweme/v1/feed/?aweme_id=...) when video_id is known.
    4. Tier 3: TikTok Web __UNIVERSAL_DATA_FOR_REHYDRATION__ / SIGI_STATE HTML scrape.
    All returned URLs route through Render signed stream proxy so ISP-blocked CDNs play smoothly.
    """
    resolved_url, video_id = _resolve_tiktok_shortlink(url)
    target_url = resolved_url or url

    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.tikwm.com",
        "Referer": "https://www.tikwm.com/",
    }

    payload: dict[str, Any] = {}
    proxy_modes = (False, True) if _proxy_url() else (False,)

    # --- Tier 1: TikWM POST + GET (with rate-limit retry) ---
    for use_px in proxy_modes:
        for method in ("POST", "GET"):
            for attempt in range(2):
                try:
                    if method == "POST":
                        r = _cffi_request(
                            "POST",
                            "https://www.tikwm.com/api/",
                            use_proxy=use_px,
                            headers=hdrs,
                            data={"url": target_url, "hd": "1"},
                            timeout=18,
                        )
                    else:
                        q_u = f"https://www.tikwm.com/api/?url={quote(target_url, safe='')}&hd=1"
                        r = _cffi_request(
                            "GET",
                            q_u,
                            use_proxy=use_px,
                            headers=hdrs,
                            timeout=18,
                        )
                    j = json.loads(r.text) if r.text else {}
                    if isinstance(j, dict) and j.get("code") == 0 and isinstance(j.get("data"), dict):
                        payload = j
                        break
                    msg = str(j.get("msg") or "").lower() if isinstance(j, dict) else ""
                    if attempt == 0 and ("limit" in msg or "second" in msg or j.get("code") == -1):
                        time.sleep(1.15)
                        continue
                    break
                except Exception:
                    break
            if payload:
                break
        if payload:
            break

    # --- Tier 2: TikTok Mobile Feed API (aweme/v1/feed) ---
    if not payload and video_id:
        feed_hosts = (
            "https://api16-normal-c-useast1a.tiktokv.com",
            "https://api22-normal-c-alisg.tiktokv.com",
        )
        feed_hdrs = {
            "User-Agent": "com.zhiliaoapp.musically/2023405030 (Linux; U; Android 13; en_US; Pixel 7; Build/TQ3A.230901.001)",
            "Accept": "application/json",
        }
        for host in feed_hosts:
            for use_px in ((True, False) if _proxy_url() else (False,)):
                try:
                    r = _cffi_request(
                        "GET",
                        f"{host}/aweme/v1/feed/?aweme_id={video_id}",
                        use_proxy=use_px,
                        headers=feed_hdrs,
                        timeout=15,
                    )
                    j = json.loads(r.text) if r.text else {}
                    aweme_list = j.get("aweme_list") if isinstance(j, dict) else None
                    if not isinstance(aweme_list, list):
                        continue
                    item = None
                    for cand in aweme_list:
                        if isinstance(cand, dict) and str(cand.get("aweme_id") or "") == video_id:
                            item = cand
                            break
                    if not item and aweme_list and isinstance(aweme_list[0], dict):
                        item = aweme_list[0]
                    if not isinstance(item, dict):
                        continue
                    vid_obj = item.get("video") if isinstance(item.get("video"), dict) else {}
                    play_urls = ((vid_obj.get("play_addr") or {}).get("url_list")) or []
                    dl_urls = ((vid_obj.get("download_addr") or {}).get("url_list")) or []
                    best_u = next((str(u) for u in play_urls if isinstance(u, str) and u.startswith("http")), "")
                    wm_u = next((str(u) for u in dl_urls if isinstance(u, str) and u.startswith("http")), "")
                    music_urls = (((item.get("music") or {}).get("play_url") or {}).get("url_list")) or []
                    music_u = next((str(u) for u in music_urls if isinstance(u, str) and u.startswith("http")), "")
                    cover_urls = ((vid_obj.get("origin_cover") or vid_obj.get("cover") or {}).get("url_list")) or []
                    cover_u = next((str(u) for u in cover_urls if isinstance(u, str) and u.startswith("http")), "")
                    if best_u or wm_u:
                        title_f = str(item.get("desc") or "TikTok Video").strip()[:120] or "TikTok Video"
                        dur_ms = int(vid_obj.get("duration") or 0)
                        dur_s = dur_ms // 1000 if dur_ms > 1000 else dur_ms
                        s_hdrs = {"User-Agent": hdrs["User-Agent"], "Referer": "https://www.tiktok.com/"}
                        qs_f: list[dict[str, Any]] = []
                        if best_u:
                            su, du, exp = _register_token(base_url, best_u, s_hdrs, title_f, "mp4")
                            qs_f.append({
                                "format_id": "tt_feed_hd",
                                "label": "HD No-Watermark",
                                "ext": "mp4",
                                "size": "",
                                "kind": "combined",
                                "direct_url": su,
                                "stream_url": su,
                                "download_url": du,
                                "expires_at": exp,
                                "expires_in": DL_EXPIRE_SECONDS,
                            })
                        if wm_u and wm_u != best_u:
                            su, du, exp = _register_token(base_url, wm_u, s_hdrs, title_f, "mp4")
                            qs_f.append({
                                "format_id": "tt_feed_wm",
                                "label": "Original MP4",
                                "ext": "mp4",
                                "size": "",
                                "kind": "combined",
                                "direct_url": su,
                                "stream_url": su,
                                "download_url": du,
                                "expires_at": exp,
                                "expires_in": DL_EXPIRE_SECONDS,
                            })
                        if music_u:
                            su, du, exp = _register_token(base_url, music_u, s_hdrs, title_f, "mp3")
                            qs_f.append({
                                "format_id": "tt_feed_audio",
                                "label": "Audio Only",
                                "ext": "mp3",
                                "size": "",
                                "kind": "audio",
                                "direct_url": su,
                                "stream_url": su,
                                "download_url": du,
                                "expires_at": exp,
                                "expires_in": DL_EXPIRE_SECONDS,
                            })
                        return {
                            "title": title_f,
                            "site": "TikTok",
                            "media_type": "video",
                            "file_ext": "mp4",
                            "duration": dur_s,
                            "thumbnail": cover_u,
                            "storage_mb": 0,
                            "expires_in": DL_EXPIRE_SECONDS,
                            "qualities": qs_f,
                        }
                except Exception:
                    continue

    # --- Tier 3: TikTok Web HTML rehydration scrape ---
    if not payload:
        try:
            tt_hdrs = {
                "User-Agent": hdrs["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.tiktok.com/",
            }
            tt_ck = cookies_vault.get_cookie_header("tiktok")
            if tt_ck:
                tt_hdrs["Cookie"] = tt_ck
            html = ""
            for use_px in ((True, False) if _proxy_url() else (False,)):
                try:
                    r_h = _cffi_request("GET", target_url, use_proxy=use_px, headers=tt_hdrs, allow_redirects=True, timeout=18)
                    if r_h.text and len(r_h.text) > 1000:
                        html = r_h.text
                        break
                except Exception:
                    continue
            if not html:
                html, _ = _direct_get_text_with_url(target_url, tt_hdrs, timeout=20)
            m_re = re.search(
                r"""<script[^>]+id=["']__UNIVERSAL_DATA_FOR_REHYDRATION__["'][^>]*>(.*?)</script>""",
                html,
                re.DOTALL | re.IGNORECASE,
            )
            if m_re:
                uni = json.loads(m_re.group(1))
                scope = uni.get("__DEFAULT_SCOPE__") if isinstance(uni, dict) else {}
                detail = scope.get("webapp.video-detail") if isinstance(scope, dict) else {}
                item = ((detail.get("itemInfo") or {}).get("itemStruct")) if isinstance(detail, dict) else None
                if isinstance(item, dict):
                    vid = item.get("video") if isinstance(item.get("video"), dict) else {}
                    play_u = str(vid.get("playAddr") or vid.get("downloadAddr") or "").strip()
                    if not play_u and isinstance(vid.get("bitrateInfo"), list):
                        for bi in vid["bitrateInfo"]:
                            ulist = ((bi.get("PlayAddr") or {}).get("UrlList")) if isinstance(bi, dict) else None
                            if isinstance(ulist, list) and ulist:
                                play_u = str(ulist[0] or "").strip()
                                if play_u.startswith("http"):
                                    break
                    if play_u.startswith("http"):
                        title_h = str(item.get("desc") or "TikTok Video").strip()[:120] or "TikTok Video"
                        thumb_h = str(vid.get("cover") or vid.get("originCover") or "")
                        s_hdrs = {"User-Agent": hdrs["User-Agent"], "Referer": "https://www.tiktok.com/"}
                        if tt_ck:
                            s_hdrs["Cookie"] = tt_ck
                        s_u, d_u, exp = _register_token(base_url, play_u, s_hdrs, title_h, "mp4")
                        return {
                            "title": title_h,
                            "site": "TikTok",
                            "media_type": "video",
                            "file_ext": "mp4",
                            "duration": int(vid.get("duration") or 0),
                            "thumbnail": thumb_h,
                            "storage_mb": 0,
                            "expires_in": DL_EXPIRE_SECONDS,
                            "qualities": [{
                                "format_id": "tt_web_hd",
                                "label": "HD MP4",
                                "ext": "mp4",
                                "size": "",
                                "kind": "combined",
                                "direct_url": s_u,
                                "stream_url": s_u,
                                "download_url": d_u,
                                "expires_at": exp,
                                "expires_in": DL_EXPIRE_SECONDS,
                            }],
                        }
        except Exception as tt_html_err:
            logger.warning("TikTok HTML rehydration fallback failed: %s", tt_html_err)
        raise RuntimeError("TikWM, TikTok feed API, and web fallback returned no data")

    d = payload["data"]
    title = str(d.get("title") or "TikTok Video").strip()
    duration = int(d.get("duration") or 0)

    def _abs(u: Any) -> str:
        s = str(u or "").strip()
        if s.startswith("//"):
            return "https:" + s
        if s.startswith("/"):
            return "https://www.tikwm.com" + s
        return s

    thumb = _abs(d.get("cover") or d.get("origin_cover") or "")
    stream_hdrs = {
        "User-Agent": hdrs["User-Agent"],
        "Referer": "https://www.tiktok.com/",
    }

    qualities: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(fid: str, label: str, ext: str, u: Any, size_bytes: Any, kind: str = "combined") -> None:
        su = _abs(u)
        if not su.startswith("http") or su in seen:
            return
        seen.add(su)
        s_url, dl_url, exp = _register_token(base_url, su, stream_hdrs, title, ext)
        # Use Render proxy URL for direct_url too so Indian ISPs never block tiktokcdn.com
        qualities.append({
            "format_id": fid,
            "label": label,
            "ext": ext,
            "size": _fmt_size(size_bytes),
            "kind": kind,
            "direct_url": s_url,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    images = d.get("images")
    if isinstance(images, list) and images:
        for idx, img_u in enumerate(images[:12]):
            _add(f"tt_img_{idx}", f"Photo {idx + 1}", "jpg", img_u, 0, kind="image")
    _add("tt_hd", "HD No-Watermark", "mp4", d.get("hdplay"), d.get("hd_size"))
    _add("tt_sd", "Standard MP4", "mp4", d.get("play"), d.get("size"))
    _add("tt_wm", "Original MP4", "mp4", d.get("wmplay"), d.get("wm_size"))
    _add("tt_audio", "Audio Only", "mp3", d.get("music"), 0, kind="audio")

    if not qualities:
        raise RuntimeError("No TikTok video or photo URLs found")

    first_ext = str(qualities[0].get("ext") or "mp4")
    return {
        "title": title,
        "site": "TikTok",
        "media_type": _classify_media_type(first_ext, ""),
        "file_ext": first_ext,
        "duration": duration,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }

def _extract_telegram_embed(url: str, base_url: str) -> dict[str, Any]:
    """Extract direct MP4/photo from public Telegram post links (t.me/channel/id)."""
    clean = url.split("?")[0].rstrip("/")
    parsed = urlsplit(clean)
    parts = [seg for seg in parsed.path.split("/") if seg]
    candidate_urls = [f"{clean}?embed=1&single=1", f"{clean}?embed=1"]
    if len(parts) == 2 and parts[0].lower() not in ("s", "c", "joinchat", "addlist"):
        candidate_urls.append(f"https://t.me/s/{parts[0]}/{parts[1]}")

    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://t.me/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    vid_url = ""
    img_urls: list[str] = []
    title = "Telegram Media"
    thumb = ""

    for cand in candidate_urls:
        try:
            html, _ = _direct_get_text_with_url(cand, hdrs, timeout=18)
        except Exception:
            continue
        if not html:
            continue
        m_title = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', html, re.DOTALL | re.IGNORECASE)
        if m_title and title == "Telegram Media":
            t_clean = re.sub(r"<[^>]+>", " ", m_title.group(1)).strip()
            t_clean = re.sub(r"\s+", " ", t_clean)[:100]
            if t_clean:
                title = t_clean

        for pat in (
            r"""<video[^>]+src=["']([^"']+)["']""",
            r"""<source[^>]+src=["']([^"']+)["']""",
            r"""data-video=["']([^"']+)["']""",
            r"""https?://(?:cdn\d*\.)?telesco\.pe/file/[^"'<>\s]+\.mp4[^"'<>\s]*""",
            r"""https?://cdn[^"'<>\s]+\.mp4[^"'<>\s]*""",
        ):
            m_vid = re.search(pat, html, re.IGNORECASE)
            if m_vid:
                u = (m_vid.group(1) if m_vid.lastindex else m_vid.group(0)).replace("&amp;", "&").strip()
                if u.startswith("//"):
                    u = "https:" + u
                if u.startswith("http"):
                    vid_url = u
                    break

        if not thumb:
            m_th = re.search(
                r"""tgme_widget_message_video_thumb[^>]*background-image:url\(['"]?([^'")]+)['"]?\)""",
                html,
                re.IGNORECASE,
            )
            if m_th:
                thumb = m_th.group(1).replace("&amp;", "&").strip()

        if vid_url:
            break

        # Collect photos if this is an image post
        for m_ph in re.finditer(
            r"""tgme_widget_message_photo_wrap[^>]*background-image:url\(['"]?([^'")]+)['"]?\)""",
            html,
            re.IGNORECASE,
        ):
            pu = m_ph.group(1).replace("&amp;", "&").strip()
            if pu.startswith("//"):
                pu = "https:" + pu
            if pu.startswith("http") and pu not in img_urls:
                img_urls.append(pu)

    if vid_url:
        s_url, dl_url, exp = _register_token(base_url, vid_url, hdrs, title, "mp4")
        return {
            "title": title,
            "site": "Telegram",
            "media_type": "video",
            "file_ext": "mp4",
            "duration": 0,
            "thumbnail": thumb,
            "storage_mb": 0,
            "expires_in": DL_EXPIRE_SECONDS,
            "qualities": [{
                "format_id": "tg_mp4",
                "label": "Original MP4",
                "ext": "mp4",
                "size": "",
                "kind": "combined",
                "direct_url": vid_url,
                "stream_url": s_url,
                "download_url": dl_url,
                "expires_at": exp,
                "expires_in": DL_EXPIRE_SECONDS,
            }],
        }

    if img_urls:
        qualities: list[dict[str, Any]] = []
        for idx, pu in enumerate(img_urls[:10]):
            s_url, dl_url, exp = _register_token(base_url, pu, hdrs, title, "jpg")
            qualities.append({
                "format_id": f"tg_img_{idx}",
                "label": f"Photo {idx + 1}" if len(img_urls) > 1 else "Original Photo",
                "ext": "jpg",
                "size": "",
                "kind": "image",
                "direct_url": pu,
                "stream_url": s_url,
                "download_url": dl_url,
                "expires_at": exp,
                "expires_in": DL_EXPIRE_SECONDS,
            })
        return {
            "title": title,
            "site": "Telegram",
            "media_type": "image",
            "file_ext": "jpg",
            "duration": 0,
            "thumbnail": img_urls[0],
            "storage_mb": 0,
            "expires_in": DL_EXPIRE_SECONDS,
            "qualities": qualities,
        }

    raise RuntimeError("No public video/photo found in Telegram post (private channels or >20MB web embeds are restricted by Telegram).")


def _extract_douyin(url: str, base_url: str) -> dict[str, Any]:
    """Watermark-free Douyin extractor via iesdouyin share page window._ROUTER_DATA."""
    hdrs = {
        "User-Agent": _MOBILE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    dy_ck = cookies_vault.get_cookie_header("douyin")
    if dy_ck:
        hdrs["Cookie"] = dy_ck

    html, final_u = _direct_get_text_with_url(url, hdrs, timeout=20)
    aweme_id = ""
    for pat in (
        r"/(?:video|note|slides)/(\d{10,25})",
        r"[?&](?:modal_id|aweme_id|item_ids)=(\d{10,25})",
    ):
        m = re.search(pat, final_u) or re.search(pat, url)
        if m:
            aweme_id = m.group(1)
            break

    if aweme_id and "iesdouyin.com/share/" not in final_u:
        share_url = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
        try:
            html2, _ = _direct_get_text_with_url(share_url, hdrs, timeout=20)
            if html2 and ("_ROUTER_DATA" in html2 or "play_addr" in html2):
                html = html2
        except Exception:
            pass

    router_data = _extract_balanced_json(html, "window._ROUTER_DATA")
    item: dict[str, Any] = {}
    if isinstance(router_data, dict):
        loader = router_data.get("loaderData") or {}
        if isinstance(loader, dict):
            for v in loader.values():
                if not isinstance(v, dict):
                    continue
                res = v.get("videoInfoRes")
                if isinstance(res, dict) and isinstance(res.get("item_list"), list) and res["item_list"]:
                    if isinstance(res["item_list"][0], dict):
                        item = res["item_list"][0]
                        break

    title = str(item.get("desc") or "Douyin Video").strip()[:120] or "Douyin Video"
    duration = int((item.get("duration") or 0) // 1000) if int(item.get("duration") or 0) > 1000 else int(item.get("duration") or 0)
    thumb = ""
    video_obj = item.get("video") if isinstance(item.get("video"), dict) else {}
    cover_obj = video_obj.get("cover") if isinstance(video_obj.get("cover"), dict) else {}
    if isinstance(cover_obj.get("url_list"), list) and cover_obj["url_list"]:
        thumb = str(cover_obj["url_list"][0] or "")

    stream_hdrs = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://www.douyin.com/",
    }
    qualities: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(fid: str, label: str, ext: str, u: str, kind: str = "combined") -> None:
        u = (u or "").strip()
        if u.startswith("//"):
            u = "https:" + u
        if not u.startswith("http") or u in seen:
            return
        seen.add(u)
        s_url, dl_url, exp = _register_token(base_url, u, stream_hdrs, title, ext)
        qualities.append({
            "format_id": fid,
            "label": label,
            "ext": ext,
            "size": "",
            "kind": kind,
            "direct_url": u,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    play_addr = video_obj.get("play_addr") if isinstance(video_obj.get("play_addr"), dict) else {}
    url_list = play_addr.get("url_list") if isinstance(play_addr.get("url_list"), list) else []
    for idx, raw_u in enumerate(url_list[:3]):
        clean_u = str(raw_u or "").replace("/playwm/", "/play/")
        _add(f"dy_hd_{idx}", "HD No-Watermark" if idx == 0 else f"Mirror {idx + 1}", "mp4", clean_u, "combined")

    # Photo/image notes on Douyin
    images = item.get("images")
    if not qualities and isinstance(images, list):
        for idx, img in enumerate(images[:12]):
            if isinstance(img, dict) and isinstance(img.get("url_list"), list) and img["url_list"]:
                _add(f"dy_img_{idx}", f"Photo {idx + 1}", "jpg", str(img["url_list"][0]), "image")

    music = item.get("music") if isinstance(item.get("music"), dict) else {}
    m_play = music.get("play_url") if isinstance(music.get("play_url"), dict) else {}
    if isinstance(m_play.get("url_list"), list) and m_play["url_list"]:
        _add("dy_audio", "Audio Only", "mp3", str(m_play["url_list"][0]), "audio")

    if not qualities:
        raise RuntimeError("Could not extract Douyin media (upload Douyin cookies in Admin Panel if required).")

    first_ext = str(qualities[0].get("ext") or "mp4")
    return {
        "title": title,
        "site": "Douyin",
        "media_type": _classify_media_type(first_ext, ""),
        "file_ext": first_ext,
        "duration": duration,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }


def _extract_rednote(url: str, base_url: str) -> dict[str, Any]:
    """Watermark-free RedNote (Xiaohongshu) video & photo extractor (desktop + mobile H5)."""
    desktop_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    xhs_ck = cookies_vault.get_cookie_header("xiaohongshu") or cookies_vault.get_cookie_header("rednote")
    hdrs_mobile = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://www.xiaohongshu.com/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    hdrs = {
        "User-Agent": desktop_ua,
        "Referer": "https://www.xiaohongshu.com/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if xhs_ck:
        hdrs_mobile["Cookie"] = xhs_ck
        hdrs["Cookie"] = xhs_ck

    def _find_note_in_state(st: Any) -> dict[str, Any]:
        if not isinstance(st, dict):
            return {}
        # Desktop format: state.note.noteDetailMap[*].note
        note_sec = st.get("note")
        if isinstance(note_sec, dict):
            dmap = note_sec.get("noteDetailMap")
            if isinstance(dmap, dict):
                for v in dmap.values():
                    if isinstance(v, dict) and isinstance(v.get("note"), dict) and v["note"]:
                        return v["note"]
            if isinstance(note_sec.get("note"), dict) and note_sec["note"]:
                return note_sec["note"]
        # Mobile H5 format: state.noteData.data.noteData
        nd = st.get("noteData")
        if isinstance(nd, dict):
            d1 = nd.get("data")
            if isinstance(d1, dict) and isinstance(d1.get("noteData"), dict) and d1["noteData"]:
                return d1["noteData"]
            if isinstance(nd.get("noteData"), dict) and nd["noteData"]:
                return nd["noteData"]
        return {}

    html = ""
    final_u = url
    note: dict[str, Any] = {}
    # Try mobile H5 first (xhslink.com resolves cleanly on iPhone Safari UA without login wall), then desktop
    for try_hdrs in (hdrs_mobile, hdrs):
        try:
            h_txt, f_u = _direct_get_text_with_url(url, try_hdrs, timeout=20)
            if h_txt:
                html, final_u = h_txt, f_u
                for marker in ("window.__INITIAL_STATE__", "window.__INITIAL_SSR_STATE__"):
                    st = _extract_balanced_json(h_txt, marker)
                    found = _find_note_in_state(st)
                    if found:
                        note = found
                        break
            if note:
                break
        except Exception:
            continue

    # If still empty and we have a note ID, try /discovery/item/<id> preserving xsec_token
    if not note:
        m_id = re.search(r"/(?:explore|discovery/item|notes)/([A-Za-z0-9]{16,32})", final_u) or re.search(
            r"/(?:explore|discovery/item|notes)/([A-Za-z0-9]{16,32})", url
        )
        if m_id:
            q_part = urlsplit(final_u).query
            disc_u = f"https://www.xiaohongshu.com/discovery/item/{m_id.group(1)}" + (f"?{q_part}" if q_part else "")
            try:
                h2, _ = _direct_get_text_with_url(disc_u, hdrs_mobile, timeout=18)
                if h2:
                    html = h2
                    for marker in ("window.__INITIAL_STATE__", "window.__INITIAL_SSR_STATE__"):
                        st = _extract_balanced_json(h2, marker)
                        found = _find_note_in_state(st)
                        if found:
                            note = found
                            break
            except Exception:
                pass

    title = str(note.get("title") or note.get("desc") or "").strip()[:120]
    if not title:
        m_t = re.search(r"""<meta[^>]+(?:name|property)=["']og:title["'][^>]+content=["']([^"']+)["']""", html, re.IGNORECASE)
        title = (m_t.group(1).strip()[:120] if m_t else "") or "RedNote Media"

    stream_hdrs = {
        "User-Agent": hdrs["User-Agent"],
        "Referer": "https://www.xiaohongshu.com/",
    }
    qualities: list[dict[str, Any]] = []
    seen: set[str] = set()
    thumb = ""

    def _add(fid: str, label: str, ext: str, u: str, kind: str = "combined") -> None:
        u = (u or "").strip().replace("\u002F", "/").replace("&amp;", "&")
        if u.startswith("//"):
            u = "https:" + u
        if u.startswith("http://"):
            u = "https://" + u[7:]
        if not u.startswith("http") or u in seen:
            return
        seen.add(u)
        s_url, dl_url, exp = _register_token(base_url, u, stream_hdrs, title, ext)
        qualities.append({
            "format_id": fid,
            "label": label,
            "ext": ext,
            "size": "",
            "kind": kind,
            "direct_url": u,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    vid_obj = note.get("video") if isinstance(note.get("video"), dict) else {}
    consumer = vid_obj.get("consumer") if isinstance(vid_obj.get("consumer"), dict) else {}
    origin_key = str(consumer.get("originVideoKey") or "").strip().lstrip("/")
    if origin_key:
        _add("xhs_origin_bd", "Original HD No-Watermark", "mp4", f"https://sns-video-bd.xhscdn.com/{origin_key}")
        _add("xhs_origin_qc", "HD Mirror (QC)", "mp4", f"https://sns-video-qc.xhscdn.com/{origin_key}")
        _add("xhs_origin_hw", "HD Mirror (HW)", "mp4", f"https://sns-video-hw.xhscdn.com/{origin_key}")
    if vid_obj.get("url"):
        _add("xhs_vid_url", "Direct MP4", "mp4", str(vid_obj.get("url")))

    media = vid_obj.get("media") if isinstance(vid_obj.get("media"), dict) else {}
    stream = media.get("stream") if isinstance(media.get("stream"), dict) else {}
    for codec in ("h264", "h265", "av1"):
        arr = stream.get(codec)
        if isinstance(arr, list):
            for idx, st in enumerate(arr):
                if not isinstance(st, dict):
                    continue
                h = int(st.get("height") or 0)
                lbl = f"{h}p ({codec.upper()})" if h > 0 else f"HD ({codec.upper()})"
                if st.get("masterUrl"):
                    _add(f"xhs_{codec}_{idx}", lbl, "mp4", str(st["masterUrl"]))
                for b_idx, bu in enumerate(st.get("backupUrls") or []):
                    _add(f"xhs_{codec}_{idx}_b{b_idx}", f"{lbl} Mirror", "mp4", str(bu))

    # Image notes (or cover thumbnail)
    img_list = note.get("imageList") if isinstance(note.get("imageList"), list) else []
    for idx, im in enumerate(img_list[:15]):
        if not isinstance(im, dict):
            continue
        iu = str(im.get("urlDefault") or im.get("urlPre") or "")
        if not iu and isinstance(im.get("infoList"), list) and im["infoList"]:
            iu = str(im["infoList"][-1].get("url") or "")
        if iu and not thumb:
            thumb = iu.replace("http://", "https://")
        if not qualities and iu:
            _add(f"xhs_img_{idx}", f"Photo {idx + 1}", "jpg", iu, "image")

    # Fallback meta/CDN regex if __INITIAL_STATE__ was stripped
    if not qualities:
        m_v = re.search(r"""<meta[^>]+(?:name|property)=["']og:video["'][^>]+content=["']([^"']+)["']""", html, re.IGNORECASE)
        if m_v:
            _add("xhs_ogv", "HD MP4", "mp4", m_v.group(1))
    if not qualities:
        for idx, m_cdn in enumerate(re.finditer(r"""https?://sns-video-[a-z0-9-]+\.xhscdn\.com/[^"'<>\\\s]+""", html)):
            _add(f"xhs_cdn_{idx}", f"HD MP4" if idx == 0 else f"Mirror {idx + 1}", "mp4", m_cdn.group(0))
            if len(qualities) >= 3:
                break
    if not qualities:
        m_og_img = re.search(r"""<meta[^>]+(?:name|property)=["']og:image["'][^>]+content=["']([^"']+)["']""", html, re.IGNORECASE)
        if m_og_img:
            _add("xhs_ogi", "Original Photo", "jpg", m_og_img.group(1), "image")

    if not qualities:
        raise RuntimeError("Could not extract RedNote (Xiaohongshu) media. Try uploading RedNote cookies in Admin Panel.")

    first_ext = str(qualities[0].get("ext") or "mp4")
    return {
        "title": title,
        "site": "RedNote (Xiaohongshu)",
        "media_type": _classify_media_type(first_ext, ""),
        "file_ext": first_ext,
        "duration": 0,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }


def _extract_kuaishou(url: str, base_url: str) -> dict[str, Any]:
    """Watermark-free Kuaishou video & photo extractor via pageData / INIT_STATE / APOLLO_STATE."""
    hdrs = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://www.kuaishou.com/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    ks_ck = cookies_vault.get_cookie_header("kuaishou")
    if ks_ck:
        hdrs["Cookie"] = ks_ck

    html, final_u = _direct_get_text_with_url(url, hdrs, timeout=20)
    title = "Kuaishou Video"
    thumb = ""
    video_urls: list[str] = []
    image_urls: list[str] = []

    def _walk(obj: Any) -> None:
        nonlocal title, thumb
        if isinstance(obj, dict):
            if title == "Kuaishou Video":
                cap = obj.get("caption") or obj.get("title")
                if isinstance(cap, str) and cap.strip():
                    title = cap.strip()[:120]
            if not thumb:
                cv = obj.get("coverUrl") or obj.get("poster")
                if isinstance(cv, str) and cv.startswith("http"):
                    thumb = cv
            for k in ("srcNoMark", "photoUrl", "videoUrl", "playUrl"):
                v = obj.get(k)
                if isinstance(v, str) and v.startswith("http") and v not in video_urls:
                    video_urls.append(v)
            if isinstance(obj.get("mainMvUrls"), list):
                for mv in obj["mainMvUrls"]:
                    if isinstance(mv, dict) and isinstance(mv.get("url"), str) and mv["url"].startswith("http"):
                        if mv["url"] not in video_urls:
                            video_urls.append(mv["url"])
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(obj, list):
            for el in obj:
                if isinstance(el, (dict, list)):
                    _walk(el)

    for marker in ("window.pageData", "window.INIT_STATE", "window.__APOLLO_STATE__"):
        try:
            data = _extract_balanced_json(html, marker)
            if data:
                _walk(data)
        except Exception:
            pass

    # Fallback direct MP4 regex on Kuaishou CDNs
    if not video_urls:
        unescaped = html.replace("\\u002F", "/").replace("\\/", "/")
        for m in re.finditer(
            r"""https?://[^"'<>\s\\]*(?:kwimgs|kwaicdn|yximgs|kscdn)[^"'<>\s\\]*\.mp4[^"'<>\s\\]*""",
            unescaped,
            re.IGNORECASE,
        ):
            u = m.group(0).replace("&amp;", "&")
            if u not in video_urls:
                video_urls.append(u)
            if len(video_urls) >= 3:
                break

    stream_hdrs = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://www.kuaishou.com/",
    }
    qualities: list[dict[str, Any]] = []
    for idx, vu in enumerate(video_urls[:4]):
        s_url, dl_url, exp = _register_token(base_url, vu, stream_hdrs, title, "mp4")
        qualities.append({
            "format_id": f"ks_mp4_{idx}",
            "label": "HD No-Watermark" if idx == 0 else f"Mirror {idx + 1}",
            "ext": "mp4",
            "size": "",
            "kind": "combined",
            "direct_url": vu,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    if not qualities and image_urls:
        for idx, iu in enumerate(image_urls[:12]):
            s_url, dl_url, exp = _register_token(base_url, iu, stream_hdrs, title, "jpg")
            qualities.append({
                "format_id": f"ks_img_{idx}",
                "label": f"Photo {idx + 1}",
                "ext": "jpg",
                "size": "",
                "kind": "image",
                "direct_url": iu,
                "stream_url": s_url,
                "download_url": dl_url,
                "expires_at": exp,
                "expires_in": DL_EXPIRE_SECONDS,
            })

    if not qualities:
        raise RuntimeError("Could not extract Kuaishou video. Try uploading Kuaishou cookies in Admin Panel.")

    first_ext = str(qualities[0].get("ext") or "mp4")
    return {
        "title": title,
        "site": "Kuaishou",
        "media_type": _classify_media_type(first_ext, ""),
        "file_ext": first_ext,
        "duration": 0,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }


def _extract_youtube_via_yt_streams(url: str, base_url: str) -> dict[str, Any] | None:
    """Fallback YouTube extractor using yt_streams (deno + ejs:github + cookies + InnerTube)."""
    vid = yt_streams.youtube_id(url)
    if not vid:
        return None
    data = yt_streams.get_youtube_streams(url, vid)
    if not isinstance(data, dict) or not data.get("streams"):
        return None
    title = str(data.get("title") or "YouTube Video").strip()
    duration = int(data.get("duration") or 0)
    thumb = str(data.get("thumbnail") or "")
    yt_hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.youtube.com/",
    }
    raw_audio = str(data.get("audio_url") or "").strip()
    signed_audio = ""
    signed_audio_dl = ""
    signed_audio_exp = 0
    if raw_audio.startswith("http"):
        signed_audio, signed_audio_dl, signed_audio_exp = _register_token(base_url, raw_audio, yt_hdrs, title, "m4a")

    # When Render extracted via DL_PROXY / YT_PROXY, GoogleVideo URLs are IP-bound to the proxy;
    # prefer our signed stream_url so the phone never hits 403 IP-mismatch.
    use_proxy_as_direct = bool(_proxy_url() or os.environ.get("YT_PROXY", "").strip())

    qualities: list[dict[str, Any]] = []
    for idx, st in enumerate(data.get("streams") or []):
        if not isinstance(st, dict):
            continue
        su = str(st.get("url") or "").strip()
        if not su.startswith("http"):
            continue
        ext = str(st.get("ext") or "mp4").lower()
        kind = str(st.get("kind") or "combined")
        is_hls = ".m3u8" in su.lower() or kind == "hls"
        s_url, dl_url, exp = _register_token(base_url, su, yt_hdrs, title, ext, is_hls=is_hls)
        qualities.append({
            "format_id": str(st.get("key") or f"yt_{idx}"),
            "label": str(st.get("label") or "HD"),
            "ext": ext,
            "size": str(st.get("size") or ""),
            "kind": kind,
            "direct_url": s_url if (use_proxy_as_direct or is_hls) else su,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })
    if signed_audio:
        qualities.append({
            "format_id": "yt_audio_m4a",
            "label": "Audio Only (M4A)",
            "ext": "m4a",
            "size": "",
            "kind": "audio",
            "direct_url": signed_audio if use_proxy_as_direct else raw_audio,
            "stream_url": signed_audio,
            "download_url": signed_audio_dl,
            "expires_at": signed_audio_exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })
    if not qualities:
        return None
    return {
        "title": title,
        "site": "YouTube",
        "media_type": "video",
        "file_ext": "mp4",
        "duration": duration,
        "thumbnail": thumb,
        "audio_url": signed_audio or raw_audio,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }


def _extract_terabox(url: str, base_url: str) -> dict[str, Any]:
    """
    Zero-storage TeraBox share link extractor.
    Uses encrypted TeraBox cookies from Admin Cookies Vault (or TERABOX_COOKIE env var),
    fetches live jsToken from the share/main page, expands folders recursively, and resolves
    direct dlink (via /share/list, /api/shorturlinfo, /share/download) with HLS fallback.
    """
    parsed = urlsplit(url)
    qs = parse_qs(parsed.query)
    raw_surl = (qs.get("surl") or [""])[0].strip()
    if not raw_surl:
        m = re.search(r"/s/([A-Za-z0-9_-]+)", parsed.path)
        if m:
            raw_surl = m.group(1)
    if not raw_surl:
        raise HTTPException(422, "Invalid TeraBox share link (missing /s/... code).")

    short_key = raw_surl[1:] if raw_surl.startswith("1") and len(raw_surl) > 12 else raw_surl
    full_surl = raw_surl if raw_surl.startswith("1") else f"1{short_key}"

    tb_cookie = (
        cookies_vault.get_cookie_header("terabox")
        or cookies_vault.get_cookie_header("1024terabox")
        or (os.environ.get("TERABOX_COOKIE") or "").strip()
    )
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    page_hdrs = {
        "User-Agent": ua,
        "Referer": "https://www.1024terabox.com/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if tb_cookie:
        page_hdrs["Cookie"] = tb_cookie if "=" in tb_cookie else f"ndus={tb_cookie}"

    def _find_js_token(html_text: str) -> str:
        for pat in (
            r"fn%28%22([A-Fa-f0-9]{16,})%22%29",
            r'jsToken["\']?\s*[:=]\s*["\']([A-Fa-f0-9]{16,})',
            r"jsToken=([A-Fa-f0-9]{16,})",
        ):
            mm = re.search(pat, html_text)
            if mm:
                return mm.group(1)
        return ""

    js_token = ""
    active_host = ""
    for page_url in (
        url,
        f"https://www.1024terabox.com/sharing/link?surl={quote(short_key)}",
        "https://www.1024terabox.com/main",
    ):
        try:
            html_body, final_u = _http_get_text_with_url(page_url, page_hdrs, timeout=18)
            f_parsed = urlsplit(final_u)
            if f_parsed.netloc and "terabox" in f_parsed.netloc.lower() and not active_host:
                active_host = f_parsed.netloc
            f_surl = (parse_qs(f_parsed.query).get("surl") or [""])[0].strip()
            if f_surl and len(f_surl) >= 6:
                short_key = f_surl[1:] if f_surl.startswith("1") and len(f_surl) > 12 else f_surl
                full_surl = f"1{short_key}"
            tok = _find_js_token(html_body)
            if tok:
                js_token = tok
                if f_parsed.netloc and "terabox" in f_parsed.netloc.lower():
                    active_host = f_parsed.netloc
                break
        except Exception:
            continue

    hosts: list[str] = []
    for h in (active_host, "dm.1024terabox.com", "www.1024terabox.com", "www.terabox.com", "www.teraboxapp.com"):
        if h and h not in hosts:
            hosts.append(h)

    api_hdrs = {
        "User-Agent": ua,
        "Referer": f"https://{hosts[0]}/sharing/link?surl={quote(short_key)}",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
    }
    if tb_cookie:
        api_hdrs["Cookie"] = tb_cookie if "=" in tb_cookie else f"ndus={tb_cookie}"

    common_q = "app_id=250528&web=1&channel=dubox&clienttype=0"
    if js_token:
        common_q += f"&jsToken={quote(js_token)}"

    info_data: dict[str, Any] = {}
    used_host = hosts[0]
    last_errno: Any = None
    last_msg = ""

    for host in hosts:
        h_hdrs = {**api_hdrs, "Referer": f"https://{host}/sharing/link?surl={quote(short_key)}"}
        for api_path in (
            f"https://{host}/share/list?{common_q}&page=1&num=20&by=name&order=asc&site_referer=&shorturl={quote(short_key)}&root=1",
            f"https://{host}/api/shorturlinfo?{common_q}&shorturl={quote(full_surl)}&root=1",
            f"https://{host}/api/shorturlinfo?{common_q}&shorturl={quote(short_key)}&root=1",
        ):
            try:
                txt = _http_get_text(api_path, h_hdrs, timeout=18)
                j = json.loads(txt)
                if isinstance(j, dict):
                    if j.get("errno") not in (None, 0):
                        last_errno = j.get("errno")
                        last_msg = str(j.get("show_msg") or j.get("errmsg") or "")
                    if isinstance(j.get("list"), list) and j["list"]:
                        info_data = j
                        used_host = host
                        break
            except Exception:
                continue
        if info_data:
            break

    share_id = str(info_data.get("share_id") or info_data.get("shareid") or "")
    uk = str(info_data.get("uk") or "")
    sign = str(info_data.get("sign") or "")
    timestamp = str(info_data.get("timestamp") or "")

    # If share_id/sign/timestamp missing, try shorturlinfo on used_host to enrich download metadata
    if info_data and (not share_id or not sign or not uk):
        try:
            su_url = f"https://{used_host}/api/shorturlinfo?{common_q}&shorturl={quote(full_surl)}&root=1"
            su_j = json.loads(_http_get_text(su_url, {**api_hdrs, "Referer": f"https://{used_host}/"}, timeout=15))
            if isinstance(su_j, dict):
                share_id = share_id or str(su_j.get("shareid") or su_j.get("share_id") or "")
                uk = uk or str(su_j.get("uk") or "")
                sign = sign or str(su_j.get("sign") or "")
                timestamp = timestamp or str(su_j.get("timestamp") or "")
        except Exception:
            pass

    # Flatten folders up to 2 levels deep so folder share links also yield playable/downloadable files
    raw_items = list(info_data.get("list") or [])
    file_items: list[dict[str, Any]] = []
    dir_queue: list[tuple[str, int]] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        if str(it.get("isdir") or "0") == "1" and it.get("path"):
            dir_queue.append((str(it["path"]), 1))
        else:
            file_items.append(it)

    while dir_queue and len(file_items) < 8:
        dpath, depth = dir_queue.pop(0)
        try:
            sub_url = (
                f"https://{used_host}/share/list?{common_q}&page=1&num=20&by=name&order=asc"
                f"&shorturl={quote(short_key)}&root=0&dir={quote(dpath)}"
            )
            sub_j = json.loads(_http_get_text(sub_url, {**api_hdrs, "Referer": f"https://{used_host}/"}, timeout=15))
            for sub_it in (sub_j.get("list") or []):
                if not isinstance(sub_it, dict):
                    continue
                if str(sub_it.get("isdir") or "0") == "1" and sub_it.get("path") and depth < 2:
                    dir_queue.append((str(sub_it["path"]), depth + 1))
                elif str(sub_it.get("isdir") or "0") != "1":
                    file_items.append(sub_it)
        except Exception:
            continue

    stream_hdrs = {
        "User-Agent": ua,
        "Referer": f"https://{used_host}/",
    }
    if tb_cookie:
        stream_hdrs["Cookie"] = tb_cookie if "=" in tb_cookie else f"ndus={tb_cookie}"

    qualities: list[dict[str, Any]] = []
    title = "TeraBox Video"
    thumb = ""

    for idx, fobj in enumerate(file_items[:6]):
        fname = str(fobj.get("server_filename") or f"TeraBox File {idx + 1}")
        if idx == 0:
            title = fname
            thumbs = fobj.get("thumbs")
            if isinstance(thumbs, dict):
                thumb = str(thumbs.get("url3") or thumbs.get("url2") or thumbs.get("url1") or "")
        dlink = str(fobj.get("dlink") or "").strip()
        fs_id = str(fobj.get("fs_id") or "").strip()

        # Fallback: request dlink via /share/download when /share/list omitted dlink
        if not dlink.startswith("http") and fs_id and share_id and uk and sign and timestamp:
            try:
                dl_api = (
                    f"https://{used_host}/share/download?{common_q}"
                    f"&shareid={quote(share_id)}&uk={quote(uk)}&sign={quote(sign)}"
                    f"&timestamp={quote(timestamp)}&fid_list=%5B{quote(fs_id)}%5D"
                )
                dl_j = json.loads(_http_get_text(dl_api, {**api_hdrs, "Referer": f"https://{used_host}/"}, timeout=15))
                dl_list = dl_j.get("list") if isinstance(dl_j, dict) else None
                if isinstance(dl_list, list) and dl_list and isinstance(dl_list[0], dict):
                    dlink = str(dl_list[0].get("dlink") or "").strip()
            except Exception:
                pass

        ext = Path(fname).suffix.lstrip(".").lower() or "mp4"
        if dlink.startswith("http"):
            s_url, dl_url, exp = _register_token(base_url, dlink, stream_hdrs, Path(fname).stem or title, ext)
            qualities.append({
                "format_id": f"tb_{idx}",
                "label": f"{Path(fname).stem[:24]} ({ext.upper()})" if len(file_items) > 1 else f"Original ({ext.upper()})",
                "ext": ext,
                "size": _fmt_size(fobj.get("size")),
                "kind": "combined",
                "direct_url": dlink,
                "stream_url": s_url,
                "download_url": dl_url,
                "expires_at": exp,
                "expires_in": DL_EXPIRE_SECONDS,
            })
        elif fs_id and share_id and uk and sign and timestamp and ext in ("mp4", "mkv", "mov", "webm", "avi", "m4v", "ts"):
            hls_url = (
                f"https://{used_host}/share/streaming?uk={quote(uk)}&shareid={quote(share_id)}"
                f"&type=M3U8_AUTO_720&fid={quote(fs_id)}&sign={quote(sign)}&timestamp={quote(timestamp)}"
                f"&esl=1&isplayer=1&ehps=1&{common_q}"
            )
            s_url, dl_url, exp = _register_token(base_url, hls_url, stream_hdrs, Path(fname).stem or title, "mp4", is_hls=True)
            qualities.append({
                "format_id": f"tb_hls_{idx}",
                "label": f"{Path(fname).stem[:24]} (720p HLS)" if len(file_items) > 1 else "720p (HLS)",
                "ext": "mp4",
                "size": _fmt_size(fobj.get("size")),
                "kind": "hls",
                "direct_url": hls_url,
                "stream_url": s_url,
                "download_url": dl_url,
                "expires_at": exp,
                "expires_in": DL_EXPIRE_SECONDS,
            })

    # Fallback: public TeraBox info/download worker when direct API fails or cookies are not uploaded
    if not qualities:
        try:
            w_hdrs = {
                "User-Agent": ua,
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://terabox.hnn.workers.dev",
                "Referer": "https://terabox.hnn.workers.dev/",
            }
            r_info = _cffi_request(
                "GET",
                f"https://terabox.hnn.workers.dev/api/get-info?shorturl={quote(short_key)}&pwd=",
                use_proxy=False,
                headers=w_hdrs,
                timeout=18,
            )
            w_info = json.loads(r_info.text) if r_info.text else {}
            w_list = w_info.get("list") if isinstance(w_info, dict) else None
            if isinstance(w_list, list) and w_list:
                w_shareid = w_info.get("shareid")
                w_uk = w_info.get("uk")
                w_sign = w_info.get("sign")
                w_ts = w_info.get("timestamp")
                flat_w: list[dict[str, Any]] = []
                for it in w_list:
                    if isinstance(it, dict):
                        if isinstance(it.get("children"), list) and it["children"]:
                            flat_w.extend([c for c in it["children"] if isinstance(c, dict)])
                        else:
                            flat_w.append(it)
                for idx, fobj in enumerate(flat_w[:6]):
                    fname = str(fobj.get("filename") or fobj.get("server_filename") or f"TeraBox File {idx + 1}")
                    if idx == 0:
                        title = fname
                    fs_id = fobj.get("fs_id")
                    if not fs_id:
                        continue
                    r_dl = _cffi_request(
                        "POST",
                        "https://terabox.hnn.workers.dev/api/get-download",
                        use_proxy=False,
                        headers={**w_hdrs, "Content-Type": "application/json"},
                        data=json.dumps({
                            "shareid": w_shareid,
                            "uk": w_uk,
                            "sign": w_sign,
                            "timestamp": w_ts,
                            "fs_id": fs_id,
                        }),
                        timeout=18,
                    )
                    w_dl = json.loads(r_dl.text) if r_dl.text else {}
                    dlink = str(w_dl.get("downloadLink") or "").strip()
                    if dlink.startswith("http"):
                        ext = Path(fname).suffix.lstrip(".").lower() or "mp4"
                        s_url, dl_url, exp = _register_token(base_url, dlink, {"User-Agent": ua}, Path(fname).stem or title, ext)
                        qualities.append({
                            "format_id": f"tb_w_{idx}",
                            "label": f"{Path(fname).stem[:24]} ({ext.upper()})" if len(flat_w) > 1 else f"Original ({ext.upper()})",
                            "ext": ext,
                            "size": _fmt_size(fobj.get("size")),
                            "kind": "combined",
                            "direct_url": dlink,
                            "stream_url": s_url,
                            "download_url": dl_url,
                            "expires_at": exp,
                            "expires_in": DL_EXPIRE_SECONDS,
                        })
        except Exception as tb_w_err:
            logger.warning("TeraBox worker fallback failed: %s", tb_w_err)

    if not qualities:
        if not tb_cookie:
            raise HTTPException(
                422,
                "TeraBox cookies not configured and public fallback failed. Upload encrypted terabox.enc in Admin Panel -> Cookies.",
            )
        detail = f"TeraBox did not return downloadable links (errno={last_errno}" + (f": {last_msg}" if last_msg else "") + "). Check if the share link is valid or refresh TeraBox cookies."
        raise HTTPException(422, detail)

    first_ext = str(qualities[0].get("ext") or "mp4").lower()
    tb_media_type = _classify_media_type(first_ext, "")
    return {
        "title": title,
        "site": "TeraBox",
        "media_type": tb_media_type,
        "file_ext": first_ext,
        "mime_type": mimetypes.guess_type(f"a.{first_ext}")[0] or "application/octet-stream",
        "duration": 0,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }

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

    def _ensure_media_meta(payload: dict[str, Any]) -> dict[str, Any]:
        if not payload.get("media_type"):
            qs_list = payload.get("qualities") or []
            first_q = qs_list[0] if qs_list else {}
            fext = str(first_q.get("ext") or "mp4").lower()
            if qs_list and all(q.get("kind") == "audio" or str(q.get("ext") or "").lower() in AUDIO_EXTS for q in qs_list):
                mtype = "audio"
            else:
                mtype = _classify_media_type(fext, "")
            payload["media_type"] = mtype
            payload.setdefault("file_ext", fext)
            payload.setdefault("mime_type", mimetypes.guess_type(f"a.{fext}")[0] or "application/octet-stream")
        return payload

    # Direct file URL or Google Drive / Dropbox file link
    low_u = url.lower()
    if _is_direct_file_url(url) or ("drive.google.com" in low_u and ("/file/d/" in low_u or "id=" in low_u)) or "dropbox.com/" in low_u:
        probed = _probe_direct_or_cloud_file(url, base, require_non_html=not _is_direct_file_url(url))
        if probed:
            return _ensure_media_meta(probed)

    if yt_streams.youtube_id(url):
        try:
            yt_res = _extract_youtube_via_yt_streams(url, base)
            if yt_res:
                return _ensure_media_meta(yt_res)
        except Exception as yt_first_err:
            logger.warning("YouTube yt_streams primary extract failed, falling back to yt-dlp: %s", yt_first_err)

    if _is_terabox_url(url):
        return _ensure_media_meta(_extract_terabox(url, base))

    if _is_tiktok_url(url):
        try:
            return _ensure_media_meta(_extract_tiktok_tikwm(url, base))
        except Exception as tt_err:
            logger.warning("TikWM extractor failed, falling back to yt-dlp: %s", tt_err)

    if _is_telegram_url(url):
        try:
            return _ensure_media_meta(_extract_telegram_embed(url, base))
        except Exception as tg_err:
            logger.warning("Telegram embed extractor failed, falling back to yt-dlp: %s", tg_err)

    if _is_douyin_url(url):
        try:
            return _ensure_media_meta(_extract_douyin(url, base))
        except Exception as dy_err:
            logger.warning("Douyin direct extractor failed, falling back to yt-dlp: %s", dy_err)

    if _is_rednote_url(url):
        try:
            return _ensure_media_meta(_extract_rednote(url, base))
        except Exception as xhs_err:
            logger.warning("RedNote direct extractor failed, falling back to yt-dlp: %s", xhs_err)

    if _is_kuaishou_url(url):
        try:
            return _ensure_media_meta(_extract_kuaishou(url, base))
        except Exception as ks_err:
            logger.warning("Kuaishou direct extractor failed, falling back to yt-dlp: %s", ks_err)

    if _is_mydesi_url(url) or _is_pornoxo_url(url):
        try:
            md_res = _extract_html_player_sources(url, base)
            if md_res:
                return _ensure_media_meta(md_res)
        except Exception as md_err:
            logger.warning("Direct HTML/ahcdn extractor failed, falling back to yt-dlp: %s", md_err)

    if _is_xhamster_url(url):
        try:
            return _ensure_media_meta(_extract_xhamster_fallback(url, base))
        except HTTPException:
            pass
        except Exception as xh_err:
            logger.warning("xHamster direct extractor fallback failed, trying yt-dlp: %s", xh_err)

    try:
        info = _extract_info(url)
    except HTTPException:
        raise
    except Exception as e:
        if yt_streams.youtube_id(url):
            try:
                yt_fb = _extract_youtube_via_yt_streams(url, base)
                if yt_fb:
                    return _ensure_media_meta(yt_fb)
            except Exception as ytf_err:
                logger.warning("YouTube yt_streams fallback failed: %s", ytf_err)
        if _is_xhamster_url(url):
            try:
                return _ensure_media_meta(_extract_xhamster_fallback(url, base))
            except Exception as xh_err:
                raise HTTPException(422, f"xHamster extract failed: {str(xh_err)[:180]}")
        try:
            html_res = _extract_html_player_sources(url, base)
            if html_res:
                return _ensure_media_meta(html_res)
        except Exception:
            pass
        # Fallback: maybe the URL is a direct downloadable file (PDF/ZIP/APK/Image/Audio/Doc without file extension)
        probed = _probe_direct_or_cloud_file(url, base, require_non_html=True)
        if probed:
            return _ensure_media_meta(probed)
        msg = str(e)
        if "Sign in to confirm" in msg or "bot" in msg.lower():
            raise HTTPException(
                422,
                "Site blocked server IP (bot check). For YouTube, try again or upload site cookies.",
            )
        raise HTTPException(422, f"Could not extract media or file from link: {msg[:180]}")

    title = str(info.get("title") or "Video").strip()
    site = str(info.get("extractor_key") or info.get("extractor") or urlsplit(url).hostname or "Web")
    duration = int(info.get("duration") or 0)
    thumbnail = str(info.get("thumbnail") or "")
    qualities = _build_qualities(info, base, title)

    if not qualities:
        probed = _probe_direct_or_cloud_file(url, base, require_non_html=True)
        if probed:
            return _ensure_media_meta(probed)
        raise HTTPException(422, "No playable stream or downloadable file found for this link.")

    return _ensure_media_meta({
        "title": title,
        "site": site,
        "duration": duration,
        "thumbnail": thumbnail,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    })


def _b64u_encode(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def _b64u_decode(s: str) -> str:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii")).decode("utf-8")


def _rewrite_m3u8(
    raw_m3u8: str,
    origin_url: str,
    public_base: str,
    token: str,
    exp: int,
    sig: str,
    proxy_segments: bool = True,
) -> bytes:
    """Rewrite M3U8 playlists cleanly. Only proxies segments through Render when auth cookies are required."""
    def _wrap(uri: str, force_proxy: bool = False) -> str:
        abs_u = urljoin(origin_url, uri.strip())
        is_sub_pl = abs_u.split("?")[0].lower().endswith(".m3u8")
        if force_proxy or proxy_segments or is_sub_pl:
            return f"{public_base}/dl/hls/{token}?exp={exp}&sig={sig}&u={_b64u_encode(abs_u)}"
        return abs_u

    uri_attr_re = re.compile(r'URI="([^"]+)"')
    out_lines: list[str] = []
    for raw_line in raw_m3u8.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line:
            out_lines.append("")
        elif line.startswith("#"):
            if 'URI="' in line:
                line = uri_attr_re.sub(lambda m: f'URI="{_wrap(m.group(1), force_proxy=proxy_segments)}"', line)
            out_lines.append(line)
        else:
            out_lines.append(_wrap(line))
    return ("\n".join(out_lines) + "\n").encode("utf-8")


def _proxy_stream_url(
    target_url: str,
    entry: dict[str, Any],
    request: Request,
    token: str,
    exp: int,
    sig: str,
    download: int = 0,
) -> StreamingResponse:
    """
    Ultra-low-RAM stream pass-through for Render 512MB instances:
    1. Uses lightweight stdlib urllib.request FIRST (~100KB RAM/stream, zero libcurl/BoringSSL leaks).
    2. Falls back to curl_cffi ONLY if origin CDN blocks urllib with 403/451.
    3. Caps M3U8 buffering to 2MB and streams media in 32KB chunks.
    """
    req_headers = dict(entry.get("headers") or {})
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header
    proxy = _proxy_url()
    base = _public_base(request)
    is_m3u8_hint = target_url.split("?")[0].lower().endswith(".m3u8")
    needs_cookie_proxy = bool(req_headers.get("Cookie") or entry.get("proxy_segments"))

    # --- Fast low-RAM path: direct stdlib urllib (zero native C memory leak) ---
    try:
        req = urllib.request.Request(target_url, headers=req_headers, method="GET")
        upstream = urllib.request.urlopen(req, timeout=22)
        status_code = getattr(upstream, "status", 200) or 200
        ctype = upstream.headers.get("Content-Type") or mimetypes.guess_type(f"a.{entry.get('ext', 'mp4')}")[0] or "video/mp4"
        final_url = str(getattr(upstream, "url", None) or target_url)
        if is_m3u8_hint or "mpegurl" in ctype.lower() or final_url.split("?")[0].lower().endswith(".m3u8"):
            try:
                raw_m3u8 = upstream.read(2 * 1024 * 1024).decode("utf-8", errors="ignore")
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass
            body_bytes = _rewrite_m3u8(raw_m3u8, final_url, base, token, exp, sig, proxy_segments=needs_cookie_proxy)
            return StreamingResponse(
                iter([body_bytes]),
                status_code=200,
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store", "Content-Length": str(len(body_bytes))},
            )

        resp_headers = {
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

        def _iter_urllib() -> Iterator[bytes]:
            try:
                while True:
                    chunk = upstream.read(32768)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        return StreamingResponse(
            _iter_urllib(),
            status_code=status_code,
            media_type=ctype,
            headers=resp_headers,
        )
    except urllib.error.HTTPError as he:
        if he.code not in (403, 451, 503):
            raise HTTPException(502, f"Origin CDN returned HTTP {he.code}. Please re-extract the link.")
    except Exception:
        pass

    # --- Fallback path: curl_cffi (only when origin CDN blocks stdlib TLS fingerprint) ---
    try:
        resp = _cffi_request(
            "get",
            target_url,
            use_proxy=False,
            headers=req_headers,
            impersonate="chrome",
            stream=True,
            timeout=25,
            allow_redirects=True,
        )
        if resp.status_code in (403, 451) and proxy:
            try:
                resp.close()
            except Exception:
                pass
            resp = _cffi_request(
                "get",
                target_url,
                use_proxy=True,
                headers=req_headers,
                impersonate="chrome",
                stream=True,
                timeout=25,
                allow_redirects=True,
            )
        if resp.status_code >= 400:
            code = resp.status_code
            try:
                resp.close()
            except Exception:
                pass
            raise HTTPException(502, f"Origin CDN returned HTTP {code}. Please re-extract the link.")

        ctype = resp.headers.get("Content-Type") or mimetypes.guess_type(f"a.{entry.get('ext', 'mp4')}")[0] or "video/mp4"
        final_url = str(resp.url or target_url)
        if is_m3u8_hint or "mpegurl" in ctype.lower() or final_url.split("?")[0].lower().endswith(".m3u8"):
            try:
                buf = bytearray()
                for c in resp.iter_content(chunk_size=32768):
                    if c:
                        buf.extend(c)
                        if len(buf) >= 2 * 1024 * 1024:
                            break
                raw_m3u8 = bytes(buf).decode("utf-8", errors="ignore")
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
            body_bytes = _rewrite_m3u8(raw_m3u8, final_url, base, token, exp, sig, proxy_segments=needs_cookie_proxy)
            return StreamingResponse(
                iter([body_bytes]),
                status_code=200,
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store", "Content-Length": str(len(body_bytes))},
            )

        resp_headers = {
            "Accept-Ranges": resp.headers.get("Accept-Ranges") or "bytes",
            "Cache-Control": "no-store",
        }
        for h in ("Content-Length", "Content-Range"):
            val = resp.headers.get(h)
            if val:
                resp_headers[h] = val
        if download:
            fname = _safe_filename(entry.get("title", "video"), entry.get("ext", "mp4"))
            resp_headers["Content-Disposition"] = f'attachment; filename="{fname}"'

        def _iter_cffi() -> Iterator[bytes]:
            try:
                for chunk in resp.iter_content(chunk_size=32768):
                    if chunk:
                        yield chunk
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

        return StreamingResponse(
            _iter_cffi(),
            status_code=resp.status_code or 200,
            media_type=ctype,
            headers=resp_headers,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Could not reach origin stream: {str(e)[:120]}")


@router.get("/stream/{token_ext}")
def dl_stream(
    token_ext: str,
    exp: int,
    sig: str,
    request: Request,
    download: int = 0,
) -> StreamingResponse:
    """Zero-storage live stream pass-through (supports /dl/stream/{token}.m3u8 and .mp4)."""
    token = token_ext.split(".", 1)[0]
    _verify_sig(token, exp, sig)
    with _tokens_lock:
        entry = _tokens.get(token)
    if not entry or int(entry.get("expires_at") or 0) < int(time.time()):
        raise HTTPException(410, "This stream link has expired (1-hour limit).")
    return _proxy_stream_url(entry["url"], entry, request, token, exp, sig, download=download)


@router.get("/hls/{token}")
def dl_hls_sub(
    token: str,
    exp: int,
    sig: str,
    u: str,
    request: Request,
) -> StreamingResponse:
    """Zero-storage pass-through for HLS variant playlists (.m3u8) and media segments (.ts/.m4s)."""
    _verify_sig(token, exp, sig)
    with _tokens_lock:
        entry = _tokens.get(token)
    if not entry or int(entry.get("expires_at") or 0) < int(time.time()):
        raise HTTPException(410, "This stream link has expired (1-hour limit).")
    try:
        target_url = _b64u_decode(u)
    except Exception:
        raise HTTPException(400, "Invalid HLS segment URL.")
    if not target_url.startswith(("http://", "https://")):
        raise HTTPException(400, "Invalid HLS segment scheme.")
    return _proxy_stream_url(target_url, entry, request, token, exp, sig, download=0)


# ==================== TRANSCRIPT & SRT EXTRACTOR (/dl/subtitles) ====================

class SubtitleRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=2000)
    lang: str = Field(default="auto", max_length=24)


def _fmt_srt_ts(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs = ms_total // 3_600_000
    mins = (ms_total % 3_600_000) // 60_000
    secs = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _fmt_short_ts(seconds: float) -> str:
    s_total = max(0, int(seconds))
    hrs = s_total // 3600
    mins = (s_total % 3600) // 60
    secs = s_total % 60
    return f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"


def _clean_sub_text(text: str) -> str:
    import html as _html
    t = _html.unescape(text or "")
    t = re.sub(r"<[^>]+>", "", t)
    t = t.replace("\r", " ").replace("\n", " ")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _segments_to_outputs(segments: list[dict[str, Any]]) -> tuple[str, str, str]:
    """Convert [{start, end, text}] into (srt_text, plain_transcript, timestamped_text)."""
    cleaned: list[dict[str, Any]] = []
    for seg in segments:
        txt = _clean_sub_text(str(seg.get("text") or ""))
        if not txt:
            continue
        st = max(0.0, float(seg.get("start") or 0.0))
        en = float(seg.get("end") or (st + 2.5))
        if en <= st:
            en = st + 2.0
        # Deduplicate overlapping consecutive identical lines (common in auto-captions)
        if cleaned and cleaned[-1]["text"] == txt and abs(st - cleaned[-1]["start"]) < 1.5:
            cleaned[-1]["end"] = max(cleaned[-1]["end"], en)
            continue
        cleaned.append({"start": st, "end": en, "text": txt})

    srt_lines: list[str] = []
    ts_lines: list[str] = []
    plain_parts: list[str] = []
    for idx, seg in enumerate(cleaned, start=1):
        srt_lines.append(f"{idx}\n{_fmt_srt_ts(seg['start'])} --> {_fmt_srt_ts(seg['end'])}\n{seg['text']}\n")
        ts_lines.append(f"[{_fmt_short_ts(seg['start'])}] {seg['text']}")
        plain_parts.append(seg["text"])
    return "\n".join(srt_lines).strip() + ("\n" if srt_lines else ""), " ".join(plain_parts).strip(), "\n".join(ts_lines).strip()


def _parse_json3_subtitles(raw_text: str) -> list[dict[str, Any]]:
    data = json.loads(raw_text)
    segs: list[dict[str, Any]] = []
    for ev in data.get("events") or []:
        if not isinstance(ev, dict):
            continue
        parts = ev.get("segs")
        if not isinstance(parts, list):
            continue
        txt = "".join(str(p.get("utf8") or "") for p in parts if isinstance(p, dict))
        txt = _clean_sub_text(txt)
        if not txt:
            continue
        st = float(ev.get("tStartMs") or 0) / 1000.0
        dur = float(ev.get("dDurationMs") or 2500) / 1000.0
        segs.append({"start": st, "end": st + max(0.5, dur), "text": txt})
    return segs


def _parse_vtt_or_srt(raw_text: str) -> list[dict[str, Any]]:
    def _to_sec(ts: str) -> float:
        ts = ts.strip().replace(",", ".")
        parts = ts.split(":")
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])

    segs: list[dict[str, Any]] = []
    ts_re = re.compile(r"(\d{1,2}:)?\d{2}:\d{2}[.,]\d{3}\s*-->\s*(\d{1,2}:)?\d{2}:\d{2}[.,]\d{3}")
    blocks = re.split(r"\r?\n\r?\n+", raw_text.lstrip("\ufeff"))
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_idx = -1
        for i, ln in enumerate(lines):
            if "-->" in ln and ts_re.search(ln):
                ts_idx = i
                break
        if ts_idx < 0:
            continue
        arrow = lines[ts_idx].split("-->")
        try:
            st = _to_sec(arrow[0].strip().split()[0])
            en = _to_sec(arrow[1].strip().split()[0])
        except Exception:
            continue
        txt = _clean_sub_text(" ".join(lines[ts_idx + 1:]))
        if txt:
            segs.append({"start": st, "end": en, "text": txt})
    return segs


def _parse_xml_timedtext(raw_text: str) -> list[dict[str, Any]]:
    import xml.etree.ElementTree as ET
    segs: list[dict[str, Any]] = []
    root = ET.fromstring(raw_text.encode("utf-8", "ignore"))
    for el in root.iter():
        tag = el.tag.split("}")[-1].lower()
        if tag in ("text", "p"):
            txt = _clean_sub_text("".join(el.itertext()))
            if not txt:
                continue
            if "t" in el.attrib:
                st = float(el.attrib.get("t") or 0) / 1000.0
                dur = float(el.attrib.get("d") or 2500) / 1000.0
            else:
                st = float(el.attrib.get("start") or 0)
                dur = float(el.attrib.get("dur") or 2.5)
            segs.append({"start": st, "end": st + max(0.5, dur), "text": txt})
    return segs


def _parse_any_subtitle_payload(raw_text: str) -> list[dict[str, Any]]:
    s = (raw_text or "").lstrip("\ufeff").strip()
    if not s:
        return []
    if s.startswith("{"):
        try:
            return _parse_json3_subtitles(s)
        except Exception:
            pass
    if "-->" in s:
        segs = _parse_vtt_or_srt(s)
        if segs:
            return segs
    if s.startswith("<"):
        try:
            return _parse_xml_timedtext(s)
        except Exception:
            pass
    return []


def _extract_youtube_subtitles_innertube(video_id: str, requested_lang: str = "auto") -> dict[str, Any] | None:
    """Fast zero-storage YouTube caption extractor via InnerTube /youtubei/v1/player."""
    proxy = yt_streams._resolve_proxy() if hasattr(yt_streams, "_resolve_proxy") else _proxy_url()
    proxy_modes = [True, False] if proxy else [False]
    clients = [
        (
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
            "com.google.android.apps.youtube.vr.oculus/1.61.48 (Linux; U; Android 12L) gzip",
            False,
        ),
        (
            "56",
            "1.20250310.01.00",
            {"clientName": "WEB_EMBEDDED_PLAYER", "clientVersion": "1.20250310.01.00", "hl": "en", "gl": "IN"},
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            True,
        ),
    ]

    tracks: list[dict[str, Any]] = []
    title = "YouTube Video"
    used_opener = None

    for use_px in proxy_modes:
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            if (use_px and proxy) else urllib.request.build_opener()
        )
        for cid, cver, ctx, ua, is_embed in clients:
            try:
                ctx_obj: dict[str, Any] = {"client": ctx}
                if is_embed:
                    ctx_obj["thirdParty"] = {"embedUrl": "https://www.youtube.com/"}
                payload = {"videoId": video_id, "contentCheckOk": True, "racyCheckOk": True, "context": ctx_obj}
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
                vd = data.get("videoDetails") or {}
                if vd.get("title"):
                    title = str(vd["title"]).strip()
                cap_list = (((data.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}).get("captionTracks")) or []
                if isinstance(cap_list, list) and cap_list:
                    tracks = [t for t in cap_list if isinstance(t, dict) and t.get("baseUrl")]
                    used_opener = opener
                    break
            except Exception:
                continue
        if tracks:
            break

    if not tracks or used_opener is None:
        return None

    languages: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    parsed_tracks: list[dict[str, Any]] = []
    for t in tracks:
        code = str(t.get("languageCode") or "").strip()
        if not code:
            continue
        is_auto = str(t.get("kind") or "").lower() == "asr"
        name_obj = t.get("name") or {}
        name = str(name_obj.get("simpleText") or "").strip()
        if not name and isinstance(name_obj.get("runs"), list):
            name = "".join(str(r.get("text") or "") for r in name_obj["runs"] if isinstance(r, dict)).strip()
        name = name or code.upper()
        key = f"{code}:{'a' if is_auto else 'm'}"
        if key in seen_codes:
            continue
        seen_codes.add(key)
        parsed_tracks.append({"code": code, "name": name, "auto": is_auto, "baseUrl": str(t["baseUrl"])})
        languages.append({"code": code, "name": f"{name} (Auto)" if (is_auto and "auto" not in name.lower()) else name, "auto": is_auto})

    if not parsed_tracks:
        return None

    req_l = (requested_lang or "auto").strip().lower()
    chosen = None
    if req_l and req_l != "auto":
        # Prefer exact manual, then exact auto, then prefix match
        for t in parsed_tracks:
            if t["code"].lower() == req_l and not t["auto"]:
                chosen = t
                break
        if not chosen:
            for t in parsed_tracks:
                if t["code"].lower() == req_l or t["code"].lower().startswith(req_l + "-"):
                    chosen = t
                    break
    if not chosen:
        # Default priority: manual en -> manual hi -> any manual -> auto en -> auto hi -> first track
        for pref in (("en", False), ("hi", False), (None, False), ("en", True), ("hi", True), (None, True)):
            p_code, p_auto = pref
            for t in parsed_tracks:
                if t["auto"] != p_auto:
                    continue
                if p_code is None or t["code"].lower().startswith(p_code):
                    chosen = t
                    break
            if chosen:
                break
    if not chosen:
        chosen = parsed_tracks[0]

    base_u = chosen["baseUrl"]
    fetch_urls = [
        base_u + ("&fmt=json3" if "fmt=" not in base_u else ""),
        base_u + ("&fmt=vtt" if "fmt=" not in base_u else ""),
        base_u,
    ]
    segs: list[dict[str, Any]] = []
    for fu in fetch_urls:
        try:
            req = urllib.request.Request(fu, headers={"User-Agent": "Mozilla/5.0"})
            with used_opener.open(req, timeout=14) as r:
                raw_sub = r.read(5 * 1024 * 1024).decode("utf-8", "ignore")
            segs = _parse_any_subtitle_payload(raw_sub)
            if segs:
                break
        except Exception:
            continue

    if not segs:
        return None

    srt_txt, plain_txt, ts_txt = _segments_to_outputs(segs)
    return {
        "ok": True,
        "title": title,
        "site": "YouTube",
        "language": chosen["code"],
        "language_name": chosen["name"],
        "is_auto": chosen["auto"],
        "languages": languages,
        "srt": srt_txt,
        "transcript": plain_txt,
        "timestamped": ts_txt,
        "segment_count": len(segs),
    }


@router.post("/subtitles")
def dl_subtitles(body: SubtitleRequest) -> dict[str, Any]:
    """Extract clean SRT subtitles + plain & timestamped transcript from YouTube or any yt-dlp site (0 MB disk)."""
    url = _validate_url(body.url)
    req_lang = (body.lang or "auto").strip()

    # 1. Fast InnerTube path for YouTube
    vid = yt_streams.youtube_id(url)
    if vid:
        try:
            res = _extract_youtube_subtitles_innertube(vid, req_lang)
            if res:
                return res
        except Exception as exc:
            logger.warning("YouTube InnerTube subtitle extract failed, falling back to yt-dlp: %s", exc)

    # 2. Universal yt-dlp metadata subtitle extractor (Render 512 MB safe)
    import yt_dlp
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "socket_timeout": 22,
        "retries": 1,
    }
    proxy = _proxy_url()
    if proxy:
        opts["proxy"] = proxy

    with yt_streams._ytdlp_sem:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:
            raise HTTPException(422, f"Could not extract subtitles from this link: {str(exc)[:160]}")
        finally:
            gc.collect()

    if not isinstance(info, dict):
        raise HTTPException(422, "No subtitle metadata returned for this link.")

    manual_subs = info.get("subtitles") if isinstance(info.get("subtitles"), dict) else {}
    auto_subs = info.get("automatic_captions") if isinstance(info.get("automatic_captions"), dict) else {}

    candidates: list[dict[str, Any]] = []
    languages: list[dict[str, Any]] = []
    for is_auto, src_map in ((False, manual_subs), (True, auto_subs)):
        for code, fmts in src_map.items():
            if not isinstance(fmts, list) or not fmts:
                continue
            code_s = str(code).strip()
            if code_s.lower() == "live_chat":
                continue
            best_f = None
            for ext_pref in ("json3", "vtt", "srt", "srv3", "ttml"):
                for f in fmts:
                    if isinstance(f, dict) and str(f.get("ext") or "").lower() == ext_pref and f.get("url"):
                        best_f = f
                        break
                if best_f:
                    break
            if not best_f:
                best_f = next((f for f in fmts if isinstance(f, dict) and f.get("url")), None)
            if not best_f:
                continue
            name = str(best_f.get("name") or code_s.upper()).strip()
            candidates.append({"code": code_s, "name": name, "auto": is_auto, "url": str(best_f["url"])})
            languages.append({"code": code_s, "name": f"{name} (Auto)" if (is_auto and "auto" not in name.lower()) else name, "auto": is_auto})

    if not candidates:
        raise HTTPException(422, "No subtitles or captions available for this video.")

    req_l = req_lang.lower()
    chosen = None
    if req_l and req_l != "auto":
        chosen = next((c for c in candidates if c["code"].lower() == req_l and not c["auto"]), None) or next(
            (c for c in candidates if c["code"].lower() == req_l or c["code"].lower().startswith(req_l + "-")), None
        )
    if not chosen:
        for p_code, p_auto in (("en", False), ("hi", False), (None, False), ("en", True), ("hi", True), (None, True)):
            chosen = next((c for c in candidates if c["auto"] == p_auto and (p_code is None or c["code"].lower().startswith(p_code))), None)
            if chosen:
                break
    if not chosen:
        chosen = candidates[0]

    raw_sub = _http_get_text(chosen["url"], {"User-Agent": "Mozilla/5.0"}, timeout=18)
    segs = _parse_any_subtitle_payload(raw_sub)
    if not segs:
        raise HTTPException(422, "Subtitle track was empty or in an unsupported format.")

    srt_txt, plain_txt, ts_txt = _segments_to_outputs(segs)
    return {
        "ok": True,
        "title": str(info.get("title") or "Video").strip(),
        "site": str(info.get("extractor_key") or info.get("extractor") or urlsplit(url).hostname or "Web"),
        "language": chosen["code"],
        "language_name": chosen["name"],
        "is_auto": chosen["auto"],
        "languages": languages[:40],
        "srt": srt_txt,
        "transcript": plain_txt,
        "timestamped": ts_txt,
        "segment_count": len(segs),
    }
