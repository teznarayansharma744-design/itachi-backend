#!/usr/bin/env python3
"""
Itachi Universe — Automatic YouTube Stream Sync Bot
===================================================
Runs 24/7 on Termux, Hugging Face Spaces, Colab, VPS, or GitHub Actions (--once).

What it does automatically:
1. Deletes all expired / broken cached stream URLs from the backend DB & RAM.
2. Fetches all YouTube lectures from the backend database.
3. Extracts ALL video qualities (1080p, 720p, 480p, 360p, 240p, 144p + M4A audio
   + direct download URL + exact video duration) from a non-blocked IP.
4. Revokes old URLs and saves the fresh multi-quality URLs + thumbnail durations
   into the Render backend DB & RAM.
5. Sleeps until EXACTLY 60 seconds before the earliest URL expires, then wakes up
   automatically to delete expired URLs and refresh them again!

Usage (Termux / Linux / Colab / HF Spaces):
    python3 stream_sync_bot.py --secret "YOUR_ADMIN_PASSWORD"

Or via environment variables:
    export BACKEND_URL="https://itachi-backend.onrender.com"
    export SYNC_SECRET="YOUR_ADMIN_PASSWORD"
    python3 stream_sync_bot.py

One-shot mode (e.g. GitHub Actions cron):
    python3 stream_sync_bot.py --secret "YOUR_ADMIN_PASSWORD" --once
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

DEFAULT_BACKEND_URL = "https://itachi-backend.onrender.com"
REFRESH_BEFORE_EXPIRY_SEC = 60
PACE_DELAY_SEC = 1.0


def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def format_size(num_bytes: int | float | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return ""


def extract_expire_ts(url: str) -> int | None:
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


def api_call(base_url: str, secret: str, method: str, path: str, body: dict | None = None) -> dict:
    url = base_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "X-Sync-Secret": secret,
        "User-Agent": "ItachiStreamSyncBot/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _extract_innertube(video_id: str) -> dict[str, Any] | None:
    clients = [
        (
            "ANDROID",
            "3",
            "20.10.38",
            {"clientName": "ANDROID", "clientVersion": "20.10.38", "androidSdkVersion": 34, "hl": "en", "gl": "IN"},
            "com.google.android.youtube/20.10.38 (Linux; U; Android 14) gzip",
        ),
        (
            "IOS",
            "5",
            "20.10.4",
            {"clientName": "IOS", "clientVersion": "20.10.4", "deviceMake": "Apple", "deviceModel": "iPhone16,2", "osName": "iPhone", "osVersion": "18.3.2.22D82", "hl": "en", "gl": "IN"},
            "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X)",
        ),
    ]
    for name, cid, cver, ctx, ua in clients:
        try:
            payload = {
                "videoId": video_id,
                "contentCheckOk": True,
                "racyCheckOk": True,
                "context": {"client": ctx},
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
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            sd = data.get("streamingData") or {}
            raw_fmts = (sd.get("formats") or []) + (sd.get("adaptiveFormats") or [])
            fmts = []
            for f in raw_fmts:
                u = f.get("url")
                if not u:
                    continue
                mime = (f.get("mimeType") or "").lower()
                is_vid = mime.startswith("video/")
                is_aud = mime.startswith("audio/")
                if not is_vid and not is_aud:
                    continue
                ext = "mp4" if "mp4" in mime else ("webm" if "webm" in mime else ("m4a" if is_aud else "mp4"))
                has_both = is_vid and ("mp4a" in mime or "opus" in mime or f.get("audioQuality"))
                vcodec = "avc1" if ("avc" in mime or (is_vid and "av01" not in mime)) else ("av01" if is_vid else "none")
                acodec = "mp4a" if (is_aud or has_both) else "none"
                fmts.append({
                    "url": u,
                    "protocol": "https",
                    "vcodec": vcodec,
                    "acodec": acodec,
                    "ext": ext,
                    "height": int(f.get("height") or 0),
                    "fps": int(f.get("fps") or 0),
                    "tbr": float(f.get("bitrate") or 0) / 1000.0,
                    "abr": float(f.get("bitrate") or 0) / 1000.0 if is_aud else 0.0,
                    "filesize": int(f.get("contentLength") or 0),
                })
            if not fmts and sd.get("hlsManifestUrl"):
                fmts.append({
                    "url": sd["hlsManifestUrl"],
                    "protocol": "m3u8_native",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "ext": "mp4",
                    "height": 720,
                    "fps": 30,
                    "tbr": 1500,
                })
            if fmts:
                vd = data.get("videoDetails") or {}
                return {
                    "title": vd.get("title") or "YouTube Video",
                    "duration": int(vd.get("lengthSeconds") or 0),
                    "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                    "formats": fmts,
                }
        except Exception as exc:
            log(f"  InnerTube [{name}] failed for {video_id}: {exc}")
    return None


COOKIES_PATH = os.environ.get("COOKIES_PATH", "/data/cookies.txt" if os.path.isdir("/data") else "/tmp/cookies.txt")


def ensure_cookies_from_env() -> str | None:
    import base64, shutil
    b64 = os.environ.get("YT_COOKIES_B64", "").strip()
    if b64 and (not os.path.isfile(COOKIES_PATH) or os.path.getsize(COOKIES_PATH) == 0):
        try:
            raw = base64.b64decode(b64).decode("utf-8", "ignore")
            if raw.strip():
                with open(COOKIES_PATH, "w", encoding="utf-8") as f:
                    f.write(raw)
        except Exception:
            pass
    if not os.path.isfile(COOKIES_PATH) or os.path.getsize(COOKIES_PATH) == 0:
        for bundled in ("cookies.txt", "/app/cookies.txt"):
            if os.path.isfile(bundled) and os.path.getsize(bundled) > 0:
                try:
                    shutil.copy2(bundled, COOKIES_PATH)
                    break
                except Exception:
                    return bundled
    if os.path.isfile(COOKIES_PATH) and os.path.getsize(COOKIES_PATH) > 0:
        return COOKIES_PATH
    return None


def _resolve_js_runtimes() -> dict[str, dict[str, str]]:
    import shutil
    rt: dict[str, dict[str, str]] = {}
    deno_path = None
    try:
        import deno  # type: ignore
        deno_path = deno.find_deno_bin()
    except Exception:
        deno_path = shutil.which("deno")
    rt["deno"] = {"path": str(deno_path)} if deno_path else {}
    node_path = shutil.which("node")
    rt["node"] = {"path": str(node_path)} if node_path else {}
    return rt


def _extract_yt_dlp(video_url: str) -> dict[str, Any] | None:
    try:
        import yt_dlp  # type: ignore
    except ImportError:
        return None
    cpath = ensure_cookies_from_env()
    js_rt = _resolve_js_runtimes()
    log(f"  Using cookies={bool(cpath)} node={js_rt.get('node')} deno={js_rt.get('deno')}")
    attempts: list[tuple[str, list[str] | None, bool]] = []
    if cpath:
        attempts.extend([
            ("default (cookies+js)", None, True),
            ("web_safari (cookies+js)", ["web_safari"], True),
            ("tv+web (cookies+js)", ["tv", "web"], True),
        ])
    attempts.extend([
        ("tv_embedded (js)", ["tv_embedded"], False),
        ("default (js)", None, False),
    ])
    for label, clients, use_c in attempts:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": False,
            "format": "b/bv*+ba/bv*/ba",
            "js_runtimes": js_rt,
            "remote_components": ["ejs:github"],
            "socket_timeout": 25,
        }
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        if use_c and cpath:
            opts["cookiefile"] = cpath
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(video_url, download=False)
                if info and info.get("formats"):
                    return info
        except Exception as exc:
            log(f"  yt-dlp [{label}] failed: {exc}")
    return None


def extract_bundle(video_id: str, video_url: str) -> dict[str, Any] | None:
    vurl = video_url or f"https://www.youtube.com/watch?v={video_id}"
    if ensure_cookies_from_env():
        info = _extract_yt_dlp(vurl) or _extract_innertube(video_id)
    else:
        info = _extract_innertube(video_id) or _extract_yt_dlp(vurl)
    if not info:
        return None

    formats = info.get("formats") or []
    combined_by_h: dict[int, tuple[tuple, dict[str, Any]]] = {}
    video_by_h: dict[int, tuple[tuple, dict[str, Any]]] = {}
    audio_by_ext: dict[str, tuple[tuple, dict[str, Any]]] = {}

    for fmt in formats:
        url = fmt.get("url")
        if not url:
            continue
        proto = fmt.get("protocol") or "https"
        if proto not in ("https", "http", "m3u8_native", "m3u8"):
            continue
        vcodec = fmt.get("vcodec") or "none"
        acodec = fmt.get("acodec") or "none"
        ext = (fmt.get("ext") or "").lower()
        if ext == "mhtml":
            continue
        h = int(fmt.get("height") or 0)
        fps = int(fmt.get("fps") or 0)
        tbr = float(fmt.get("tbr") or 0)
        abr = float(fmt.get("abr") or 0)
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        is_https = 1 if proto in ("https", "http") else 0
        is_mp4 = 1 if ext == "mp4" else 0
        is_avc = 1 if ("avc" in vcodec.lower() or "h264" in vcodec.lower()) else 0

        if vcodec != "none" and acodec != "none":
            score = (is_https, is_mp4, is_avc, tbr)
            if h not in combined_by_h or score > combined_by_h[h][0]:
                combined_by_h[h] = (score, {
                    "key": f"combined_{h}",
                    "kind": "combined",
                    "height": h,
                    "fps": fps,
                    "ext": ext or "mp4",
                    "size": format_size(size),
                    "size_bytes": int(size or 0),
                    "label": f"{h}p" if h else "Default",
                    "url": url,
                })
        elif vcodec != "none" and acodec == "none" and h > 0:
            score = (is_https, is_avc, is_mp4, fps, tbr)
            if h not in video_by_h or score > video_by_h[h][0]:
                video_by_h[h] = (score, {
                    "key": f"video_{h}",
                    "kind": "video",
                    "height": h,
                    "fps": fps,
                    "ext": ext or "mp4",
                    "size": format_size(size),
                    "size_bytes": int(size or 0),
                    "label": f"{h}p",
                    "url": url,
                })
        elif vcodec == "none" and acodec != "none":
            bucket = "m4a" if ext in ("m4a", "mp4") else "webm"
            score = (is_https, abr, tbr)
            if bucket not in audio_by_ext or score > audio_by_ext[bucket][0]:
                audio_by_ext[bucket] = (score, {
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
                })

    best_audio = audio_by_ext.get("m4a", audio_by_ext.get("webm", (None, None)))[1]
    best_audio_url = best_audio["url"] if best_audio else ""

    streams: list[dict[str, Any]] = []
    for h in sorted(set(combined_by_h.keys()) | set(video_by_h.keys()), reverse=True):
        if h in combined_by_h:
            streams.append(dict(combined_by_h[h][1]))
        elif h in video_by_h and best_audio_url:
            streams.append(dict(video_by_h[h][1]))

    if not streams:
        return None

    download_url = ""
    for h in sorted(combined_by_h.keys(), reverse=True):
        cand = combined_by_h[h][1]["url"]
        if ".m3u8" not in cand.lower():
            download_url = cand
            break
    if not download_url:
        download_url = streams[0]["url"]

    now = int(time.time())
    exps = [
        ts for ts in ([extract_expire_ts(s["url"]) for s in streams] + [extract_expire_ts(best_audio_url)])
        if ts and ts > now
    ]
    expires_at = min(exps) if exps else now + 6 * 3600

    return {
        "kind": "youtube_streams",
        "video_id": video_id,
        "title": info.get("title") or "YouTube Video",
        "duration": int(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "expires_at": expires_at,
        "expires_at_ms": expires_at * 1000,
        "audio_url": best_audio_url,
        "audio": best_audio,
        "download_url": download_url,
        "streams": streams,
    }


def run_sync_cycle(base_url: str, secret: str) -> float:
    """Run one complete prune -> extract -> push cycle. Returns seconds until next wake-up."""
    # 1. Delete all expired / broken URLs first
    try:
        pruned = api_call(base_url, secret, "POST", "/admin/streams/sync/prune")
        if pruned.get("deleted"):
            log(f"Deleted {pruned['deleted']} expired stream URL(s) from database.")
    except Exception as exc:
        log(f"Prune warning: {exc}")

    # 2. Fetch all YouTube lectures from DB
    data = api_call(base_url, secret, "GET", "/admin/streams/sync/list")
    items = data.get("items") or []
    pending = [it for it in items if it.get("needs_refresh")]
    log(f"Database scan: {len(items)} YouTube videos total, {len(pending)} need extraction/refresh.")

    ok_count = 0
    fail_count = 0
    earliest_exp: int | None = None
    now = int(time.time())

    # Track existing valid expiries
    for it in items:
        if not it.get("needs_refresh") and int(it.get("expires_at") or 0) > now:
            exp = int(it["expires_at"])
            if earliest_exp is None or exp < earliest_exp:
                earliest_exp = exp

    # 3. Extract all qualities & push to DB (revoking old URLs)
    for idx, it in enumerate(pending, 1):
        vid = it["video_id"]
        vurl = it.get("video_url") or f"https://www.youtube.com/watch?v={vid}"
        bundle = extract_bundle(vid, vurl)
        if not bundle:
            fail_count += 1
            log(f"[{idx}/{len(pending)}] FAILED {vid}")
            continue
        try:
            res = api_call(base_url, secret, "POST", "/admin/streams/sync/push", {
                "video_id": vid,
                "payload": bundle,
            })
            ok_count += 1
            exp = int(res.get("expires_at") or bundle["expires_at"])
            if earliest_exp is None or exp < earliest_exp:
                earliest_exp = exp
            quals = ", ".join(s["label"] for s in bundle["streams"])
            log(f"[{idx}/{len(pending)}] SAVED {vid} ({quals}) dur={bundle['duration']}s")
        except Exception as exc:
            fail_count += 1
            log(f"[{idx}/{len(pending)}] PUSH ERROR {vid}: {exc}")
        time.sleep(PACE_DELAY_SEC)

    log(f"Cycle complete: saved={ok_count}, failed={fail_count}, total={len(items)}")

    if earliest_exp is None:
        return 300.0
    wait_sec = (earliest_exp - REFRESH_BEFORE_EXPIRY_SEC) - time.time()
    return max(30.0, wait_sec)


def main() -> None:
    parser = argparse.ArgumentParser(description="Itachi Universe Automatic YouTube Stream Sync Bot")
    parser.add_argument("--url", default=os.environ.get("BACKEND_URL", DEFAULT_BACKEND_URL), help="Render backend URL")
    parser.add_argument("--secret", default=os.environ.get("SYNC_SECRET") or os.environ.get("ADMIN_PASSWORD", ""), help="Admin password or STREAM_SYNC_SECRET")
    parser.add_argument("--once", action="store_true", help="Run a single sync cycle and exit")
    args = parser.parse_args()

    if not args.secret:
        print("Error: pass --secret YOUR_ADMIN_PASSWORD or set SYNC_SECRET env var.", file=sys.stderr)
        sys.exit(1)

    log(f"Itachi Stream Sync Bot started -> {args.url}")
    while True:
        try:
            sleep_sec = run_sync_cycle(args.url, args.secret)
        except urllib.error.HTTPError as exc:
            log(f"HTTP error from backend: {exc.code} {exc.reason}")
            sleep_sec = 60.0
        except Exception as exc:
            log(f"Sync cycle error: {exc}")
            sleep_sec = 60.0

        if args.once:
            break
        mins = int(sleep_sec // 60)
        secs = int(sleep_sec % 60)
        log(f"Next auto-revoke & refresh in {mins}m {secs}s (60s before earliest expiry)...")
        time.sleep(sleep_sec)


if __name__ == "__main__":
    main()
