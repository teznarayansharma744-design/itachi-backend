#!/usr/bin/env python3
"""
Termux Cookies Encryptor for Itachi Universe Admin Panel (ITACHI_CK1).
Zero external dependencies — works directly in Termux Python 3!

Usage:
    python3 encrypt_cookies.py cookies.txt YOUR_PASSPHRASE
    -> creates cookies.enc (upload this file or paste its text in Admin Panel -> Cookies)
"""

import base64
import hashlib
import hmac
import secrets
import struct
import sys
import zlib
from pathlib import Path


def encrypt_cookies(plaintext: str, passphrase: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 100_000, dklen=64)
    enc_key, mac_key = dk[:32], dk[32:]
    comp = zlib.compress(plaintext.encode("utf-8"), level=9)
    out = bytearray(len(comp))
    pos = 0
    counter = 0
    while pos < len(comp):
        block = hashlib.sha256(enc_key + struct.pack(">I", counter)).digest()
        n = min(32, len(comp) - pos)
        for i in range(n):
            out[pos + i] = comp[pos + i] ^ block[i]
        pos += n
        counter += 1
    ct = bytes(out)
    mac = hmac.new(mac_key, b"ITACHI_CK1" + salt + ct, hashlib.sha256).digest()
    return "ITACHI_CK1:" + base64.b64encode(salt + mac + ct).decode("ascii")


def main() -> None:
    if len(sys.argv) < 3:
        print("Usage: python3 encrypt_cookies.py <cookies.txt> <passphrase> [output.enc]")
        sys.exit(1)
    src = Path(sys.argv[1])
    if not src.is_file():
        print(f"Error: file not found: {src}")
        sys.exit(1)
    passphrase = sys.argv[2]
    dst = Path(sys.argv[3]) if len(sys.argv) >= 4 else src.with_suffix(".enc")
    text = src.read_text(encoding="utf-8", errors="ignore")
    blob = encrypt_cookies(text, passphrase)
    dst.write_text(blob + "\n", encoding="utf-8")
    print(f"Encrypted {src} -> {dst} ({len(blob)} chars)")
    print("Ab Admin Panel -> Cookies me jao, site select karo, ye .enc file choose karo aur wahi passphrase daal kar Upload karo.")


if __name__ == "__main__":
    main()
