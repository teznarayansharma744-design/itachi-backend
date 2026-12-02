"""A small Telegram bot that sends password-reset codes. Make a NEW bot in @BotFather and set RESET_BOT_TOKEN.
It runs inside this server through a webhook (Telegram calls us), so nothing extra has to be kept running.

Flow: the app asks for a code on Telegram -> the student opens the bot link -> shares their phone number with the
button (Telegram verifies that number) -> if it matches the number saved on the account, the bot sends the code."""
import hashlib
import json
import os
import secrets
import time
import urllib.request

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

from . import config
from .db import Key, SessionLocal

router = APIRouter(prefix="/resetbot")

TOKEN = os.environ.get("RESET_BOT_TOKEN", "")

otps: dict = {}    # key text -> {"hash", "exp", "tries"}   (shared with the email / WhatsApp codes)
_links: dict = {}  # start-link token -> {"key", "exp"}
_waiting: dict = {}  # telegram chat id -> start-link token


def ready() -> bool:
    return bool(TOKEN and config.PUBLIC_URL and config.SECRET_KEY)


def _secret() -> str:
    return hashlib.sha256(("resetbot" + config.SECRET_KEY).encode()).hexdigest()[:32]


def _call(method: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}",
                                 data=json.dumps(payload or {}).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def set_webhook() -> None:
    if not ready():
        return
    try:
        _call("setWebhook", {"url": f"{config.PUBLIC_URL}/resetbot/tg/{_secret()}", "secret_token": _secret(),
                             "allowed_updates": ["message"]})
        print("resetbot: webhook set")
    except Exception as e:
        print("resetbot: could not set webhook:", e)


_username: str | None = None


def _bot_username() -> str:
    global _username
    if not _username:
        _username = _call("getMe")["result"]["username"]
    return _username


def issue_code(key_text: str) -> str:
    """Makes a fresh 6 digit code for a key (valid 10 minutes) and returns it."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    otps[key_text] = {"hash": hashlib.sha256((code + config.SECRET_KEY).encode()).hexdigest(),
                      "exp": time.time() + 600, "tries": 0}
    return code


def start_link(key_text: str) -> str:
    """A t.me link that opens the bot for this key's reset."""
    now = time.time()
    for t in [t for t, v in _links.items() if v["exp"] < now]:
        _links.pop(t, None)
    token = secrets.token_urlsafe(12)
    _links[token] = {"key": key_text, "exp": now + 600}
    return f"https://t.me/{_bot_username()}?start={token}"


def _send(chat: int, text: str, keyboard: dict | None = None) -> None:
    payload = {"chat_id": chat, "text": text}
    if keyboard:
        payload["reply_markup"] = keyboard
    try:
        _call("sendMessage", payload)
    except Exception as e:
        print("resetbot: send failed:", e)


_SHARE = {"keyboard": [[{"text": "Share my phone number", "request_contact": True}]],
          "resize_keyboard": True, "one_time_keyboard": True}
_REMOVE = {"remove_keyboard": True}


@router.post("/tg/{secret}")
async def webhook(secret: str, request: Request):
    if secret != _secret() or request.headers.get("x-telegram-bot-api-secret-token") != _secret():
        raise HTTPException(403)
    update = await request.json()
    msg = update.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    if not chat:
        return {"ok": True}
    text = (msg.get("text") or "").strip()
    contact = msg.get("contact")

    if text.startswith("/start"):
        token = text.partition(" ")[2].strip()
        link = _links.get(token)
        if not link or link["exp"] < time.time():
            _send(chat, "This is the Itachi Universe password helper.\n\nOpen the app, tap Forgot password and choose "
                        "OTP on Telegram to get a fresh link.", _REMOVE)
            return {"ok": True}
        _waiting[chat] = token
        _send(chat, "Tap the button below to share your phone number. It must be the number you saved in the app.", _SHARE)
        return {"ok": True}

    if contact:
        token = _waiting.get(chat)
        link = _links.get(token or "")
        if not link or link["exp"] < time.time():
            _send(chat, "This link has expired. Go back to the app and ask for a new one.", _REMOVE)
            return {"ok": True}
        # only the person's own number counts, never a contact they forwarded
        if contact.get("user_id") != (msg.get("from") or {}).get("id"):
            _send(chat, "Please use the button to share your own number.", _SHARE)
            return {"ok": True}
        shared = "".join(c for c in contact.get("phone_number", "") if c.isdigit())[-10:]
        with SessionLocal() as db:
            key = db.scalars(select(Key).where(Key.key == link["key"])).first()
            saved = "".join(c for c in (key.phone or "") if c.isdigit())[-10:] if key else ""
        if not key or not saved or shared != saved:
            _send(chat, "This number does not match the one saved on the account.", _REMOVE)
            return {"ok": True}
        _waiting.pop(chat, None)
        _links.pop(token, None)
        _send(chat, f"Your password reset code is {issue_code(key.key)}\n\nIt is valid for 10 minutes. "
                    "Enter it in the app.", _REMOVE)
    return {"ok": True}
