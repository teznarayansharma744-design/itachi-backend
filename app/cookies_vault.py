"""
Encrypted Per-Site Cookies Vault (ITACHI_CK1 format).
=====================================================
- Strictly rejects raw/unencrypted cookies.txt uploads.
- Uses pure Python stdlib authenticated encryption (PBKDF2-HMAC-SHA256 + SHA256-CTR + HMAC-SHA256 + zlib),
  so Termux and Render need ZERO extra cryptography libraries.
- Stores encrypted blobs persistently in the existing `settings` DB table (`key = "ck:<site>"`),
  re-encrypted under server SECRET_KEY so cookies survive Render restarts automatically.
- Materializes tiny runtime Netscape cookie files in `/tmp/itachi_ck/<site>.txt` (0600) on demand
  for yt-dlp and custom extractors (YouTube, TikTok, Instagram, Facebook, X, TeraBox, xHamster, etc.).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import threading
import time
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import config, db

PREFIX = "ITACHI_CK1:"
_CK_DIR = Path(os.environ.get("DL_CK_DIR", "/tmp/itachi_ck"))
_LOCK = threading.Lock()
_SITE_RE = re.compile(r"^[a-z0-9._-]{2,36}$")

# Map URL hostnames to canonical site keys
_HOST_MAP: dict[str, str] = {
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "music.youtube.com": "youtube",
    "instagram.com": "instagram",
    "tiktok.com": "tiktok",
    "vm.tiktok.com": "tiktok",
    "vt.tiktok.com": "tiktok",
    "facebook.com": "facebook",
    "fb.watch": "facebook",
    "m.facebook.com": "facebook",
    "twitter.com": "twitter",
    "x.com": "twitter",
    "reddit.com": "reddit",
    "v.redd.it": "reddit",
    "pinterest.com": "pinterest",
    "pin.it": "pinterest",
    "terabox.com": "terabox",
    "1024terabox.com": "terabox",
    "1024tera.com": "terabox",
    "teraboxapp.com": "terabox",
    "teraboxlink.com": "terabox",
    "terasharelink.com": "terabox",
    "douyin.com": "douyin",
    "iesdouyin.com": "douyin",
    "v.douyin.com": "douyin",
    "xiaohongshu.com": "rednote",
    "rednote.com": "rednote",
    "xhslink.com": "rednote",
    "xhslink.cn": "rednote",
    "kuaishou.com": "kuaishou",
    "v.kuaishou.com": "kuaishou",
    "gifshow.com": "kuaishou",
    "chenzhongtech.com": "kuaishou",
    "4funbox.com": "terabox",
    "xhamster.com": "xhamster",
    "xhamster.desi": "xhamster",
    "vimeo.com": "vimeo",
    "twitch.tv": "twitch",
    "dailymotion.com": "dailymotion",
    "bilibili.com": "bilibili",
    "soundcloud.com": "soundcloud",
    "t.me": "telegram",
    "telegram.me": "telegram",
}


def _derive_keys(passphrase: str, salt: bytes) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 100_000, dklen=64)
    return dk[:32], dk[32:]


def _xor_ctr(data: bytes, enc_key: bytes) -> bytes:
    out = bytearray(len(data))
    pos = 0
    counter = 0
    n = len(data)
    while pos < n:
        block = hashlib.sha256(enc_key + struct.pack(">I", counter)).digest()
        chunk_len = min(32, n - pos)
        for i in range(chunk_len):
            out[pos + i] = data[pos + i] ^ block[i]
        pos += chunk_len
        counter += 1
    return bytes(out)


def encrypt_blob(plaintext: str, passphrase: str) -> str:
    if not passphrase:
        raise ValueError("Passphrase is required.")
    salt = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(passphrase, salt)
    comp = zlib.compress(plaintext.encode("utf-8"), level=9)
    ct = _xor_ctr(comp, enc_key)
    mac = hmac.new(mac_key, b"ITACHI_CK1" + salt + ct, hashlib.sha256).digest()
    return PREFIX + base64.b64encode(salt + mac + ct).decode("ascii")


def decrypt_blob(blob: str, passphrase: str) -> str:
    s = (blob or "").strip()
    if not s.startswith(PREFIX):
        raise ValueError("Direct cookies.txt upload is blocked. Encrypt it in Termux first (ITACHI_CK1:... format).")
    if not passphrase:
        raise ValueError("Passphrase is required to decrypt cookies.")
    try:
        raw = base64.b64decode(s[len(PREFIX):].strip())
    except Exception:
        raise ValueError("Invalid encrypted cookies format (corrupt base64).")
    if len(raw) < 49:
        raise ValueError("Encrypted cookies payload is too short.")
    salt, mac, ct = raw[:16], raw[16:48], raw[48:]
    enc_key, mac_key = _derive_keys(passphrase, salt)
    expected = hmac.new(mac_key, b"ITACHI_CK1" + salt + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise ValueError("Wrong passphrase or corrupted encrypted cookies file.")
    try:
        comp = _xor_ctr(ct, enc_key)
        return zlib.decompress(comp).decode("utf-8")
    except Exception:
        raise ValueError("Failed to decompress decrypted cookies.")


def normalize_site(site: str) -> str:
    s = re.sub(r"[^a-z0-9._-]+", "", (site or "").strip().lower())
    if s in ("x", "x.com", "twitter.com"):
        s = "twitter"
    elif s in ("yt", "youtube.com", "youtu.be"):
        s = "youtube"
    elif s in ("ig", "instagram.com"):
        s = "instagram"
    elif s in ("tt", "tiktok.com"):
        s = "tiktok"
    elif s in ("fb", "facebook.com"):
        s = "facebook"
    elif s in ("tb", "terabox.com", "1024terabox.com"):
        s = "terabox"
    elif s in ("tg", "t.me"):
        s = "telegram"
    elif s in ("xh", "xhamster.com"):
        s = "xhamster"
    if not _SITE_RE.match(s):
        raise ValueError("Invalid site name. Use letters/numbers like youtube, tiktok, terabox, instagram.")
    return s


def _parse_cookie_stats(text: str) -> tuple[int, list[str]]:
    count = 0
    domains: set[str] = set()
    for line in text.splitlines():
        st = line.strip()
        if not st or (st.startswith("#") and not st.startswith("#HttpOnly_")):
            continue
        parts = st.split("\t")
        if len(parts) >= 7:
            count += 1
            dom = parts[0].replace("#HttpOnly_", "").lstrip(".")
            if dom:
                domains.add(dom)
    return count, sorted(domains)[:6]


def _server_secret() -> str:
    return (config.SECRET_KEY or os.environ.get("COOKIES_ENC_KEY") or "itachi-ck-vault-key")


def _write_runtime_file(site: str, text: str) -> str:
    _CK_DIR.mkdir(parents=True, exist_ok=True)
    path = _CK_DIR / f"{site}.txt"
    tmp = _CK_DIR / f"{site}.txt.tmp"
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    return str(path)


def save_encrypted_cookies(site: str, encrypted_blob: str, passphrase: str = "") -> dict[str, Any]:
    site_key = normalize_site(site)
    use_pass = (passphrase or "").strip() or (os.environ.get("COOKIES_ENC_KEY") or "").strip()
    plaintext = decrypt_blob(encrypted_blob, use_pass)
    count, domains = _parse_cookie_stats(plaintext)
    if count == 0:
        raise ValueError("Decrypted file has 0 Netscape cookies. Export cookies in Netscape cookies.txt format.")

    # Re-encrypt under server secret so Render restarts restore automatically
    stored_blob = encrypt_blob(plaintext, _server_secret())
    meta = {
        "site": site_key,
        "blob": stored_blob,
        "cookie_count": count,
        "domains": domains,
        "updated_at": int(time.time()),
    }
    db_key = f"ck:{site_key}"
    with db.SessionLocal() as session:
        row = session.get(db.Setting, db_key)
        if row is None:
            session.add(db.Setting(key=db_key, value=json.dumps(meta)))
        else:
            row.value = json.dumps(meta)
        session.commit()

    with _LOCK:
        _write_runtime_file(site_key, plaintext)

    return {
        "ok": True,
        "site": site_key,
        "cookie_count": count,
        "domains": domains,
        "updated_at": meta["updated_at"],
    }


def list_cookies() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with db.SessionLocal() as session:
        rows = session.query(db.Setting).filter(db.Setting.key.like("ck:%")).all()
        for r in rows:
            try:
                m = json.loads(r.value or "{}")
                out.append({
                    "site": m.get("site") or r.key[3:],
                    "cookie_count": int(m.get("cookie_count") or 0),
                    "domains": m.get("domains") or [],
                    "updated_at": int(m.get("updated_at") or 0),
                })
            except Exception:
                continue
    out.sort(key=lambda x: x["site"])
    return out


def delete_cookies(site: str) -> bool:
    site_key = normalize_site(site)
    db_key = f"ck:{site_key}"
    deleted = False
    with db.SessionLocal() as session:
        row = session.get(db.Setting, db_key)
        if row is not None:
            session.delete(row)
            session.commit()
            deleted = True
    with _LOCK:
        p = _CK_DIR / f"{site_key}.txt"
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    return deleted


def site_for_url(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().lstrip("www.")
    if host in _HOST_MAP:
        return _HOST_MAP[host]
    for dom, sk in _HOST_MAP.items():
        if host.endswith("." + dom):
            return sk
    parts = host.split(".")
    if len(parts) >= 2:
        return re.sub(r"[^a-z0-9_-]", "", parts[-2])
    return re.sub(r"[^a-z0-9_-]", "", host)


def get_cookie_file(site: str) -> str | None:
    """Return path to runtime Netscape cookies.txt for `site` (restoring from DB if needed)."""
    try:
        site_key = normalize_site(site)
    except ValueError:
        return None
    with _LOCK:
        p = _CK_DIR / f"{site_key}.txt"
        if p.exists() and p.stat().st_size > 20:
            return str(p)
    db_key = f"ck:{site_key}"
    try:
        with db.SessionLocal() as session:
            row = session.get(db.Setting, db_key)
            if row is None or not row.value:
                return None
            meta = json.loads(row.value)
            blob = meta.get("blob") or ""
            if not blob:
                return None
            plaintext = decrypt_blob(blob, _server_secret())
        with _LOCK:
            return _write_runtime_file(site_key, plaintext)
    except Exception:
        return None


def get_cookie_file_for_url(url: str) -> str | None:
    sk = site_for_url(url)
    if not sk:
        return None
    return get_cookie_file(sk)


def get_cookie_header(site: str) -> str:
    """Build an HTTP `Cookie: k=v; ...` header string from a site's Netscape cookies.txt."""
    path = get_cookie_file(site)
    if not path:
        return ""
    pairs: list[str] = []
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="ignore").splitlines():
            st = line.strip()
            if not st or (st.startswith("#") and not st.startswith("#HttpOnly_")):
                continue
            parts = st.split("\t")
            if len(parts) >= 7 and parts[5]:
                pairs.append(f"{parts[5]}={parts[6]}")
    except Exception:
        return ""
    return "; ".join(pairs)
