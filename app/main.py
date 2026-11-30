import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from . import config, tg_client
from .admin import router as admin_router
from .shop import router as shop_router, set_telegram_webhook
from .db import Batch, Key, Lecture, LectureView, SessionLocal, Setting, Subject, Unit, init_db, utcnow
from .utils import make_token, norm, parse_range, read_token


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.SECRET_KEY:
        raise RuntimeError("Set SECRET_KEY in the environment.")
    init_db()
    set_telegram_webhook()  # best effort, only if the shop bot is configured
    if config.SESSION_STRING:  # Telegram storage is optional now (links need no Telegram)
        await tg_client.start()
    yield
    await tg_client.stop()


app = FastAPI(title="Itachi Universe API", lifespan=lifespan)
app.include_router(admin_router)
app.include_router(shop_router)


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
        token = make_token(config.SECRET_KEY, key.key, device, config.TOKEN_DAYS)
        return {"token": token, "expires_at": key.expires_at.isoformat() + "Z"}


@app.get("/me")
def me(authorization: str | None = Header(None)):
    with SessionLocal() as db:
        key = premium_key(db, authorization)
        if not key:
            raise HTTPException(401, "Not premium.")
        return {"premium": True, "expires_at": key.expires_at.isoformat() + "Z"}


# ---------- Catalog ----------

def _pub_lecture(l) -> dict:
    return {
        "id": l.id,
        "title": l.title,
        "has_video": bool(l.video_url or l.video_msg_id),
        "has_pdf": bool(l.pdf_url or l.pdf_msg_id),
        "free": l.free,
        "duration": l.duration or 0,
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
                    "lectures": [_pub_lecture(l) for l in b.lectures],
                    "subjects": [
                        {
                            "id": s.id,
                            "name": s.name,
                            "lectures": [_pub_lecture(l) for l in s.lectures],
                            "units": [
                                {
                                    "id": u.id,
                                    "name": u.name,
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
