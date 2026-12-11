#!/usr/bin/env python3
"""
Itachi Universe — Automatic Telegram Stream Sync Bot
====================================================
Zero-dependency Python 3 Telegram Bot (works on Termux, HF Spaces, Colab, VPS).

Features:
- Connects to Itachi Backend (/admin/streams/sync/*) using your ADMIN_PASSWORD.
- Automatically deletes expired URLs from DB + RAM.
- Extracts ALL qualities (1080p, 720p, 480p, 360p, 240p, 144p + M4A audio +
  exact thumbnail duration) from a non-blocked IP and saves them into DB + RAM.
- Automatic 24/7 scheduler wakes up EXACTLY 60 seconds before the earliest URL
  expires, revokes/deletes expired URLs, extracts fresh URLs, and notifies you
  on Telegram!
- Full interactive Telegram control panel with inline buttons + commands:
    /start, /status, /sync, /force_sync, /prune, /clear, /auto on|off

Usage:
    python3 telegram_stream_bot.py \
        --token "YOUR_TELEGRAM_BOT_TOKEN" \
        --owner "YOUR_TELEGRAM_USER_ID" \
        --secret "YOUR_ADMIN_PASSWORD"

Or via environment variables:
    export TG_BOT_TOKEN="123456:ABC..."
    export OWNER_ID="123456789"
    export SYNC_SECRET="YOUR_ADMIN_PASSWORD"
    export BACKEND_URL="https://itachi-backend.onrender.com"
    python3 telegram_stream_bot.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

import stream_sync_bot as sync_core

DEFAULT_BACKEND_URL = "https://itachi-backend.onrender.com"
REFRESH_BEFORE_EXPIRY_SEC = 60


class TelegramBot:
    def __init__(self, token: str, owner_ids: set[int], backend_url: str, secret: str) -> None:
        self.token = token.strip()
        self.owner_ids = owner_ids
        self.backend_url = backend_url.rstrip("/")
        self.secret = secret.strip()
        self.api_base = f"https://api.telegram.org/bot{self.token}"

        self.auto_enabled = True
        self.sync_lock = threading.Lock()
        self.is_syncing = False
        self.wake_event = threading.Event()
        self.stop_requested = threading.Event()
        self.next_wake_ts: float = 0.0
        self.last_summary: str = "Not run yet"
        self.notify_chat_id: int | None = next(iter(owner_ids), None)

    # ---------- Telegram Bot API helpers (pure stdlib) ----------

    def tg_call(self, method: str, params: dict[str, Any] | None = None, timeout: int = 35) -> dict[str, Any]:
        url = f"{self.api_base}/{method}"
        data = json.dumps(params or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "ItachiTelegramStreamBot/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))

    def download_tg_file(self, file_id: str) -> str:
        info = self.tg_call("getFile", {"file_id": file_id}, timeout=15)
        fpath = (info.get("result") or {}).get("file_path")
        if not fpath:
            raise RuntimeError("Could not get file path from Telegram.")
        url = f"https://api.telegram.org/file/bot{self.token}/{fpath}"
        with urllib.request.urlopen(url, timeout=20) as r:
            return r.read().decode("utf-8", "ignore")

    def send_msg(self, chat_id: int, text: str, reply_markup: dict | None = None) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            res = self.tg_call("sendMessage", payload, timeout=15)
            return res.get("result", {}).get("message_id")
        except Exception as exc:
            sync_core.log(f"Telegram sendMessage failed: {exc}")
            return None

    def edit_msg(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            self.tg_call("editMessageText", payload, timeout=15)
        except Exception:
            pass

    def answer_cb(self, cb_id: str, text: str = "") -> None:
        try:
            self.tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": text}, timeout=10)
        except Exception:
            pass

    def main_keyboard(self) -> dict[str, Any]:
        auto_label = "Auto 60s Sync: ON" if self.auto_enabled else "Auto 60s Sync: OFF"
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
                    {"text": "Clear All URLs", "callback_data": "clear"},
                    {"text": "Stop Sync", "callback_data": "stop"},
                ],
                [
                    {"text": auto_label, "callback_data": "toggle_auto"},
                ],
            ]
        }

    # ---------- Backend & Sync operations ----------

    def format_status(self) -> str:
        try:
            data = sync_core.api_call(self.backend_url, self.secret, "GET", "/admin/streams/sync/list")
            items = data.get("items") or []
            total = len(items)
            valid = sum(1 for it in items if it.get("cached") and not it.get("needs_refresh"))
            pending = sum(1 for it in items if it.get("needs_refresh"))
            no_dur = sum(1 for it in items if int(it.get("duration") or 0) <= 0)
            now = int(time.time())
            exps = [int(it["expires_at"]) for it in items if int(it.get("expires_at") or 0) > now]
            if exps:
                rem = max(0, min(exps) - REFRESH_BEFORE_EXPIRY_SEC - now)
                next_str = f"{rem // 3600}h {(rem % 3600) // 60}m {rem % 60}s"
            else:
                next_str = "Pending extraction"
            state = "Running now..." if self.is_syncing else "Idle"
            auto_str = "ON (60s before expiry)" if self.auto_enabled else "OFF"
            return (
                "<b>Itachi Stream Sync Bot — Status</b>\n\n"
                f"<b>Total YouTube Videos:</b> {total}\n"
                f"<b>Cached & Fresh:</b> {valid}\n"
                f"<b>Pending / Expiring:</b> {pending}\n"
                f"<b>Missing Duration:</b> {no_dur}\n"
                f"<b>Next Auto-Refresh:</b> {next_str}\n"
                f"<b>YouTube Cookies:</b> {'Loaded' if sync_core.ensure_cookies_from_env() else 'Not Set (send cookies.txt here)'}\n"
                f"<b>Auto-Sync:</b> {auto_str}\n"
                f"<b>Worker:</b> {state}\n"
                f"<b>Last Run:</b> {self.last_summary}"
            )
        except Exception as exc:
            return f"<b>Backend error:</b> <code>{exc}</code>"

    def run_sync_job(self, chat_id: int | None, force_all: bool = False, reason: str = "manual") -> float:
        if not self.sync_lock.acquire(blocking=False):
            if chat_id:
                self.send_msg(chat_id, "Ek sync already chal raha hai, thoda wait karo...")
            return 60.0

        self.is_syncing = True
        self.stop_requested.clear()
        status_mid: int | None = None
        try:
            if chat_id:
                status_mid = self.send_msg(
                    chat_id,
                    f"<b>Starting {'Force ' if force_all else ''}Stream Sync ({reason})...</b>\n"
                    "Purane expired URLs delete ho rahe hain...",
                )

            deleted = 0
            try:
                if force_all:
                    res = sync_core.api_call(self.backend_url, self.secret, "POST", "/admin/streams/clear")
                    deleted = int(res.get("cleared") or 0)
                else:
                    res = sync_core.api_call(self.backend_url, self.secret, "POST", "/admin/streams/sync/prune")
                    deleted = int(res.get("deleted") or 0)
            except Exception as exc:
                sync_core.log(f"Prune/Clear warning: {exc}")

            data = sync_core.api_call(self.backend_url, self.secret, "GET", "/admin/streams/sync/list")
            items = data.get("items") or []
            pending = items if force_all else [it for it in items if it.get("needs_refresh")]

            now = int(time.time())
            earliest_exp: int | None = None
            for it in items:
                if not force_all and not it.get("needs_refresh") and int(it.get("expires_at") or 0) > now:
                    exp = int(it["expires_at"])
                    if earliest_exp is None or exp < earliest_exp:
                        earliest_exp = exp

            ok = 0
            failed = 0
            last_edit = time.time()

            if not pending:
                self.last_summary = f"All {len(items)} videos already fresh ({datetime.now().strftime('%H:%M')})"
                if chat_id and status_mid:
                    self.edit_msg(
                        chat_id,
                        status_mid,
                        f"<b>All {len(items)} videos already fresh!</b>\nExpired deleted: {deleted}",
                        self.main_keyboard(),
                    )
            else:
                stop_kb = {"inline_keyboard": [[{"text": "Stop Sync", "callback_data": "stop"}]]}
                stopped = False
                for idx, it in enumerate(pending, 1):
                    if self.stop_requested.is_set():
                        stopped = True
                        break
                    vid = it["video_id"]
                    vurl = it.get("video_url") or f"https://www.youtube.com/watch?v={vid}"
                    bundle = sync_core.extract_bundle(vid, vurl)
                    if bundle:
                        try:
                            res = sync_core.api_call(
                                self.backend_url,
                                self.secret,
                                "POST",
                                "/admin/streams/sync/push",
                                {"video_id": vid, "payload": bundle},
                            )
                            ok += 1
                            exp = int(res.get("expires_at") or bundle["expires_at"])
                            if earliest_exp is None or exp < earliest_exp:
                                earliest_exp = exp
                        except Exception as exc:
                            failed += 1
                            sync_core.log(f"Push error {vid}: {exc}")
                    else:
                        failed += 1

                    # Update live progress in Telegram every ~3 seconds
                    if chat_id and status_mid and (time.time() - last_edit >= 3.0 or idx == len(pending)):
                        pct = int((idx * 100) / max(1, len(pending)))
                        self.edit_msg(
                            chat_id,
                            status_mid,
                            f"<b>Syncing YouTube Streams ({pct}%)</b>\n"
                            f"Progress: <code>{idx}/{len(pending)}</code>\n"
                            f"Saved: <b>{ok}</b> | Failed: <b>{failed}</b>\n"
                            f"Expired Deleted: <b>{deleted}</b>",
                            stop_kb,
                        )
                        last_edit = time.time()
                    time.sleep(0.8)

                self.last_summary = f"Saved {ok}/{len(pending)}, Failed {failed} ({datetime.now().strftime('%H:%M')})"
                next_wait = 300.0
                if earliest_exp:
                    next_wait = max(30.0, (earliest_exp - REFRESH_BEFORE_EXPIRY_SEC) - time.time())
                hrs = int(next_wait // 3600)
                mins = int((next_wait % 3600) // 60)
                title_line = f"Stream Sync Stopped ({reason})" if stopped else f"Stream Sync Complete ({reason})"
                rem_left = max(0, len(pending) - ok - failed)
                done_text = (
                    f"<b>{title_line}</b>\n\n"
                    f"<b>Saved (All Qualities + Duration):</b> {ok}/{len(pending)}\n"
                    f"<b>Failed:</b> {failed}\n"
                    f"<b>Remaining:</b> {rem_left}\n"
                    f"<b>Expired Deleted:</b> {deleted}\n"
                    f"<b>Next Auto-Refresh (60s before expiry):</b> {hrs}h {mins}m"
                )
                if chat_id and status_mid:
                    self.edit_msg(chat_id, status_mid, done_text, self.main_keyboard())
                elif chat_id:
                    self.send_msg(chat_id, done_text, self.main_keyboard())
                return next_wait

            if earliest_exp:
                return max(30.0, (earliest_exp - REFRESH_BEFORE_EXPIRY_SEC) - time.time())
            return 300.0
        except Exception as exc:
            sync_core.log(f"Sync job error: {exc}")
            if chat_id and status_mid:
                self.edit_msg(chat_id, status_mid, f"<b>Sync error:</b> <code>{exc}</code>", self.main_keyboard())
            return 60.0
        finally:
            self.is_syncing = False
            self.sync_lock.release()

    # ---------- Background 60s Pre-Expiry Auto-Scheduler ----------

    def auto_scheduler_loop(self) -> None:
        sync_core.log("Auto 60s pre-expiry scheduler thread started.")
        time.sleep(2.0)
        while True:
            if not self.auto_enabled:
                self.wake_event.clear()
                self.wake_event.wait(timeout=30.0)
                continue

            wait_sec = self.run_sync_job(self.notify_chat_id, force_all=False, reason="auto-60s")
            self.next_wake_ts = time.time() + wait_sec
            sync_core.log(f"Auto scheduler sleeping {int(wait_sec)}s (60s before earliest expiry).")
            self.wake_event.clear()
            self.wake_event.wait(timeout=wait_sec)

    # ---------- Telegram Command & Button Handlers ----------

    def is_owner(self, user_id: int | None) -> bool:
        if not self.owner_ids:
            return True
        return user_id in self.owner_ids

    def handle_command(self, chat_id: int, text: str) -> None:
        self.notify_chat_id = chat_id
        cmd = text.strip().split()[0].lower().split("@")[0]
        parts = text.strip().split()

        if cmd in ("/start", "/help"):
            self.send_msg(
                chat_id,
                "<b>Itachi Automatic Stream Sync Bot</b>\n\n"
                "Ye bot database se sabhi YouTube lectures ki saari qualities (1080p–144p + audio + thumbnail duration) "
                "extract karke DB me save karta hai, expired URLs delete karta hai, aur expire hone ke "
                "<b>exact 60 second pehle</b> automatically revoke & refresh karta hai.\n\n"
                "<b>Commands:</b>\n"
                "/status — Live DB & cache status\n"
                "/sync — Pending/expiring videos sync karo\n"
                "/force_sync — Sabhi URLs revoke karke fresh extract karo\n"
                "/prune — Sirf expired URLs delete karo\n"
                "/clear — Sabhi cached URLs delete karo\n"
                "/auto on | /auto off — Auto 60s refresh toggle karo",
                self.main_keyboard(),
            )
        elif cmd == "/status":
            self.send_msg(chat_id, self.format_status(), self.main_keyboard())
        elif cmd == "/sync":
            threading.Thread(target=self.run_sync_job, args=(chat_id, False, "manual"), daemon=True).start()
        elif cmd == "/force_sync":
            threading.Thread(target=self.run_sync_job, args=(chat_id, True, "force"), daemon=True).start()
        elif cmd == "/stop":
            if self.is_syncing:
                self.stop_requested.set()
                self.send_msg(chat_id, "Stopping sync after current video...", self.main_keyboard())
            else:
                self.send_msg(chat_id, "Abhi koi sync chal nahi raha hai.", self.main_keyboard())
        elif cmd == "/prune":
            try:
                res = sync_core.api_call(self.backend_url, self.secret, "POST", "/admin/streams/sync/prune")
                self.send_msg(chat_id, f"Deleted <b>{res.get('deleted', 0)}</b> expired stream URLs.", self.main_keyboard())
            except Exception as exc:
                self.send_msg(chat_id, f"Prune failed: <code>{exc}</code>")
        elif cmd == "/clear":
            try:
                res = sync_core.api_call(self.backend_url, self.secret, "POST", "/admin/streams/clear")
                self.send_msg(chat_id, f"Cleared <b>{res.get('cleared', 0)}</b> cached stream URLs from DB + RAM.", self.main_keyboard())
            except Exception as exc:
                self.send_msg(chat_id, f"Clear failed: <code>{exc}</code>")
        elif cmd == "/auto":
            arg = parts[1].lower() if len(parts) > 1 else ""
            if arg in ("on", "1", "true"):
                self.auto_enabled = True
                self.wake_event.set()
            elif arg in ("off", "0", "false"):
                self.auto_enabled = False
            else:
                self.auto_enabled = not self.auto_enabled
                if self.auto_enabled:
                    self.wake_event.set()
            self.send_msg(
                chat_id,
                f"Auto 60s Pre-Expiry Sync is now <b>{'ON' if self.auto_enabled else 'OFF'}</b>.",
                self.main_keyboard(),
            )

    def handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb.get("id", "")
        from_id = (cb.get("from") or {}).get("id")
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        data = cb.get("data", "")

        if not self.is_owner(from_id):
            self.answer_cb(cb_id, "Unauthorized")
            return
        if not chat_id:
            return
        self.notify_chat_id = chat_id

        if data == "status":
            self.answer_cb(cb_id, "Checking status...")
            self.send_msg(chat_id, self.format_status(), self.main_keyboard())
        elif data == "sync":
            self.answer_cb(cb_id, "Starting sync...")
            threading.Thread(target=self.run_sync_job, args=(chat_id, False, "button"), daemon=True).start()
        elif data == "force_sync":
            self.answer_cb(cb_id, "Force refreshing all...")
            threading.Thread(target=self.run_sync_job, args=(chat_id, True, "force"), daemon=True).start()
        elif data == "stop":
            if self.is_syncing:
                self.stop_requested.set()
                self.answer_cb(cb_id, "Stopping sync...")
            else:
                self.answer_cb(cb_id, "No sync running")
        elif data == "prune":
            self.answer_cb(cb_id, "Deleting expired...")
            self.handle_command(chat_id, "/prune")
        elif data == "clear":
            self.answer_cb(cb_id, "Clearing all URLs...")
            self.handle_command(chat_id, "/clear")
        elif data == "toggle_auto":
            self.auto_enabled = not self.auto_enabled
            if self.auto_enabled:
                self.wake_event.set()
            self.answer_cb(cb_id, f"Auto Sync {'ON' if self.auto_enabled else 'OFF'}")
            self.send_msg(
                chat_id,
                f"Auto 60s Pre-Expiry Sync is now <b>{'ON' if self.auto_enabled else 'OFF'}</b>.",
                self.main_keyboard(),
            )

    def run_forever(self) -> None:
        threading.Thread(target=self.auto_scheduler_loop, name="tg-auto-sync", daemon=True).start()
        me = self.tg_call("getMe", timeout=15).get("result") or {}
        sync_core.log(f"Telegram Bot connected as @{me.get('username')} -> backend {self.backend_url}")

        offset = 0
        while True:
            try:
                res = self.tg_call("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
                for upd in res.get("result") or []:
                    offset = max(offset, int(upd["update_id"]) + 1)
                    if "callback_query" in upd:
                        self.handle_callback(upd["callback_query"])
                    elif "message" in upd:
                        msg = upd["message"]
                        from_id = (msg.get("from") or {}).get("id")
                        chat_id = (msg.get("chat") or {}).get("id")
                        if not chat_id:
                            continue
                        doc = msg.get("document")
                        if doc:
                            if not self.is_owner(from_id):
                                self.send_msg(chat_id, "Access denied. Owner only bot.")
                                continue
                            fname = (doc.get("file_name") or "").lower()
                            if fname.endswith(".txt"):
                                try:
                                    raw = self.download_tg_file(doc["file_id"])
                                    if "youtube.com" not in raw and "Netscape" not in raw:
                                        self.send_msg(chat_id, "Ye valid YouTube <code>cookies.txt</code> file nahi lag rahi.")
                                    else:
                                        with open(sync_core.COOKIES_PATH, "w", encoding="utf-8") as cf:
                                            cf.write(raw)
                                        cnt = sum(1 for ln in raw.splitlines() if ln.strip() and not ln.startswith("#"))
                                        self.send_msg(
                                            chat_id,
                                            f"<b>Cookies Saved ({cnt} entries)!</b>\nAb <b>Sync Pending Now</b> dabao.",
                                            self.main_keyboard(),
                                        )
                                        self.wake_event.set()
                                except Exception as exc:
                                    self.send_msg(chat_id, f"Cookies save failed: <code>{exc}</code>")
                            continue
                        text = (msg.get("text") or "").strip()
                        if not text:
                            continue
                        if not self.is_owner(from_id):
                            self.send_msg(chat_id, "Access denied. Owner only bot.")
                            continue
                        if text.startswith("/"):
                            self.handle_command(chat_id, text)
            except Exception as exc:
                sync_core.log(f"Telegram polling error: {exc}")
                time.sleep(3.0)




def start_health_server() -> None:
    """Bind a tiny HTTP /health endpoint if PORT is set (keeps HF Spaces / Koyeb / Railway alive)."""
    port_str = os.environ.get("PORT", "").strip()
    if not port_str or not port_str.isdigit():
        return
    port = int(port_str)
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true,"bot":"itachi-streambot"}')

        def log_message(self, format, *args):
            return

    srv = ThreadingHTTPServer(("0.0.0.0", port), _Handler)
    threading.Thread(target=srv.serve_forever, name="health-http", daemon=True).start()
    sync_core.log(f"Health server listening on 0.0.0.0:{port}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Itachi Universe Telegram Stream Sync Bot")
    parser.add_argument("--token", default=os.environ.get("TG_BOT_TOKEN", ""), help="Telegram Bot Token from @BotFather")
    parser.add_argument("--owner", default=os.environ.get("OWNER_ID", ""), help="Comma-separated owner Telegram user IDs")
    parser.add_argument("--secret", default=os.environ.get("SYNC_SECRET") or os.environ.get("ADMIN_PASSWORD", ""), help="Backend ADMIN_PASSWORD")
    parser.add_argument("--url", default=os.environ.get("BACKEND_URL", DEFAULT_BACKEND_URL), help="Render backend URL")
    args = parser.parse_args()

    if not args.token:
        print("Error: pass --token YOUR_TG_BOT_TOKEN or set TG_BOT_TOKEN env var.", file=sys.stderr)
        sys.exit(1)
    if not args.secret:
        print("Error: pass --secret YOUR_ADMIN_PASSWORD or set SYNC_SECRET env var.", file=sys.stderr)
        sys.exit(1)

    owners: set[int] = set()
    for part in str(args.owner).split(","):
        part = part.strip()
        if part.isdigit():
            owners.add(int(part))

    start_health_server()
    bot = TelegramBot(args.token, owners, args.url, args.secret)
    bot.run_forever()


if __name__ == "__main__":
    main()
