"""
Render-hosted Telegram Stream Sync Bot (Webhook mode, just like reset_bot.py).
==============================================================================
Runs 24/7 inside the Render FastAPI server via Telegram Webhook — you never
need to manually start or keep Termux open!

Features:
- Live visual progress bar ([████████░░░░░░░░] 50%) updating in real time with
  Extracted, Remaining, Failed, Current Video ID, Elapsed/ETA, and Last Error.
- Send your YouTube `cookies.txt` directly to the bot to save it permanently in
  PostgreSQL DB (fixes Render datacenter IP 403 errors permanently).
- One-tap buttons for Sync Pending, Force Refresh All, Delete Expired, Fix All
  Thumbnail Durations, Clear All URLs, and Live Status.

Render Environment Variables:
  STREAM_BOT_TOKEN      Bot token from @BotFather (required to enable)
  STREAM_BOT_OWNER_ID   Your Telegram numeric User ID (comma-separated allowed)
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import threading
import time
import urllib.request
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from . import config, yt_streams

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/streambot")

TOKEN = os.environ.get("STREAM_BOT_TOKEN", "").strip()
_sync_lock = threading.Lock()
_is_syncing = False
_last_summary = "Not run yet"


def _owner_ids() -> set[int]:
    raw = os.environ.get("STREAM_BOT_OWNER_ID", "") or os.environ.get("OWNER_ID", "")
    out: set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if p.isdigit():
            out.add(int(p))
    return out


def ready() -> bool:
    return bool(TOKEN and config.PUBLIC_URL and config.SECRET_KEY)


def _secret() -> str:
    return hashlib.sha256(("streambot" + config.SECRET_KEY).encode()).hexdigest()[:32]


def _call(method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _download_tg_file(file_id: str) -> str:
    info = _call("getFile", {"file_id": file_id})
    fpath = (info.get("result") or {}).get("file_path")
    if not fpath:
        raise RuntimeError("Could not get file path from Telegram.")
    url = f"https://api.telegram.org/file/bot{TOKEN}/{fpath}"
    with urllib.request.urlopen(url, timeout=20) as r:
        return r.read().decode("utf-8", "ignore")


def set_webhook() -> None:
    if not ready():
        return
    try:
        _call(
            "setWebhook",
            {
                "url": f"{config.PUBLIC_URL}/streambot/tg/{_secret()}",
                "secret_token": _secret(),
                "allowed_updates": ["message", "callback_query"],
            },
        )
        logger.info("streambot: webhook set on Render.")
    except Exception as exc:
        logger.warning("streambot: could not set webhook: %s", exc)


def _send(chat_id: int, text: str, markup: dict | None = None) -> int | None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if markup:
        payload["reply_markup"] = markup
    try:
        res = _call("sendMessage", payload)
        return (res.get("result") or {}).get("message_id")
    except Exception as exc:
        logger.warning("streambot send failed: %s", exc)
        return None


def _edit(chat_id: int, message_id: int, text: str, markup: dict | None = None) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if markup:
        payload["reply_markup"] = markup
    try:
        _call("editMessageText", payload)
    except Exception:
        pass


def _answer_cb(cb_id: str, text: str = "") -> None:
    try:
        _call("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
    except Exception:
        pass


def _bar(done: int, total: int, width: int = 16) -> str:
    if total <= 0:
        return "░" * width + " 0%"
    pct = min(100, max(0, int((done * 100) / total)))
    filled = int((done * width) / total)
    return "█" * filled + "░" * (width - filled) + f" {pct}%"


def _fmt_dur(sec: float) -> str:
    s = max(0, int(sec))
    if s >= 3600:
        return f"{s // 3600}h {(s % 3600) // 60}m {s % 60}s"
    if s >= 60:
        return f"{s // 60}m {s % 60}s"
    return f"{s}s"


def _keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Sync Pending Now", "callback_data": "sync"},
                {"text": "Status", "callback_data": "status"},
            ],
            [
                {"text": "Force Refresh All", "callback_data": "force_sync"},
                {"text": "Delete Expired", "callback_data": "prune"},
            ],
            [
                {"text": "Fix All Durations", "callback_data": "durations"},
                {"text": "Clear All URLs", "callback_data": "clear"},
            ],
        ]
    }


def _status_text() -> str:
    items = yt_streams.list_sync_targets()
    total = len(items)
    valid = sum(1 for it in items if it.get("cached") and not it.get("needs_refresh"))
    pending = sum(1 for it in items if it.get("needs_refresh"))
    no_dur = sum(1 for it in items if int(it.get("duration") or 0) <= 0)
    st = yt_streams.get_streams_status()
    rem = int(st.get("next_refresh_in_s") or 0)
    next_str = _fmt_dur(rem) if valid else "Waiting for streams"
    cookies_str = "Loaded (OK)" if st.get("cookies_loaded") else "Not Set (send cookies.txt here!)"
    return (
        "<b>Itachi Stream Bot (Render 24/7)</b>\n\n"
        f"<code>[{_bar(valid, total)}]</code>\n\n"
        f"<b>Total YouTube Videos:</b> {total}\n"
        f"<b>Extracted & Fresh:</b> {valid}\n"
        f"<b>Remaining / Pending:</b> {pending}\n"
        f"<b>Missing Thumbnail Duration:</b> {no_dur}\n"
        f"<b>YouTube Cookies:</b> {cookies_str}\n"
        f"<b>Next Auto-Refresh (60s before expiry):</b> {next_str}\n"
        f"<b>Worker:</b> {'Syncing...' if _is_syncing else 'Idle'}\n"
        f"<b>Last Run:</b> {html.escape(_last_summary)}"
    )


def _run_sync_bg(chat_id: int, force_all: bool) -> None:
    global _is_syncing, _last_summary
    if not _sync_lock.acquire(blocking=False):
        _send(chat_id, "Ek sync already chal raha hai, thoda wait karo...")
        return
    _is_syncing = True
    started = time.time()
    mid = _send(
        chat_id,
        f"<b>{'Force ' if force_all else ''}Stream Extraction Starting...</b>\n"
        f"<code>[{_bar(0, 1)}]</code>\n"
        "Purane expired URLs delete ho rahe hain...",
    )
    try:
        deleted = yt_streams.clear_all_streams() if force_all else yt_streams.prune_expired_streams()
        items = yt_streams.list_sync_targets()
        pending = items if force_all else [it for it in items if it.get("needs_refresh")]
        total = len(pending)

        if total == 0:
            _last_summary = f"All {len(items)} already fresh"
            if mid:
                _edit(
                    chat_id,
                    mid,
                    f"<b>All {len(items)} videos already fresh!</b>\n"
                    f"<code>[{_bar(len(items), max(1, len(items)))}]</code>\n"
                    f"Expired Deleted: <b>{deleted}</b>",
                    _keyboard(),
                )
            return

        ok = 0
        failed = 0
        last_err = ""
        last_edit = 0.0

        for idx, it in enumerate(pending, 1):
            vid = it["video_id"]
            vurl = it.get("video_url") or f"https://www.youtube.com/watch?v={vid}"
            rem = total - idx
            elapsed = time.time() - started

            # Show current video BEFORE extraction starts so user sees live movement immediately
            if mid and (time.time() - last_edit >= 2.0 or idx == 1):
                eta = (elapsed / max(1, idx - 1)) * (total - idx + 1) if idx > 1 else 0
                eta_str = f" | ETA: ~{_fmt_dur(eta)}" if eta > 0 else ""
                err_line = f"\n<b>Last Error:</b> <code>{html.escape(last_err[:120])}</code>" if last_err else ""
                _edit(
                    chat_id,
                    mid,
                    f"<b>Extracting YouTube Streams (Live)</b>\n\n"
                    f"<code>[{_bar(idx - 1, total)}]</code>\n\n"
                    f"<b>Extracted:</b> {ok}\n"
                    f"<b>Failed:</b> {failed}\n"
                    f"<b>Remaining:</b> {total - (idx - 1)} / {total}\n"
                    f"<b>Current Video:</b> <code>{vid}</code>\n"
                    f"<b>Elapsed:</b> {_fmt_dur(elapsed)}{eta_str}"
                    f"{err_line}",
                )
                last_edit = time.time()

            try:
                yt_streams.get_youtube_streams(vurl, vid, force_refresh=True)
                ok += 1
            except Exception as exc:
                failed += 1
                last_err = str(exc)
                logger.warning("streambot sync failed for %s: %s", vid, exc)

            # Live progress bar update every ~2 seconds & on final item
            if mid and (time.time() - last_edit >= 2.0 or idx == total):
                elapsed = time.time() - started
                eta = (elapsed / idx) * rem if rem > 0 else 0
                eta_str = f" | ETA: ~{_fmt_dur(eta)}" if rem > 0 else ""
                err_line = f"\n<b>Last Error:</b> <code>{html.escape(last_err[:120])}</code>" if last_err else ""
                _edit(
                    chat_id,
                    mid,
                    f"<b>Extracting YouTube Streams (Live)</b>\n\n"
                    f"<code>[{_bar(idx, total)}]</code>\n\n"
                    f"<b>Extracted:</b> {ok}\n"
                    f"<b>Failed:</b> {failed}\n"
                    f"<b>Remaining:</b> {rem} / {total}\n"
                    f"<b>Last Video:</b> <code>{vid}</code>\n"
                    f"<b>Elapsed:</b> {_fmt_dur(elapsed)}{eta_str}"
                    f"{err_line}",
                )
                last_edit = time.time()
            time.sleep(0.35)

        elapsed = time.time() - started
        _last_summary = f"Extracted {ok}/{total}, Failed {failed} ({_fmt_dur(elapsed)})"
        hint = ""
        if ok == 0 and failed > 0:
            hint = (
                "\n\n<b>Fix 403 on Render:</b> YouTube Render IP ko block kar raha hai.\n"
                "Bas apna YouTube <code>cookies.txt</code> file isi bot me bhej do (ya Render me <code>YT_PROXY</code> set karo) "
                "— uske baad 100% videos extract hone lagenge!"
            )
        final_text = (
            f"<b>Stream Sync Complete!</b>\n\n"
            f"<code>[{_bar(total, total)}]</code>\n\n"
            f"<b>Extracted (All Qualities):</b> {ok}\n"
            f"<b>Failed:</b> {failed}\n"
            f"<b>Remaining:</b> 0 / {total}\n"
            f"<b>Expired Deleted:</b> {deleted}\n"
            f"<b>Time Taken:</b> {_fmt_dur(elapsed)}"
            f"{hint}"
        )
        if mid:
            _edit(chat_id, mid, final_text, _keyboard())
        else:
            _send(chat_id, final_text, _keyboard())
    finally:
        _is_syncing = False
        _sync_lock.release()


def _run_durations_bg(chat_id: int) -> None:
    mid = _send(
        chat_id,
        f"<b>Backfilling Thumbnail Durations...</b>\n<code>[{_bar(0, 1)}]</code>",
    )
    updated = yt_streams.backfill_missing_durations()
    text = (
        f"<b>Thumbnail Durations Updated!</b>\n\n"
        f"<code>[{_bar(1, 1)}]</code>\n\n"
        f"Updated <b>{updated}</b> lectures in database. App refresh karte hi sabhi thumbnails par duration dikhega!"
    )
    if mid:
        _edit(chat_id, mid, text, _keyboard())
    else:
        _send(chat_id, text, _keyboard())


def _is_owner(user_id: int | None) -> bool:
    owners = _owner_ids()
    if not owners:
        return True
    return user_id in owners


def _handle_command(chat_id: int, text: str) -> None:
    cmd = text.strip().split()[0].lower().split("@")[0]
    if cmd in ("/start", "/help"):
        _send(
            chat_id,
            "<b>Itachi Stream Bot — Render 24/7</b>\n\n"
            "Ye bot aapke Render server ke andar 24/7 chalta hai — live progress bar ke saath "
            "sabhi YouTube lectures ki saari qualities extract karta hai, expired URLs delete karta hai, "
            "aur expire hone se <b>60s pehle</b> auto-refresh karta hai.\n\n"
            "<b>Commands:</b>\n"
            "/status — Live progress bar, DB & expiry status\n"
            "/sync — Pending videos extract karo (live progress bar)\n"
            "/force_sync — Sabhi URLs revoke karke fresh extract karo\n"
            "/prune — Expired URLs delete karo\n"
            "/durations — Sabhi missing thumbnail durations fill karo\n"
            "/clear — Sabhi cached URLs delete karo\n\n"
            "<i>Tip: Agar Render IP par YouTube 403 aaye, to seedha apna <code>cookies.txt</code> file is chat me bhej do — bot use permanently DB me save kar lega!</i>",
            _keyboard(),
        )
    elif cmd == "/status":
        _send(chat_id, _status_text(), _keyboard())
    elif cmd == "/sync":
        threading.Thread(target=_run_sync_bg, args=(chat_id, False), daemon=True).start()
    elif cmd == "/force_sync":
        threading.Thread(target=_run_sync_bg, args=(chat_id, True), daemon=True).start()
    elif cmd == "/prune":
        deleted = yt_streams.prune_expired_streams()
        _send(chat_id, f"Deleted <b>{deleted}</b> expired stream URLs from DB + RAM.", _keyboard())
    elif cmd == "/clear":
        cleared = yt_streams.clear_all_streams()
        _send(chat_id, f"Cleared <b>{cleared}</b> cached stream URLs from DB + RAM.", _keyboard())
    elif cmd == "/durations":
        threading.Thread(target=_run_durations_bg, args=(chat_id,), daemon=True).start()


@router.post("/tg/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if not ready() or secret != _secret():
        raise HTTPException(403, "Forbidden")
    header_sec = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if header_sec and header_sec != _secret():
        raise HTTPException(403, "Forbidden")

    upd = await request.json()
    if "callback_query" in upd:
        cb = upd["callback_query"]
        cb_id = cb.get("id", "")
        from_id = (cb.get("from") or {}).get("id")
        chat_id = ((cb.get("message") or {}).get("chat") or {}).get("id")
        data = cb.get("data", "")
        if not _is_owner(from_id):
            _answer_cb(cb_id, "Unauthorized")
            return {"ok": True}
        if not chat_id:
            return {"ok": True}
        if data == "status":
            _answer_cb(cb_id, "Loading status...")
            _send(chat_id, _status_text(), _keyboard())
        elif data == "sync":
            _answer_cb(cb_id, "Starting live sync...")
            threading.Thread(target=_run_sync_bg, args=(chat_id, False), daemon=True).start()
        elif data == "force_sync":
            _answer_cb(cb_id, "Force refreshing...")
            threading.Thread(target=_run_sync_bg, args=(chat_id, True), daemon=True).start()
        elif data == "prune":
            _answer_cb(cb_id, "Deleting expired...")
            deleted = yt_streams.prune_expired_streams()
            _send(chat_id, f"Deleted <b>{deleted}</b> expired stream URLs.", _keyboard())
        elif data == "clear":
            _answer_cb(cb_id, "Clearing all...")
            cleared = yt_streams.clear_all_streams()
            _send(chat_id, f"Cleared <b>{cleared}</b> cached stream URLs.", _keyboard())
        elif data == "durations":
            _answer_cb(cb_id, "Fixing durations...")
            threading.Thread(target=_run_durations_bg, args=(chat_id,), daemon=True).start()
        return {"ok": True}

    if "message" in upd:
        msg = upd["message"]
        from_id = (msg.get("from") or {}).get("id")
        chat_id = (msg.get("chat") or {}).get("id")
        if not chat_id:
            return {"ok": True}

        # Handle cookies.txt document upload directly in Telegram!
        doc = msg.get("document")
        if doc:
            if not _is_owner(from_id):
                _send(chat_id, "Access denied. Owner only bot.")
                return {"ok": True}
            fname = (doc.get("file_name") or "").lower()
            if fname.endswith(".txt"):
                try:
                    raw = _download_tg_file(doc["file_id"])
                    if "youtube.com" not in raw and "Netscape" not in raw:
                        _send(chat_id, "Ye valid YouTube <code>cookies.txt</code> file nahi lag rahi (Netscape format chahiye).")
                    else:
                        cnt = yt_streams.save_cookies_text(raw)
                        _send(
                            chat_id,
                            f"<b>YouTube Cookies Saved Permanently ({cnt} entries)!</b>\n"
                            "Ab <b>Sync Pending Now</b> dabao — Render se bina 403 ke sabhi videos extract ho jayenge!",
                            _keyboard(),
                        )
                except Exception as exc:
                    _send(chat_id, f"Cookies save failed: <code>{html.escape(str(exc))}</code>")
            return {"ok": True}

        text = (msg.get("text") or "").strip()
        if text.startswith("/"):
            if not _is_owner(from_id):
                _send(chat_id, "Access denied. Owner only bot.")
            else:
                _handle_command(chat_id, text)
    return {"ok": True}
