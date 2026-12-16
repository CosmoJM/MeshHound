"""Two-step sign-in codes: TOTP (RFC 6238 with HMAC-SHA1, 6 digits, 30-second steps) and one-time recovery codes.

Standard library only, so no QR code: the Account page shows the secret as text and as an otpauth:// link, which
authenticator apps accept typed in or pasted.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from urllib.parse import quote

STEP, DIGITS, DRIFT = 30, 6, 1  # a code is accepted one step either side of now (clock drift)
RECOVERY_CODES = 10


def new_secret() -> str:
    """160 random bits as base32 without padding, the form authenticator apps expect."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def key_of(secret: str) -> bytes:
    s = secret.replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def hotp(key: bytes, counter: int, digits: int = DIGITS) -> str:
    """RFC 4226: HMAC-SHA1 of the counter, dynamically truncated to `digits` decimal digits."""
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[off : off + 4])[0] & 0x7FFFFFFF
    return str(value % 10**digits).zfill(digits)


def match(secret: str, code: str, now: float, last: int = 0) -> int | None:
    """The time step `code` belongs to, if it is valid now and newer than `last` (the step used last time, so a
    code can't be used twice); otherwise None."""
    code = "".join(code.split())
    if len(code) != DIGITS or not code.isdigit():
        return None
    key, now_step = key_of(secret), int(now // STEP)
    for step in range(now_step - DRIFT, now_step + DRIFT + 1):
        if step > last and hmac.compare_digest(hotp(key, step), code):
            return step
    return None


def uri(secret: str, account: str, issuer: str) -> str:
    label = quote(f"{issuer}:{account}", safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}&digits={DIGITS}&period={STEP}"


def grouped(secret: str) -> str:
    """ "ABCD EFGH …": easier to type into a phone."""
    return " ".join(secret[i : i + 4] for i in range(0, len(secret), 4))


def new_recovery_codes() -> list[str]:
    """Ten codes like 'k7qd2-m4xpa' (50 random bits each), shown once and stored hashed."""
    out = []
    for _ in range(RECOVERY_CODES):
        raw = base64.b32encode(secrets.token_bytes(7)).decode().lower()[:10]
        out.append(f"{raw[:5]}-{raw[5:]}")
    return out


def hash_recovery(code: str) -> str:
    """A recovery code is random, not chosen by a person, so a plain SHA-256 is enough (no slow hash needed)."""
    return hashlib.sha256("".join(code.lower().replace("-", "").split()).encode()).hexdigest()
