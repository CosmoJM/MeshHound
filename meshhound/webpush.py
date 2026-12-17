"""Web Push to subscribed browsers (T-315), with pycryptodome and httpx: no extra dependency.

Each message is encrypted for one browser (RFC 8291, aes128gcm from RFC 8188) and signed with this install's VAPID
key (RFC 8292, an ES256 JWT). The key pair is made once; the private key is sealed with the vault.

A subscription's endpoint is an address a browser hands us, and MeshHound then posts to it. So it must be https, and
it may not point at a loopback, private, link-local or otherwise non-public address (that would let any account make
the server post to services on the LAN). The push_private_endpoints setting lifts the address check for a
self-hosted push service on the LAN.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import struct
import time
from urllib.parse import urlsplit

import httpx
from Crypto.Cipher import AES  # nosec B413  # pycryptodome, as in vault.py
from Crypto.Hash import SHA256  # nosec B413
from Crypto.PublicKey import ECC  # nosec B413
from Crypto.Signature import DSS  # nosec B413

from . import plain

TTL = 24 * 3600  # a push service keeps an undelivered alert this long (phone off, browser closed)
RECORD = 4096  # one aes128gcm record; the payload stays well under it
GONE = (404, 410)  # the browser unsubscribed or the subscription expired: forget it


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _point(raw: bytes) -> ECC.EccKey:
    """A public key from its 65-byte uncompressed form; ValueError if it isn't a point on P-256."""
    if len(raw) != 65 or raw[0] != 4:
        raise ValueError("not an uncompressed P-256 key")
    return ECC.construct(curve="P-256", point_x=int.from_bytes(raw[1:33]), point_y=int.from_bytes(raw[33:]))


def _raw(key: ECC.EccKey) -> bytes:
    q = key.pointQ
    return b"\x04" + int(q.x).to_bytes(32) + int(q.y).to_bytes(32)


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def make_keys() -> tuple[str, str]:
    """A new VAPID key pair: (private, public), base64url, as browsers and push services expect them."""
    k = ECC.generate(curve="P-256")
    return b64u(int(k.d).to_bytes(32)), b64u(_raw(k))


def encrypt(
    payload: bytes, p256dh: str, auth: str, as_private: bytes | None = None, salt: bytes | None = None
) -> bytes:
    """The aes128gcm body for one browser (RFC 8291 §3.4). A fresh key and salt each time, except in tests."""
    ua_public = unb64u(p256dh)
    ua, secret = _point(ua_public), unb64u(auth)
    if len(secret) != 16:
        raise ValueError("the auth secret must be 16 bytes")
    me = ECC.construct(curve="P-256", d=int.from_bytes(as_private)) if as_private else ECC.generate(curve="P-256")
    as_public, salt = _raw(me), salt or os.urandom(16)
    shared = int((ua.pointQ * me.d).x).to_bytes(32)
    ikm = _hmac(_hmac(secret, shared), b"WebPush: info\0" + ua_public + as_public + b"\1")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\0\1")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\0\1")[:12]
    ct, tag = AES.new(cek, AES.MODE_GCM, nonce=nonce).encrypt_and_digest(payload + b"\2")  # \2: the last record
    return salt + struct.pack("!IB", RECORD, len(as_public)) + as_public + ct + tag


def vapid(endpoint: str, private: str, public: str, subject: str, now: float | None = None) -> str:
    """The Authorization header value: `vapid t=<ES256 JWT>, k=<public key>` (RFC 8292 §3)."""
    u = urlsplit(endpoint)
    claims = {"aud": f"{u.scheme}://{u.netloc}", "exp": int((now or time.time()) + 12 * 3600), "sub": subject}
    signed = ".".join(
        b64u(json.dumps(x, separators=(",", ":")).encode()) for x in ({"typ": "JWT", "alg": "ES256"}, claims)
    )
    key = ECC.construct(curve="P-256", d=int.from_bytes(unb64u(private)))
    sig = DSS.new(key, "fips-186-3", encoding="binary").sign(SHA256.new(signed.encode()))
    return f"vapid t={signed}.{b64u(sig)}, k={public}"


