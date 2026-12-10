"""
Render-hosted Telegram Stream Sync Bot (Webhook mode, just like reset_bot.py).
==============================================================================
Runs 24/7 inside the Render FastAPI server via Telegram Webhook — you never
need to manually start or keep Termux open!

Render Environment Variables:
  STREAM_BOT_TOKEN      Bot token from @BotFather (required to enable)
  STREAM_BOT_OWNER_ID   Your Telegram numeric User ID (comma-separated allowed)
"""

from __future__ import annotations

import hashlib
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
    next_str = f"{rem // 3600}h {(rem % 3600) // 60}m {rem % 60}s" if valid else "Waiting for streams"
    return (
        "<b>Itachi Stream Bot (Render 24/7)</b>\n\n"
        f"<b>Total YouTube Videos:</b> {total}\n"
        f"<b>Cached & Fresh:</b> {valid}\n"
        f"<b>Pending / Expiring:</b> {pending}\n"
        f"<b>Missing Thumbnail Duration:</b> {no_dur}\n"
        f"<b>Cookies Loaded:</b> {'Yes' if st.get('cookies_loaded') else 'No'}\n"
        f"<b>Auto 60s Pre-Expiry Refresh:</b> {next_str}\n"
        f"<b>Worker:</b> {'Syncing...' if _is_syncing else 'Idle'}\n"
        f"<b>Last Run:</b> {_last_summary}"
    )


def _run_sync_bg(chat_id: int, force_all: bool) -> None:
    global _is_syncing, _last_summary
    if not _sync_lock.acquire(blocking=False):
        _send(chat_id, "Ek sync already chal raha hai, thoda wait karo...")
        return
    _is_syncing = True
    mid = _send(
        chat_id,
        f"<b>{'Force ' if force_all else ''}Stream Sync started...</b>\nPurane expired URLs delete ho rahe hain...",
    )
    try:
        deleted = yt_streams.clear_all_streams() if force_all else yt_streams.prune_expired_streams()
        items = yt_streams.list_sync_targets()
        pending = items if force_all else [it for it in items if it.get("needs_refresh")]
        if not pending:
            _last_summary = f"All {len(items)} already fresh"
            if mid:
                _edit(chat_id, mid, f"<b>All {len(items)} videos already fresh!</b>\nExpired deleted: {deleted}", _keyboard())
            return

        ok = 0
        failed = 0
        last_edit = time.time()
        for idx, it in enumerate(pending, 1):
            vid = it["video_id"]
            vurl = it.get("video_url") or f"https://www.youtube.com/watch?v={vid}"
            try:
                yt_streams.get_youtube_streams(vurl, vid, force_refresh=True)
                ok += 1
            except Exception as exc:
                failed += 1
                logger.warning("streambot sync failed for %s: %s", vid, exc)

            if mid and (time.time() - last_edit >= 3.0 or idx == len(pending)):
                pct = int((idx * 100) / max(1, len(pending)))
                _edit(
                    chat_id,
                    mid,
                    f"<b>Syncing Streams ({pct}%)</b>\n"
                    f"Progress: <code>{idx}/{len(pending)}</code>\n"
                    f"Saved: <b>{ok}</b> | Failed: <b>{failed}</b>\n"
                    f"Deleted Expired: <b>{deleted}</b>",
                )
                last_edit = time.time()
            time.sleep(0.5)

        _last_summary = f"Saved {ok}/{len(pending)}, Failed {failed}"
        extra = ""
        if ok == 0 and failed > 0:
            extra = (
                "\n\n<i>Note: Render IP par YouTube 403 aa raha hai. "
                "Render Environment me <code>YT_COOKIES_B64</code> ya <code>YT_PROXY</code> add karo, "
                "ya naya Android APK install karo (usme phone se direct extraction chalta hai).</i>"
            )
        if mid:
            _edit(
                chat_id,
                mid,
                f"<b>Stream Sync Complete</b>\n\n"
                f"<b>Saved:</b> {ok}/{len(pending)}\n"
                f"<b>Failed:</b> {failed}\n"
                f"<b>Expired Deleted:</b> {deleted}{extra}",
                _keyboard(),
            )
    finally:
        _is_syncing = False
        _sync_lock.release()


def _run_durations_bg(chat_id: int) -> None:
    mid = _send(chat_id, "<b>Fetching missing thumbnail durations...</b>")
    updated = yt_streams.backfill_missing_durations()
    text = f"<b>Thumbnail Durations Updated!</b>\nUpdated <b>{updated}</b> lectures in database."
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
            "Ye bot seedha aapke Render server ke andar 24/7 chalta hai (OTP bot ki tarah) — "
            "kabhi alag se start nahi karna padega.\n\n"
            "<b>Commands:</b>\n"
            "/status — Live DB, cache & expiry status\n"
            "/sync — Pending/expiring videos sync karo\n"
            "/force_sync — Sabhi URLs revoke karke fresh extract karo\n"
            "/prune — Expired URLs delete karo\n"
            "/durations — Sabhi missing thumbnail durations fill karo\n"
            "/clear — Sabhi cached URLs delete karo",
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
            _answer_cb(cb_id, "Starting sync...")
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
        text = (msg.get("text") or "").strip()
        if chat_id and text.startswith("/"):
            if not _is_owner(from_id):
                _send(chat_id, "Access denied. Owner only bot.")
            else:
                _handle_command(chat_id, text)
    return {"ok": True}
