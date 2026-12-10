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

    clean_ext = re.sub(r"[^a-zA-Z0-9]", "", ext or "mp4").lower() or "mp4"
    stream_url = f"{base_url}/dl/stream/{token}.{clean_ext}?exp={exp}&sig={sig}"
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

    # Enable Chrome TLS impersonation (fixes TikTok & Cloudflare-protected sites)
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        opts["impersonate"] = ImpersonateTarget("chrome")
    except Exception:
        pass

    # YouTube: prefer android_vr / tv_embedded (avoids poToken 403) + cookies if configured
    if "youtube.com" in url.lower() or "youtu.be" in url.lower():
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["android_vr", "tv_embedded", "web"],
            }
        }
        cookie_path = cookies_vault.get_cookie_file("youtube") or (
            yt_streams._cookie_file() if hasattr(yt_streams, "_cookie_file") else None
        )
        if cookie_path:
            opts["cookiefile"] = cookie_path
    else:
        site_ck = cookies_vault.get_cookie_file_for_url(url)
        if site_ck:
            opts["cookiefile"] = site_ck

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


def _is_xhamster_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return bool(_XH_HOST_RE.search(host)) or "xhamster" in host


def _http_get_text(url: str, headers: dict[str, str], timeout: int = 22) -> str:
    """Fetch HTML/M3U8 with Chrome TLS impersonation (curl_cffi) + optional DL_PROXY."""
    proxy = _proxy_url()
    try:
        from curl_cffi import requests as cffi_req
        proxies = {"http": proxy, "https": proxy} if proxy else None
        resp = cffi_req.get(
            url,
            headers=headers,
            proxies=proxies,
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


def _extract_tiktok_tikwm(url: str, base_url: str) -> dict[str, Any]:
    """Fast watermark-free HD TikTok extractor via TikWM public API (0 MB server disk)."""
    api_url = f"https://www.tikwm.com/api/?url={quote(url, safe='')}&hd=1"
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    }
    raw = _http_get_text(api_url, hdrs, timeout=20)
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        raise RuntimeError(str(payload.get("msg") or "TikWM returned no data"))
    d = payload["data"]
    title = str(d.get("title") or "TikTok Video").strip()
    duration = int(d.get("duration") or 0)
    thumb = str(d.get("cover") or d.get("origin_cover") or "")
    stream_hdrs = {
        "User-Agent": hdrs["User-Agent"],
        "Referer": "https://www.tiktok.com/",
    }

    qualities: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(fid: str, label: str, ext: str, u: str, size_bytes: Any, kind: str = "combined") -> None:
        u = (u or "").strip()
        if not u.startswith("http") or u in seen:
            return
        seen.add(u)
        s_url, dl_url, exp = _register_token(base_url, u, stream_hdrs, title, ext)
        qualities.append({
            "format_id": fid,
            "label": label,
            "ext": ext,
            "size": _fmt_size(size_bytes),
            "kind": kind,
            "direct_url": u,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    _add("tt_hd", "HD No-Watermark", "mp4", str(d.get("hdplay") or ""), d.get("hd_size"))
    _add("tt_sd", "Standard MP4", "mp4", str(d.get("play") or ""), d.get("size"))
    _add("tt_wm", "Original MP4", "mp4", str(d.get("wmplay") or ""), d.get("wm_size"))
    _add("tt_audio", "Audio Only", "mp3", str(d.get("music") or ""), 0, kind="audio")

    if not qualities:
        raise RuntimeError("No TikTok video URLs found")

    return {
        "title": title,
        "site": "TikTok",
        "duration": duration,
        "thumbnail": thumb,
        "storage_mb": 0,
        "expires_in": DL_EXPIRE_SECONDS,
        "qualities": qualities,
    }


def _extract_telegram_embed(url: str, base_url: str) -> dict[str, Any]:
    """Extract direct MP4 from public Telegram post links (t.me/channel/id) via ?embed=1&single=1."""
    clean = url.split("?")[0].rstrip("/")
    embed_url = f"{clean}?embed=1&single=1"
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://t.me/",
    }
    html = _http_get_text(embed_url, hdrs, timeout=20)
    m_vid = re.search(r"""<video[^>]+src=["']([^"']+)["']""", html, re.IGNORECASE)
    if not m_vid:
        m_vid = re.search(r"""https?://cdn[^"'<>\s]+\.mp4[^"'<>\s]*""", html, re.IGNORECASE)
    if not m_vid:
        raise RuntimeError("No public video found in Telegram post (private channels or >20MB Telegram web embeds require direct bot link).")
    vid_url = m_vid.group(1) if m_vid.lastindex else m_vid.group(0)
    vid_url = vid_url.replace("&amp;", "&").strip()

    m_title = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', html, re.DOTALL | re.IGNORECASE)
    title = re.sub(r"<[^>]+>", " ", m_title.group(1)).strip()[:100] if m_title else "Telegram Video"
    if not title:
        title = "Telegram Video"
    s_url, dl_url, exp = _register_token(base_url, vid_url, hdrs, title, "mp4")
    return {
        "title": title,
        "site": "Telegram",
        "duration": 0,
        "thumbnail": "",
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


def _extract_terabox(url: str, base_url: str) -> dict[str, Any]:
    """
    Zero-storage TeraBox public share link extractor.
    Supports terabox.com, 1024terabox.com, teraboxapp.com, teraboxlink.com, etc.
    Optional Render env var TERABOX_COOKIE (e.g. 'ndus=...') enables direct dlink on restricted shares.
    """
    parsed = urlsplit(url)
    qs = parse_qs(parsed.query)
    surl = (qs.get("surl") or [""])[0].strip()
    if not surl:
        m = re.search(r"/s/1?([A-Za-z0-9_-]+)", parsed.path)
        if m:
            surl = m.group(1)
    if not surl:
        raise HTTPException(422, "Invalid TeraBox share link (missing /s/... code).")
    short_key = surl[1:] if surl.startswith("1") and len(surl) > 15 else surl

    tb_cookie = cookies_vault.get_cookie_header("terabox") or (os.environ.get("TERABOX_COOKIE") or "").strip()
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.1024terabox.com/",
        "Accept": "application/json, text/plain, */*",
    }
    if tb_cookie:
        hdrs["Cookie"] = tb_cookie if "=" in tb_cookie else f"ndus={tb_cookie}"

    info_data: dict[str, Any] = {}
    for host in ("www.1024terabox.com", "www.terabox.com", "www.teraboxapp.com"):
        for api_path in (
            f"https://{host}/api/shorturlinfo?shorturl={quote(surl)}&root=1",
            f"https://{host}/api/shorturlinfo?shorturl=1{quote(short_key)}&root=1",
            f"https://{host}/share/list?shorturl={quote(short_key)}&root=1&page=1&num=20",
        ):
            try:
                txt = _http_get_text(api_path, hdrs, timeout=18)
                j = json.loads(txt)
                if isinstance(j, dict) and isinstance(j.get("list"), list) and j["list"]:
                    info_data = j
                    break
            except Exception:
                continue
        if info_data:
            break

    items = info_data.get("list") or []
    qualities: list[dict[str, Any]] = []
    title = "TeraBox Video"
    thumb = ""
    for idx, fobj in enumerate(items[:6]):
        if not isinstance(fobj, dict):
            continue
        fname = str(fobj.get("server_filename") or f"TeraBox File {idx + 1}")
        if idx == 0:
            title = fname
            thumbs = fobj.get("thumbs")
            if isinstance(thumbs, dict):
                thumb = str(thumbs.get("url3") or thumbs.get("url2") or thumbs.get("url1") or "")
        dlink = str(fobj.get("dlink") or "").strip()
        if not dlink.startswith("http"):
            continue
        ext = Path(fname).suffix.lstrip(".").lower() or "mp4"
        s_url, dl_url, exp = _register_token(base_url, dlink, hdrs, Path(fname).stem or title, ext)
        qualities.append({
            "format_id": f"tb_{idx}",
            "label": f"{Path(fname).stem[:24]} ({ext.upper()})" if len(items) > 1 else f"Original ({ext.upper()})",
            "ext": ext,
            "size": _fmt_size(fobj.get("size")),
            "kind": "combined",
            "direct_url": dlink,
            "stream_url": s_url,
            "download_url": dl_url,
            "expires_at": exp,
            "expires_in": DL_EXPIRE_SECONDS,
        })

    if not qualities:
        raise HTTPException(
            422,
            "TeraBox requires a free 'TERABOX_COOKIE' (ndus=...) in Render Environment Variables to unlock direct download links.",
        )

    return {
        "title": title,
        "site": "TeraBox",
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

    if _is_terabox_url(url):
        return _extract_terabox(url, base)

    if _is_tiktok_url(url):
        try:
            return _extract_tiktok_tikwm(url, base)
        except Exception as tt_err:
            logger.warning("TikWM extractor failed, falling back to yt-dlp: %s", tt_err)

    if _is_telegram_url(url):
        try:
            return _extract_telegram_embed(url, base)
        except Exception as tg_err:
            logger.warning("Telegram embed extractor failed, falling back to yt-dlp: %s", tg_err)

    if _is_xhamster_url(url):
        try:
            return _extract_xhamster_fallback(url, base)
        except HTTPException:
            pass
        except Exception as xh_err:
            logger.warning("xHamster direct extractor fallback failed, trying yt-dlp: %s", xh_err)

    try:
        info = _extract_info(url)
    except HTTPException:
        raise
    except Exception as e:
        if _is_xhamster_url(url):
            try:
                return _extract_xhamster_fallback(url, base)
            except Exception as xh_err:
                raise HTTPException(422, f"xHamster extract failed: {str(xh_err)[:180]}")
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
) -> bytes:
    """Rewrite every sub-playlist, segment, and URI="..." in an M3U8 through zero-storage /dl/hls/{token}."""
    def _wrap(uri: str) -> str:
        abs_u = urljoin(origin_url, uri.strip())
        return f"{public_base}/dl/hls/{token}?exp={exp}&sig={sig}&u={_b64u_encode(abs_u)}"

    uri_attr_re = re.compile(r'URI="([^"]+)"')
    out_lines: list[str] = []
    for raw_line in raw_m3u8.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line:
            out_lines.append("")
        elif line.startswith("#"):
            if 'URI="' in line:
                line = uri_attr_re.sub(lambda m: f'URI="{_wrap(m.group(1))}"', line)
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
    req_headers = dict(entry.get("headers") or {})
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header
    proxy = _proxy_url()
    base = _public_base(request)
    is_m3u8_hint = target_url.split("?")[0].lower().endswith(".m3u8")

    # Prefer curl_cffi with Chrome TLS fingerprint (critical for TikTok, xHamster, Pinterest CDNs!)
    try:
        from curl_cffi import requests as cffi_req

        proxies = {"http": proxy, "https": proxy} if proxy else None
        resp = cffi_req.get(
            target_url,
            headers=req_headers,
            proxies=proxies,
            impersonate="chrome",
            stream=True,
            timeout=30,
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
                # NOTE: curl_cffi with stream=True leaves resp.content empty unless read via iter_content()!
                chunks = [c for c in resp.iter_content(chunk_size=65536) if c]
                raw_bytes = b"".join(chunks) if chunks else (resp.content or b"")
                raw_m3u8 = raw_bytes.decode("utf-8", errors="ignore")
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
            body_bytes = _rewrite_m3u8(raw_m3u8, final_url, base, token, exp, sig)
            return StreamingResponse(
                iter([body_bytes]),
                status_code=200,
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store", "Content-Length": str(len(body_bytes))},
            )

        resp_headers: dict[str, str] = {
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
                for chunk in resp.iter_content(chunk_size=65536):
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
    except ImportError:
        pass
    except Exception as e:
        logger.warning("curl_cffi stream failed, trying urllib fallback: %s", e)

    req = urllib.request.Request(target_url, headers=req_headers, method="GET")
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
    final_url = getattr(upstream, "url", None) or target_url
    if is_m3u8_hint or "mpegurl" in ctype.lower() or str(final_url).split("?")[0].lower().endswith(".m3u8"):
        try:
            raw_m3u8 = upstream.read().decode("utf-8", errors="ignore")
        finally:
            try:
                upstream.close()
            except Exception:
                pass
        body_bytes = _rewrite_m3u8(raw_m3u8, str(final_url), base, token, exp, sig)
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