async def check_endpoint(url: str, allow_private: bool = False) -> str | None:
    """Why MeshHound won't post to this push endpoint, or None."""
    try:
        u = urlsplit(url)
        host, port = u.hostname, u.port or 443
    except ValueError:
        return "isn't a valid address"
    if u.scheme != "https" or not host or u.username or u.password or len(url) > 2000:
        return "must be a plain https address"
    if allow_private:
        return None
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return f"has a host name ({host}) that can't be found"
    for *_, addr in found:
        ip = ipaddress.ip_address(str(addr[0]).split("%")[0])
        if not (getattr(ip, "ipv4_mapped", None) or ip).is_global:
            return "is on a private or local network (see push_private_endpoints in the README)"
    return None


def client() -> httpx.AsyncClient:
    """The HTTP client for push services (tests swap it for one that trusts their own certificate)."""
    return httpx.AsyncClient(follow_redirects=False)


def cut(text: str, limit: int) -> str:
    return text.encode()[:limit].decode(errors="ignore")


async def send(sub: dict, message: dict, keys: dict, allow_private: bool, urgency: str = "high") -> tuple[int, str]:
    """POST one notification to one browser. (HTTP status, or 0 when nothing was posted; a short reason)."""
    if why := await check_endpoint(sub["endpoint"], allow_private):
        return 0, f"the push address {why}"
    data = json.dumps(message, ensure_ascii=False).encode()

    def prepare() -> tuple[bytes, str]:  # elliptic-curve maths: off the event loop on a slow Pi
        subject = sub.get("origin") or "mailto:admin@meshhound.invalid"
        return encrypt(data, sub["p256dh"], sub["auth"]), vapid(
            sub["endpoint"], keys["private"], keys["public"], subject
        )

    body, auth = await asyncio.to_thread(prepare)
    headers = {"Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "Authorization": auth}
    try:
        async with client() as c:
            r = await c.post(
                sub["endpoint"], content=body, headers=headers | {"TTL": str(TTL), "Urgency": urgency}, timeout=20
            )
    except httpx.HTTPError as e:
        return 0, plain.explain(e)
    return r.status_code, "sent" if r.status_code < 300 else f"the push service answered {r.status_code}"


async def vapid_keys(db) -> dict:
    """{"public", "private"}: made on first use (the web app's start); the private key is sealed with the vault."""
    saved = await db.get_setting("push_vapid")
    if not saved:
        private, public = make_keys()
        new = json.dumps({"public": public, "private": db.vault.seal(private)})
        await db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('push_vapid', ?)", (new,))
        saved = await db.get_setting("push_vapid")
    return {"public": saved["public"], "private": db.vault.open(saved["private"])}


async def deliver(db, title: str, body: str, link: str | None) -> tuple[bool | None, str]:
    """Send to every subscribed browser. True: at least one got it. False: none did, try again later.
    None: there is nobody to send to. Subscriptions the push service no longer knows are removed."""
    subs = await db.all("SELECT * FROM push_subs ORDER BY id")
    if not subs:
        return None, "no browser has turned on notifications (Account page)"
    keys, allow = await vapid_keys(db), bool(await db.get_setting("push_private_endpoints"))
    message = {"title": cut(title, 300), "body": cut(body, 2500), "url": link or "/"}
    results = await asyncio.gather(*(send(s, message, keys, allow) for s in subs))
    sent, why = 0, ""
    gone = [s["id"] for s, (status, _) in zip(subs, results, strict=True) if status in GONE]
    for status, info in results:
        sent += 200 <= status < 300
        why = why if 200 <= status < 300 or status in GONE else info
    if gone:
        await db.execute(f"DELETE FROM push_subs WHERE id IN ({','.join('?' * len(gone))})", gone)  # nosec B608
        await db.log("delivery", f"Browser push: removed {len(gone)} browser(s) that unsubscribed")
    if sent:
        return True, f"sent to {sent} of {len(subs)} browser(s)"
    return (None, "every subscribed browser has unsubscribed") if len(gone) == len(subs) else (False, why)
