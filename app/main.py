import os
os.environ.setdefault('DENO_V8_FLAGS', '--max-old-space-size=96')
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from . import config, console, link_dl, reset_bot, stream_bot, tg_client, yt_streams

console.install_log_handler()
from .admin import router as admin_router
from .shop import router as shop_router, set_telegram_webhook
from .db import Batch, Key, Lecture, LectureView, SessionLocal, Setting, Subject, Unit, init_db, utcnow
from .utils import make_token, norm, parse_range, read_token


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.SECRET_KEY:
        raise RuntimeError("Set SECRET_KEY in the environment.")
    init_db()
    yt_streams.start_background_worker()
    link_dl.start_cleanup_worker()
    set_telegram_webhook()  # best effort, only if the shop bot is configured
    reset_bot.set_webhook()  # same for the password-reset bot
    stream_bot.set_webhook()  # Render-hosted 24/7 Telegram stream sync bot
    if config.SESSION_STRING:  # Telegram storage is optional now (links need no Telegram)
        await tg_client.start()
    yield
    yt_streams.stop_background_worker()
    await tg_client.stop()


app = FastAPI(title="Itachi Universe API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS or ["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(admin_router)
app.include_router(shop_router)
app.include_router(reset_bot.router)
app.include_router(stream_bot.router)
app.include_router(link_dl.router)


@app.get("/health")
def health():
    return {"ok": True}


# ---------- About developer (public, edited from the admin panel) ----------

DEFAULT_ABOUT = {"name": "Itachi Universe", "tagline": "", "photo": "", "sections": []}


@app.get("/about")
def about():
    import json

    with SessionLocal() as db:
        row = db.get(Setting, "about")
        try:
            return json.loads(row.value) if row and row.value else DEFAULT_ABOUT
        except ValueError:
            return DEFAULT_ABOUT


@app.get("/announce")
def announce():
    """The banner shown on the app's Home screen. Empty text means no banner."""
    import json

    with SessionLocal() as db:
        row = db.get(Setting, "announce")
        try:
            return json.loads(row.value) if row and row.value else {"text": "", "link": ""}
        except ValueError:
            return {"text": "", "link": ""}


# ---------- Access ----------

def premium_key(db, authorization: str | None):
    """Returns the Key row if the Bearer token is valid for premium, else None."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    data = read_token(config.SECRET_KEY, authorization[7:].strip())
    if not data or "k" not in data:
        return None  # bad token, or an admin token (those are not premium tokens)
    key = db.get(Key, data["k"])
    if not key or key.revoked or key.expires_at <= utcnow() or key.device_id != data["d"]:
        return None  # revoked, expired, or token from another device
    if key.active_session_id and data.get("s") and data["s"] != key.active_session_id:
        return None  # replaced by a newer login session
    return key


_attempts: dict[str, list[float]] = defaultdict(list)


def _too_many_attempts(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _attempts[ip] if now - t < 60]
    recent.append(now)
    _attempts[ip] = recent
    return len(recent) > 10


class ActivateBody(BaseModel):
    key: str
    device_id: str


def _hash_password(password: str) -> str:
    import base64
    import hashlib
    import os
    salt = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return "pbkdf2$200000$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def _check_password(password: str, stored: str | None) -> bool:
    import base64
    import hashlib
    import hmac
    try:
        _, iters, salt, h = (stored or "").split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(iters))
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:
        return False


_login_fails: dict = defaultdict(list)


def _client_ip(request: Request) -> str:
    return (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()


class LoginBody(BaseModel):
    device_id: str
    password: str


@app.post("/login")
def password_login(body: LoginBody, request: Request):
    """Log in with the password the student set when activating. Works only on the device the key is bound to."""
    ip, device = _client_ip(request), norm(body.device_id)
    if _too_many_attempts(ip):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    now = time.time()
    _login_fails[device] = [t for t in _login_fails[device] if now - t < 900]
    if len(_login_fails[device]) >= 6:
        raise HTTPException(429, "Too many wrong passwords. Try again in 15 minutes.")
    with SessionLocal() as db:
        keys = db.scalars(select(Key).where(Key.device_id == device, Key.password_hash.is_not(None))).all()
        if not keys:
            raise HTTPException(404, "No password is set for this device. Use your premium key once and create a password.")
        match = next((k for k in keys if _check_password(body.password, k.password_hash)), None)
        if not match:
            _login_fails[device].append(now)
            raise HTTPException(403, "Wrong password.")
        if match.revoked:
            raise HTTPException(403, "This key has been revoked.")
        if match.expires_at <= utcnow():
            raise HTTPException(403, "This key has expired.")
        import secrets as _sec
        sid = _sec.token_hex(8)
        match.active_session_id = sid
        db.commit()
        token = make_token(config.SECRET_KEY, match.key, device, config.TOKEN_DAYS, sid=sid)
        return {"token": token, "expires_at": match.expires_at.isoformat() + "Z", "key": match.key}


@app.post("/activate")
def activate(body: ActivateBody, request: Request):
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if _too_many_attempts(ip):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    key_text, device = norm(body.key), norm(body.device_id)
    with SessionLocal() as db:
        key = db.get(Key, key_text)
        if not key:
            raise HTTPException(404, "Invalid key.")
        if not key.device_id:  # sold through the shop bot: first phone to use it owns it
            if key.revoked or key.expires_at <= utcnow():
                raise HTTPException(403, "This key is not valid any more.")
            key.device_id = device
            db.commit()
        if key.device_id != device:
            raise HTTPException(403, "This key belongs to a different device.")
        if key.revoked:
            raise HTTPException(403, "This key has been revoked.")
        if key.expires_at <= utcnow():
            raise HTTPException(403, "This key has expired.")
        import secrets as _sec
        sid = _sec.token_hex(8)
        key.active_session_id = sid
        db.commit()
        token = make_token(config.SECRET_KEY, key.key, device, config.TOKEN_DAYS, sid=sid)
        return {"token": token, "expires_at": key.expires_at.isoformat() + "Z", "has_password": bool(key.password_hash)}


class PasswordBody(BaseModel):
    current: str | None = None   # needed only when a password already exists
    new: str
    phone: str | None = None
    email: str | None = None


def _clean_phone(v: str | None) -> str | None:
    import re
    d = re.sub(r"\D", "", v or "")
    if not d:
        return None
    if not 10 <= len(d) <= 15:
        raise HTTPException(400, "Enter a valid phone number.")
    return d


def _clean_email(v: str | None) -> str | None:
    import re
    e = (v or "").strip().lower()
    if not e:
        return None
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e) or len(e) > 200:
        raise HTTPException(400, "Enter a valid email address.")
    return e


class ContactUpdateBody(BaseModel):
    current: str = ""
    phone: str = ""
    email: str = ""


@app.post("/account/contact")
def update_contact(body: ContactUpdateBody, authorization: str | None = Header(None)):
    """Change phone number and/or email separately (requires current password if set)."""
    phone = _clean_phone(body.phone) if body.phone.strip() else ""
    email = _clean_email(body.email) if body.email.strip() else ""
    if not phone and not email:
        raise HTTPException(400, "Enter a valid phone number or email.")
    with SessionLocal() as db:
        key = premium_key(db, authorization)
        if not key:
            raise HTTPException(401, "Not premium.")
        if key.password_hash and not _check_password(body.current or "", key.password_hash):
            raise HTTPException(403, "Your current password is wrong.")
        if phone:
            key.phone = phone
        if email:
            key.email = email
        db.commit()
    return {"ok": True, "phone": key.phone or "", "email": key.email or ""}


@app.post("/password")
def set_password(body: PasswordBody, authorization: str | None = Header(None)):
    """Create the account (phone, email, password) or change it. Changing needs the current password."""
    if len(body.new) < 6 or len(body.new) > 64:
        raise HTTPException(400, "Password must be 6 to 64 characters.")
    phone, email = _clean_phone(body.phone), _clean_email(body.email)
    with SessionLocal() as db:
        key = premium_key(db, authorization)
        if not key:
            raise HTTPException(401, "Not premium.")
        if key.password_hash:
            now = time.time()
            fails = [t for t in _login_fails["pw:" + key.key] if now - t < 900]
            _login_fails["pw:" + key.key] = fails
            if len(fails) >= 6:
                raise HTTPException(429, "Too many wrong passwords. Try again in 15 minutes.")
            if not _check_password(body.current or "", key.password_hash):
                fails.append(now)
                raise HTTPException(403, "Your current password is wrong.")
        key.password_hash = _hash_password(body.new)
        if phone:
            key.phone = phone
        if email:
            key.email = email
        db.commit()
    return {"ok": True}


# ---------- Forgot password: a code by email or WhatsApp ----------

_otps = reset_bot.otps                 # key text -> {"hash", "exp", "tries"}
_otp_sends: dict = defaultdict(list)   # device -> send times


def _mask(channel: str, value: str) -> str:
    if channel == "email":
        name, _, host = value.partition("@")
        return name[:2] + "***@" + host
    return "******" + value[-3:]


class ForgotSend(BaseModel):
    device_id: str
    channel: str   # "email" or "whatsapp"


@app.post("/forgot/send")
def forgot_send(body: ForgotSend, request: Request):
    import hashlib
    import secrets
    from . import notify
    ip, device = _client_ip(request), norm(body.device_id)
    if _too_many_attempts(ip):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    if body.channel not in ("email", "whatsapp", "telegram"):
        raise HTTPException(400, "Choose email, WhatsApp or Telegram.")
    if body.channel == "telegram" and not reset_bot.ready():
        raise HTTPException(503, "Telegram codes are not available right now.")
    if body.channel == "email" and not notify.email_ready():
        raise HTTPException(503, "Email codes are not available right now.")
    if body.channel == "whatsapp" and not notify.whatsapp_ready():
        raise HTTPException(503, "WhatsApp codes are not available right now.")
    now = time.time()
    _otp_sends[device] = [t for t in _otp_sends[device] if now - t < 3600]
    if len(_otp_sends[device]) >= 4:
        raise HTTPException(429, "Too many codes requested. Try again in an hour.")
    with SessionLocal() as db:
        key = db.scalars(select(Key).where(Key.device_id == device, Key.password_hash.is_not(None))).first()
        if not key:
            raise HTTPException(404, "No password account found on this device.")
        if body.channel == "telegram":
            if not key.phone:
                raise HTTPException(404, "No phone number is saved for this account.")
            try:
                link = reset_bot.start_link(key.key)
            except Exception:
                raise HTTPException(502, "Could not reach Telegram. Try again in a moment.")
            _otp_sends[device].append(now)
            return {"sent_to": "Telegram", "link": link}
        target = key.email if body.channel == "email" else key.phone
        if not target:
            raise HTTPException(404, "No " + ("email" if body.channel == "email" else "phone number") + " is saved for this account.")
        code = f"{secrets.randbelow(1_000_000):06d}"
        try:
            (notify.send_email if body.channel == "email" else notify.send_whatsapp)(target, code)
        except Exception:
            raise HTTPException(502, "Could not send the code. Try again in a moment.")
        _otps[key.key] = {"hash": hashlib.sha256((code + config.SECRET_KEY).encode()).hexdigest(), "exp": now + 600, "tries": 0}
        _otp_sends[device].append(now)
        return {"sent_to": _mask(body.channel, target)}


# ---------- Log in with a code: email or phone, then OTP on Telegram / email ----------

def _find_account(db, identifier: str, device: str):
    """The key whose saved email or phone matches [identifier]. It must belong to this device."""
    import re
    ident = (identifier or "").strip().lower()
    if "@" in ident:
        keys = db.scalars(select(Key).where(Key.email == ident)).all()
    else:
        d = re.sub(r"\D", "", ident)[-10:]
        if len(d) < 10:
            raise HTTPException(400, "Enter a valid email or 10 digit phone number.")
        keys = [k for k in db.scalars(select(Key).where(Key.phone.is_not(None))).all() if (k.phone or "")[-10:] == d]
    if not keys:
        raise HTTPException(404, "No account found with this email or phone number.")
    for k in keys:
        if k.device_id == device and not k.revoked and k.expires_at > utcnow():
            return k
    raise HTTPException(403, "This account is linked to another device. Ask the admin to move it to this phone.")


class OtpSend(BaseModel):
    device_id: str
    identifier: str
    channel: str   # "email" or "telegram"


@app.post("/otp/send")
def otp_send(body: OtpSend, request: Request):
    from . import notify
    ip, device = _client_ip(request), norm(body.device_id)
    if _too_many_attempts(ip):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    if body.channel not in ("email", "telegram"):
        raise HTTPException(400, "Choose email or Telegram.")
    if body.channel == "email" and not notify.email_ready():
        raise HTTPException(503, "Email codes are not available right now.")
    if body.channel == "telegram" and not reset_bot.ready():
        raise HTTPException(503, "Telegram codes are not available right now.")
    now = time.time()
    _otp_sends[device] = [t for t in _otp_sends[device] if now - t < 3600]
    if len(_otp_sends[device]) >= 6:
        raise HTTPException(429, "Too many codes requested. Try again in an hour.")
    with SessionLocal() as db:
        key = _find_account(db, body.identifier, device)
        if body.channel == "telegram":
            if not key.phone:
                raise HTTPException(404, "No phone number is saved for this account.")
            try:
                link = reset_bot.start_link(key.key)
            except Exception:
                raise HTTPException(502, "Could not reach Telegram. Try again in a moment.")
            _otp_sends[device].append(now)
            return {"sent_to": "Telegram", "link": link}
        if not key.email:
            raise HTTPException(404, "No email is saved for this account.")
        code = reset_bot.issue_code(key.key)
        try:
            notify.send_email(key.email, code)
        except Exception:
            raise HTTPException(502, "Could not send the code. Try again in a moment.")
        _otp_sends[device].append(now)
        return {"sent_to": _mask("email", key.email)}


class OtpVerify(BaseModel):
    device_id: str
    identifier: str
    code: str


@app.post("/otp/verify")
def otp_verify(body: OtpVerify, request: Request):
    import hashlib
    import hmac
    ip, device = _client_ip(request), norm(body.device_id)
    if _too_many_attempts(ip):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    with SessionLocal() as db:
        key = _find_account(db, body.identifier, device)
        o = _otps.get(key.key)
        if not o or o["exp"] < time.time():
            raise HTTPException(403, "The code has expired. Ask for a new one.")
        o["tries"] += 1
        if o["tries"] > 5:
            _otps.pop(key.key, None)
            raise HTTPException(403, "Too many wrong codes. Ask for a new one.")
        calc = hashlib.sha256((body.code.strip() + config.SECRET_KEY).encode()).hexdigest()
        if not hmac.compare_digest(calc, o["hash"]):
            raise HTTPException(403, "Wrong code.")
        _otps.pop(key.key, None)
        token = make_token(config.SECRET_KEY, key.key, device, config.TOKEN_DAYS)
        return {"token": token, "expires_at": key.expires_at.isoformat() + "Z", "key": key.key}


class ForgotReset(BaseModel):
    device_id: str
    code: str
    new: str


@app.post("/forgot/reset")
def forgot_reset(body: ForgotReset, request: Request):
    import hashlib
    import hmac
    ip, device = _client_ip(request), norm(body.device_id)
    if _too_many_attempts(ip):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    if len(body.new) < 6 or len(body.new) > 64:
        raise HTTPException(400, "Password must be 6 to 64 characters.")
    with SessionLocal() as db:
        key = db.scalars(select(Key).where(Key.device_id == device, Key.password_hash.is_not(None))).first()
        o = _otps.get(key.key) if key else None
        if not key or not o or o["exp"] < time.time():
            raise HTTPException(403, "The code has expired. Ask for a new one.")
        o["tries"] += 1
        if o["tries"] > 5:
            _otps.pop(key.key, None)
            raise HTTPException(403, "Too many wrong codes. Ask for a new one.")
        calc = hashlib.sha256((body.code.strip() + config.SECRET_KEY).encode()).hexdigest()
        if not hmac.compare_digest(calc, o["hash"]):
            raise HTTPException(403, "Wrong code.")
        _otps.pop(key.key, None)
        if key.revoked or key.expires_at <= utcnow():
            raise HTTPException(403, "This key is not valid any more.")
        key.password_hash = _hash_password(body.new)
        db.commit()
        token = make_token(config.SECRET_KEY, key.key, device, config.TOKEN_DAYS)
        return {"token": token, "expires_at": key.expires_at.isoformat() + "Z", "key": key.key}


@app.get("/me")
def me(authorization: str | None = Header(None)):
    with SessionLocal() as db:
        key = premium_key(db, authorization)
        if not key:
            raise HTTPException(401, "Not premium.")
        return {"premium": True, "expires_at": key.expires_at.isoformat() + "Z"}


# ---------- Catalog ----------

def _thumb_v(row) -> str:
    """Changes whenever the custom thumbnail link changes, so phones refresh their saved copy. Empty = no custom thumbnail."""
    import hashlib
    u = getattr(row, "thumb_url", None)
    return hashlib.md5(u.encode()).hexdigest()[:8] if u else ""


def _pub_lecture(l) -> dict:
    return {
        "id": l.id,
        "title": l.title,
        "has_video": bool(l.video_url or l.video_msg_id),
        "has_pdf": bool(l.pdf_url or l.pdf_msg_id),
        "free": l.free,
        "duration": l.duration or 0,
        "thumb_v": _thumb_v(l),
    }


@app.get("/catalog")
def catalog(authorization: str | None = Header(None)):
    """Everything is listed for everyone. Locked items are blocked at /media."""
    with SessionLocal() as db:
        premium = premium_key(db, authorization) is not None
        batches = db.scalars(
            select(Batch)
            .options(
                selectinload(Batch.lectures),
                selectinload(Batch.subjects).selectinload(Subject.lectures),
                selectinload(Batch.subjects)
                .selectinload(Subject.units)
                .selectinload(Unit.lectures),
            )
            .order_by(Batch.id)
        ).all()
        _all = []
        for b in batches:
            _all += list(b.lectures)
            for s_ in b.subjects:
                _all += list(s_.lectures)
                for u_ in s_.units:
                    _all += list(u_.lectures)
        _queue_durations(_all)   # fills missing YouTube lengths in the background
        return {
            "premium": premium,
            "batches": [
                {
                    "id": b.id,
                    "name": b.name,
                    "thumb_v": _thumb_v(b),
                    "lectures": [_pub_lecture(l) for l in b.lectures],
                    "subjects": [
                        {
                            "id": s.id,
                            "name": s.name,
                            "thumb_v": _thumb_v(s),
                            "lectures": [_pub_lecture(l) for l in s.lectures],
                            "units": [
                                {
                                    "id": u.id,
                                    "name": u.name,
                                    "thumb_v": _thumb_v(u),
                                    "lectures": [_pub_lecture(l) for l in u.lectures],
                                }
                                for u in s.units
                            ],
                        }
                        for s in b.subjects
                    ],
                }
                for b in batches
            ],
        }


# ---------- Play info ----------

@app.get("/web/play/{lecture_id}")
def web_play(lecture_id: int, refresh: bool = False, authorization: str | None = Header(None)):
    """Returns AES-256-GCM encrypted Cloudflare Worker URLs for Website lecture playback.
    Never exposes raw YouTube or CDN URLs to the browser."""
    from . import stream_crypto

    with SessionLocal() as db:
        lec = db.get(Lecture, lecture_id)
        if not lec:
            raise HTTPException(404, "Lecture not found.")
        url = lec.video_url
        msg_id = lec.video_msg_id
        if not url and not msg_id:
            raise HTTPException(404, "Video not available.")
        k = None
        if not lec.free:
            k = premium_key(db, authorization)
            if k is None:
                raise HTTPException(403, "Premium required.")
        if not refresh:
            row = db.get(LectureView, lecture_id)
            if row:
                row.count += 1
            else:
                db.add(LectureView(lecture_id=lecture_id, count=1))
            db.commit()
        sid = k.active_session_id if k and k.active_session_id else ""

    if not url:
        return {
            "kind": "telegram",
            "url": f"/media/{lecture_id}/video",
            "audio_url": "",
            "streams": [],
            "encrypted": False,
        }

    worker_base = config.CF_STREAM_WORKER_URL
    secret = config.STREAM_SECRET
    use_cf = bool(worker_base and secret)

    def _enc(u: str, kind: str = "video") -> str:
        if not u or not use_cf:
            return u
        return stream_crypto.wrap_worker_url(
            u,
            worker_base=worker_base,
            secret=secret,
            ttl_sec=1800,
            sid=sid,
            kind=kind,
        )

    vid = _youtube_id(url)
    if not vid:
        return {
            "kind": "hls" if ".m3u8" in url.lower() else "mp4",
            "url": _enc(url, "hls" if ".m3u8" in url.lower() else "video"),
            "audio_url": "",
            "streams": [{"label": "Auto", "height": 0, "kind": "hls" if ".m3u8" in url.lower() else "mp4", "url": _enc(url)}],
            "encrypted": use_cf,
        }

    from .yt_streams import get_youtube_streams

    try:
        bundle = get_youtube_streams(url, vid, force_refresh=refresh)
    except Exception as exc:
        raise HTTPException(502, f"Stream extraction failed: {exc}")

    # Prefer muxed / hls streams for browser playback so audio+video play cleanly in one <video> element
    raw_streams = bundle.get("streams") or []
    enc_streams = []
    for st in raw_streams:
        su = st.get("url") or ""
        sk = st.get("kind") or "mp4"
        if not su:
            continue
        enc_streams.append({
            "label": st.get("label") or (f"{st.get('height')}p" if st.get("height") else "Auto"),
            "height": st.get("height") or 0,
            "kind": sk,
            "url": _enc(su, sk),
        })

    best_url = ""
    for st in enc_streams:
        if st["kind"] in ("muxed", "hls", "mp4") and (st["height"] == 720 or st["height"] == 0):
            best_url = st["url"]
            break
    if not best_url and enc_streams:
        best_url = enc_streams[0]["url"]
    if not best_url and bundle.get("url"):
        best_url = _enc(bundle["url"], "video")

    return {
        "kind": "hls" if any(s["kind"] == "hls" for s in enc_streams) else "mp4",
        "url": best_url,
        "audio_url": _enc(bundle.get("audio_url") or "", "audio"),
        "expires_at_ms": bundle.get("expires_at_ms") or 0,
        "streams": enc_streams,
        "encrypted": use_cf,
    }


@app.get("/play/{lecture_id}/streams")
def play_streams(lecture_id: int, refresh: bool = False, authorization: str | None = Header(None)):
    """Extracts direct multi-quality stream URLs for a lecture (for Player 2 & reliable downloads).
    Supports ?refresh=1 to bypass cache and mint fresh URLs right before expiry."""
    with SessionLocal() as db:
        lec = db.get(Lecture, lecture_id)
        if not lec:
            raise HTTPException(404, "Lecture not found.")
        url = lec.video_url
        msg_id = lec.video_msg_id
        if not url and not msg_id:
            raise HTTPException(404, "Nothing here.")
        if not lec.free and premium_key(db, authorization) is None:
            raise HTTPException(403, "Premium required.")
        if not refresh:
            row = db.get(LectureView, lecture_id)
            if row:
                row.count += 1
            else:
                db.add(LectureView(lecture_id=lecture_id, count=1))
            db.commit()

    if not url:
        return {
            "kind": "stream",
            "url": "",
            "expires_at": 0,
            "expires_at_ms": 0,
            "audio_url": "",
            "download_url": "",
            "streams": [],
        }

    vid = _youtube_id(url)
    if not vid:
        return {
            "kind": "direct",
            "url": url,
            "expires_at": 0,
            "expires_at_ms": 0,
            "audio_url": "",
            "download_url": url,
            "streams": [],
        }

    from .yt_streams import get_youtube_streams

    try:
        return get_youtube_streams(url, vid, force_refresh=refresh)
    except Exception as exc:
        raise HTTPException(502, f"Stream extraction failed: {exc}")


@app.get("/play/{lecture_id}/{kind}")
def play(lecture_id: int, kind: str, authorization: str | None = Header(None)):
    """Tells the app where to get a video/PDF, after checking access.
    {"kind": "link", "url": ...}  -> the app opens the link directly (no load on this server)
    {"kind": "stream"}            -> the app streams it through /media (Telegram storage)"""
    if kind not in ("video", "pdf"):
        raise HTTPException(404)
    with SessionLocal() as db:
        lec = db.get(Lecture, lecture_id)
        if not lec:
            raise HTTPException(404, "Lecture not found.")
        url = lec.video_url if kind == "video" else lec.pdf_url
        msg_id = lec.video_msg_id if kind == "video" else lec.pdf_msg_id
        if not url and not msg_id:
            raise HTTPException(404, "Nothing here.")
        if not lec.free and premium_key(db, authorization) is None:
            raise HTTPException(403, "Premium required.")
        if kind == "video":  # counted for the admin dashboard
            row = db.get(LectureView, lecture_id)
            if row:
                row.count += 1
            else:
                db.add(LectureView(lecture_id=lecture_id, count=1))
            db.commit()
        return {"kind": "link", "url": url} if url else {"kind": "stream"}


class DurationBody(BaseModel):
    seconds: int


@app.post("/lectures/{lecture_id}/duration")
def set_duration(lecture_id: int, body: DurationBody, authorization: str | None = Header(None)):
    """A premium student's app reports the video length once; it is only stored if still unknown."""
    if not 1 <= body.seconds <= 24 * 3600:
        raise HTTPException(400, "Bad length.")
    with SessionLocal() as db:
        if premium_key(db, authorization) is None:
            raise HTTPException(403, "Premium required.")
        lec = db.get(Lecture, lecture_id)
        if lec and not lec.duration:
            lec.duration = body.seconds
            db.commit()
    return {"ok": True}


_filling: set = set()


def _youtube_id(url: str) -> str | None:
    import re
    m = re.search(r"(?:youtu\.be/|[?&]v=|/embed/|/shorts/|/live/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def _fill_durations(todo: list[tuple[int, str]]) -> None:
    """Background: reads each YouTube page once for its length and stores it, so cards can show the duration."""
    import re
    import urllib.request
    for lec_id, vid in todo:
        secs = 0
        try:   # 1) the app-style player API: small answer, works from servers most of the time
            import json
            body = json.dumps({"videoId": vid, "contentCheckOk": True, "racyCheckOk": True,
                               "context": {"client": {"clientName": "ANDROID", "clientVersion": "19.09.37",
                                                      "androidSdkVersion": 30, "hl": "en", "gl": "IN"}}}).encode()
            req = urllib.request.Request("https://www.youtube.com/youtubei/v1/player?prettyPrint=false", data=body,
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": "com.google.android.youtube/19.09.37 (Linux; U; Android 11) gzip"})
            with urllib.request.urlopen(req, timeout=10) as r:
                secs = int(json.loads(r.read().decode("utf-8", "ignore")).get("videoDetails", {}).get("lengthSeconds") or 0)
        except Exception:
            secs = 0
        if not secs:
            try:   # 2) read it off the watch page
                req = urllib.request.Request(f"https://www.youtube.com/watch?v={vid}",
                                             headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en",
                                                      "Cookie": "CONSENT=YES+1"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    page = r.read(900_000).decode("utf-8", "ignore")
                m = re.search(r'"lengthSeconds":"(\d+)"', page)
                secs = int(m.group(1)) if m else 0
            except Exception:
                secs = 0
        try:
            if secs > 0:
                with SessionLocal() as db:
                    lec = db.get(Lecture, lec_id)
                    if lec and not lec.duration:
                        lec.duration = secs
                        db.commit()
        except Exception:
            pass
        finally:
            _filling.discard(lec_id)


def _queue_durations(lectures) -> None:
    import threading
    todo = []
    for l in lectures:
        if l.duration or not l.video_url or l.id in _filling:
            continue
        vid = _youtube_id(l.video_url)
        if vid and len(todo) < 40:
            _filling.add(l.id)
            todo.append((l.id, vid))
    if todo:
        threading.Thread(target=_fill_durations, args=(todo,), daemon=True).start()


def _youtube_thumb(url: str) -> bytes | None:
    """Fetches the public YouTube thumbnail on the server, so the app never sees the video link."""
    import re
    import urllib.request
    m = re.search(r"(?:youtu\.be/|[?&]v=|/embed/|/shorts/|/live/)([A-Za-z0-9_-]{11})", url or "")
    if not m:
        return None
    for name in ("mqdefault",):   # 16:9 without the black bars that hqdefault has
        try:
            req = urllib.request.Request(f"https://i.ytimg.com/vi/{m.group(1)}/{name}.jpg",
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.read()
        except Exception:
            continue
    return None


# ---------- Custom thumbnails (admin pastes a link) ----------

_thumb_cache: dict = {}
_MAGIC = (b"\xff\xd8", b"\x89PNG", b"GIF8", b"RIFF")


def _drive_id(url: str) -> str | None:
    import re
    if "drive.google.com" not in url and "docs.google.com" not in url:
        return None
    m = re.search(r"/d/([A-Za-z0-9_-]{10,})", url) or re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", url)
    return m.group(1) if m else None


def _grab(url: str) -> tuple[bytes, str]:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read(6_000_000), r.headers.get("Content-Type", "")


def _is_image(data: bytes) -> bool:
    return data[:4].startswith(_MAGIC) or data[:2] == b"\xff\xd8"


def _custom_thumb(url: str) -> bytes | None:
    """Direct image links, Google Drive share links (file must be 'anyone with the link'),
    and public Telegram post links (t.me/channel/123) all work."""
    import html
    import re
    if url in _thumb_cache:
        return _thumb_cache[url]
    tries = []
    did = _drive_id(url)
    if did:
        tries += [f"https://drive.google.com/thumbnail?id={did}&sz=w800", f"https://drive.google.com/uc?export=view&id={did}"]
    else:
        tries.append(url)
    data = None
    for u in tries:
        try:
            body, ctype = _grab(u)
        except Exception:
            continue
        if _is_image(body):
            data = body
            break
        if "html" in ctype.lower() or body[:1] == b"<":   # a web page (e.g. a Telegram post): use its preview image
            text = body.decode("utf-8", "ignore")
            m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', text)
                 or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image', text))
            if m and m.group(1).startswith("https://"):
                try:
                    body2, _ = _grab(html.unescape(m.group(1)))
                    if _is_image(body2):
                        data = body2
                        break
                except Exception:
                    pass
    if data and len(data) <= 262144:
        if len(_thumb_cache) > 40:
            _thumb_cache.pop(next(iter(_thumb_cache)))
        _thumb_cache[url] = data
    return data


@app.get("/thumb/{kind}/{item_id}")
async def custom_thumb(kind: str, item_id: int):
    """The custom thumbnail of a batch / subject / unit / lecture, fetched here so the app never sees the link."""
    from starlette.concurrency import run_in_threadpool
    model = {"batch": Batch, "subject": Subject, "unit": Unit, "lecture": Lecture}.get(kind)
    if not model:
        raise HTTPException(404)
    with SessionLocal() as db:
        row = db.get(model, item_id)
        url = row.thumb_url if row else None
    if not url:
        raise HTTPException(404, "No thumbnail.")
    data = await run_in_threadpool(_custom_thumb, url)
    if not data:
        raise HTTPException(404, "Could not read the thumbnail link.")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


# ---------- Media streaming (files stored in the Telegram channel) ----------

@app.get("/media/{lecture_id}/{kind}")
async def media(
    lecture_id: int,
    kind: str,
    request: Request,
    authorization: str | None = Header(None),
):
    if kind not in ("video", "pdf", "thumb"):
        raise HTTPException(404)

    with SessionLocal() as db:
        lec = db.get(Lecture, lecture_id)
        if not lec:
            raise HTTPException(404, "Lecture not found.")
        msg_id = {"video": lec.video_msg_id, "pdf": lec.pdf_msg_id}.get(kind)
        if kind == "thumb" and lec.thumb_url:
            from starlette.concurrency import run_in_threadpool
            custom = await run_in_threadpool(_custom_thumb, lec.thumb_url)
            if custom:
                return Response(custom, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
        if kind == "thumb" and lec.video_url and not lec.thumb_msg_id:
            from starlette.concurrency import run_in_threadpool
            yt = await run_in_threadpool(_youtube_thumb, lec.video_url)
            if not yt:
                raise HTTPException(404, "No thumbnail.")
            return Response(yt, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=604800"})
        if kind == "thumb":
            msg_id = lec.thumb_msg_id or lec.video_msg_id
        if not msg_id:
            raise HTTPException(404, "Nothing here.")
        if kind != "thumb" and not lec.free and premium_key(db, authorization) is None:
            raise HTTPException(403, "Premium required.")

    if tg_client.client is None:
        raise HTTPException(503, "Telegram storage is not set up on this server.")
    msg = await tg_client.get_media_message(msg_id)
    if msg is None:
        raise HTTPException(404, "File missing in the channel.")

    if kind == "thumb":
        data = await tg_client.thumbnail_bytes(msg)
        if not data:
            raise HTTPException(404, "No thumbnail.")
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})

    size = msg.file.size
    try:
        start, end, partial = parse_range(request.headers.get("range"), size)
    except ValueError:
        raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})

    default_type = "video/mp4" if kind == "video" else "application/pdf"
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Cache-Control": "private, no-store",
    }
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        tg_client.iter_range(msg, start, end),
        status_code=206 if partial else 200,
        media_type=msg.file.mime_type or default_type,
        headers=headers,
    )


@app.get("/app-config")
def public_app_config():
    """Live server-driven app configuration (feature flags, screenshot control, UI texts)."""
    from fastapi.responses import JSONResponse
    from . import app_config
    return JSONResponse(
        app_config.get_app_config(),
        headers={"Cache-Control": "no-store"},
    )
