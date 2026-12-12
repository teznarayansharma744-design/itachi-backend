"""AES-256-GCM encrypted stream token generator for Cloudflare Worker proxy.

Token format: v1.<iv_b64url>.<ciphertext_b64url>
Key derivation: SHA-256(STREAM_SECRET) -> 32-byte AES-256-GCM key (matches WebCrypto in worker.js).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _b64u_enc(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _derive_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def encrypt_stream_token(
    real_url: str,
    *,
    secret: str,
    ttl_sec: int = 1800,
    sid: str = "",
    kind: str = "video",
    headers: dict[str, str] | None = None,
) -> str:
    if not secret:
        raise ValueError("STREAM_SECRET is not configured")
    payload: dict[str, Any] = {
        "u": real_url,
        "e": int(time.time()) + max(60, int(ttl_sec)),
        "k": kind,
    }
    if sid:
        payload["s"] = sid
    if headers:
        payload["h"] = headers
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    iv = os.urandom(12)
    ct = AESGCM(_derive_key(secret)).encrypt(iv, raw, None)
    return f"v1.{_b64u_enc(iv)}.{_b64u_enc(ct)}"


def wrap_worker_url(
    real_url: str,
    *,
    worker_base: str,
    secret: str,
    ttl_sec: int = 1800,
    sid: str = "",
    kind: str = "video",
    headers: dict[str, str] | None = None,
) -> str:
    if not real_url or not worker_base or not secret:
        return real_url
    tok = encrypt_stream_token(
        real_url,
        secret=secret,
        ttl_sec=ttl_sec,
        sid=sid,
        kind=kind,
        headers=headers,
    )
    return f"{worker_base.rstrip('/')}/s?t={tok}"
