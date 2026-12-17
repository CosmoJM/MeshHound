"""Local accounts: argon2 password hashes, server-side sessions, per-session CSRF tokens."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from . import totp
from .db import DB

SESSION_DAYS = 30
SEEN_EVERY = 300  # write a session's "last used" time at most this often (a write per page view is wasteful)
_ph = PasswordHasher()
_DUMMY = _ph.hash("not-a-real-password")


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def check_password_strength(pw: str) -> str | None:
    if len(pw) < 10:
        return "Use at least 10 characters."
    return None


async def create_user(db: DB, username: str, password: str, role: str = "user", can_chat: bool = True) -> int:
    username = username.strip()
    if not username or len(username) > 40:
        raise ValueError("Username must be 1-40 characters.")
    if role not in ("admin", "user"):
        raise ValueError("Unknown role.")
    err = check_password_strength(password)
    if err:
        raise ValueError(err)
    if await db.one("SELECT id FROM users WHERE username=?", (username,)):
        raise ValueError("That username is taken.")
    return await db.execute(
        "INSERT INTO users(username, pw_hash, role, can_chat, created) VALUES(?,?,?,?,?)",
        (username, await _in_thread(hash_password, password), role, int(can_chat), time.time()),
    )


_HASHING: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}  # argon2 takes 64 MiB each: two at once at most


def _verify(pw_hash: str, password: str) -> bool:
    try:
        return _ph.verify(pw_hash, password)
    except (VerificationError, InvalidHashError):
        return False


async def _in_thread(fn, *args):
    """Run an argon2 call in a worker thread, so checks, the radio and other pages never wait for it."""
    sem = _HASHING.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(2))
    async with sem:
        return await asyncio.to_thread(fn, *args)


async def authenticate(db: DB, username: str, password: str) -> dict | None:
    u = await db.one("SELECT * FROM users WHERE username=?", (username.strip(),))
    if not await _in_thread(_verify, u["pw_hash"] if u else _DUMMY, password) or u is None:
        return None
    if _ph.check_needs_rehash(u["pw_hash"]):
        await db.execute("UPDATE users SET pw_hash=? WHERE id=?", (await _in_thread(hash_password, password), u["id"]))
    return u


async def new_session(db: DB, user_id: int, ip: str = "", agent: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    await db.execute(
        "INSERT INTO sessions(token, user_id, csrf, created, expires, last_seen, ip, agent) VALUES(?,?,?,?,?,?,?,?)",
        (token, user_id, secrets.token_urlsafe(24), now, now + SESSION_DAYS * 86400, now, ip[:64], agent[:200]),
    )
    return token


async def session_user(db: DB, token: str | None) -> dict | None:
    if not token:
        return None
    now = time.time()
    row = await db.one(
        "SELECT u.id, u.username, u.role, u.can_chat, u.totp_on, s.csrf, s.token, s.rowid sid, s.last_seen FROM sessions s "
        "JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?",
        (token, now),
    )
    if row is not None and (row["last_seen"] or 0) < now - SEEN_EVERY:
        await db.execute("UPDATE sessions SET last_seen=? WHERE token=?", (now, token))
    return row


async def end_session(db: DB, token: str | None) -> None:
    if token:
        await db.execute("DELETE FROM sessions WHERE token=?", (token,))


async def list_sessions(db: DB, user_id: int) -> list[dict]:
    """A user's live sessions, most recently used first. Rows carry `sid` (rowid), never the token."""
    rows = await db.all(
        "SELECT rowid sid, created, last_seen, ip, agent FROM sessions WHERE user_id=? AND expires>? "
        "ORDER BY COALESCE(last_seen, created) DESC",
        (user_id, time.time()),
    )
    for r in rows:
        r["browser"] = describe_agent(r["agent"])
    return rows


async def end_sessions(db: DB, user_id: int, *, keep: str | None = None, sid: int | None = None) -> int:
    """Log out a user's sessions: all of them, all but `keep` (a token), or just `sid`. Returns how many ended."""
    sql, args = "DELETE FROM sessions WHERE user_id=?", [user_id]
    if keep is not None:
        sql, args = sql + " AND token<>?", [*args, keep]
    if sid is not None:
        sql, args = sql + " AND rowid=?", [*args, sid]
    before = (await db.one("SELECT COUNT(*) n FROM sessions WHERE user_id=?", (user_id,)))["n"]
    await db.execute(sql, args)
    return before - (await db.one("SELECT COUNT(*) n FROM sessions WHERE user_id=?", (user_id,)))["n"]


_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (
    ("Android", "Android"),
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("Windows", "Windows"),
    ("Mac OS X", "macOS"),
    ("CrOS", "ChromeOS"),
    ("Linux", "Linux"),
)


def describe_agent(agent: str) -> str:
    """ "Firefox on Android" from a User-Agent header; a short guess, good enough to tell sessions apart."""
    if not agent:
        return "Unknown browser"
    if re.match(r"(curl|python-requests|httpx|Wget)/", agent):
        return agent.split(" ", 1)[0][:40]
    browser = next((name for key, name in _BROWSERS if key in agent), "Browser")
    system = next((name for key, name in _SYSTEMS if key in agent), "")
    return f"{browser} on {system}" if system else browser


# Login throttling. Per address: stops one machine guessing fast. Per username: stops guessing one account's
# password from many addresses. Counts live in the database, so a restart doesn't reset them.
IP_LIMIT, IP_WINDOW = 8, 300
USER_LIMIT, USER_WINDOW = 10, 900


CURRENT_LIMIT = 5  # wrong "current password" answers in USER_WINDOW before the session is ended


def _keys(ip: str, username: str) -> list[tuple[str, int, int]]:
    return [(f"ip:{ip}", IP_LIMIT, IP_WINDOW), (f"user:{username.strip().lower()[:40]}", USER_LIMIT, USER_WINDOW)]


async def device_mark(db: DB, username: str) -> str:
    """A browser's proof that this username logged in from it before (the value of a long-lived cookie). Such a
    browser isn't held up by the username's lock, so guesses from elsewhere can't lock the real user out."""
    secret = await db.get_setting("device_secret")
    if not secret:
        secret = secrets.token_hex(32)
        await db.set_setting("device_secret", secret)
    msg = f"device:{username.strip().lower()}".encode()
    return hmac.new(bytes.fromhex(secret), msg, hashlib.sha256).hexdigest()[:32]


async def login_wait(db: DB, ip: str, username: str, known_device: bool = False) -> int:
    """Seconds until this address may try this username again; 0 when it may try now. A known device is held up
    only by its own address's failures, never by the username's lock."""
    now, wait = time.time(), 0.0
    for key, limit, window in _keys(ip, username)[: 1 if known_device else 2]:
        rows = await db.all("SELECT ts FROM login_failures WHERE key=? AND ts>? ORDER BY ts", (key, now - window))
        if len(rows) >= limit:
            wait = max(wait, rows[len(rows) - limit]["ts"] + window - now)
    return int(wait) + 1 if wait > 0 else 0


async def login_failed(db: DB, ip: str, username: str) -> bool:
    """Count a wrong password. True when this one locked the username (worth a line in the event log)."""
    now = time.time()
    for key, _, _ in _keys(ip, username):
        await db.execute("INSERT INTO login_failures(key, ts) VALUES(?, ?)", (key, now))
    key, limit, window = _keys(ip, username)[1]
    row = await db.one("SELECT COUNT(*) n FROM login_failures WHERE key=? AND ts>?", (key, now - window))
    return row["n"] == limit


async def current_password_ok(db: DB, user_id: int, username: str, password: str) -> bool | None:
    """Check the "current password" asked before account changes. True or False; None when there have been too
    many wrong answers (CURRENT_LIMIT in USER_WINDOW): the caller ends the session."""
    key, now = f"current:{user_id}", time.time()
    if await authenticate(db, username, password):
        await db.execute("DELETE FROM login_failures WHERE key=?", (key,))
        return True
    await db.execute("INSERT INTO login_failures(key, ts) VALUES(?, ?)", (key, now))
    row = await db.one("SELECT COUNT(*) n FROM login_failures WHERE key=? AND ts>?", (key, now - USER_WINDOW))
    if row["n"] >= CURRENT_LIMIT:
        await db.execute("DELETE FROM login_failures WHERE key=?", (key,))
        return None
    return False


async def login_succeeded(db: DB, ip: str, username: str) -> None:
    for key, _, _ in _keys(ip, username):
        await db.execute("DELETE FROM login_failures WHERE key=?", (key,))


async def set_password(db: DB, user_id: int, password: str) -> None:
    err = check_password_strength(password)
    if err:
        raise ValueError(err)
    await db.execute("UPDATE users SET pw_hash=? WHERE id=?", (await _in_thread(hash_password, password), user_id))
    await db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    u = await db.one("SELECT username FROM users WHERE id=?", (user_id,))
    if u:  # a new password also lifts a lockout (reset-password is the way back in)
        await db.execute("DELETE FROM login_failures WHERE key=?", (f"user:{u['username'].lower()[:40]}",))


# Read-only API tokens (T-311). A token is "mh_" and 32 random bytes; only its SHA-256 is stored (a slow hash like
# argon2 buys nothing for a random 256-bit secret and would cost a Pi Zero on every scrape).
TOKEN_PREFIX = "mh_"
TOKEN_SEEN_EVERY = 60  # write a token's "last used" time at most once a minute


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def create_api_token(db: DB, name: str, created_by: str) -> tuple[int, str]:
    """A new viewer token: (id, the token). The token itself is never stored; show it once."""
    name = " ".join(name.split())
    if not name or len(name) > 60:
        raise ValueError("Give the token a name of 1-60 characters.")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    tid = await db.execute(
        "INSERT INTO api_tokens(name, hash, role, created, created_by) VALUES(?,?,?,?,?)",
        (name, _token_hash(token), "viewer", time.time(), created_by),
    )
    return tid, token


async def list_api_tokens(db: DB) -> list[dict]:
    return await db.all("SELECT id, name, role, created, last_used, created_by FROM api_tokens ORDER BY id")


async def token_user(db: DB, header: str | None) -> dict | None:
    """The account-like dict for an `Authorization: Bearer mh_...` header, or None. Every stored hash is compared
    in constant time (there are only a few), so timing says nothing about which part matched."""
    scheme, _, token = (header or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token.startswith(TOKEN_PREFIX) or len(token) > 100:
        return None
    want, found = _token_hash(token), None
    for row in await db.all("SELECT id, name, hash, role, last_used FROM api_tokens"):
        if secrets.compare_digest(row["hash"], want):
            found = row
    if found is None:
        return None
    now = time.time()
    if (found["last_used"] or 0) < now - TOKEN_SEEN_EVERY:
        await db.execute("UPDATE api_tokens SET last_used=? WHERE id=?", (now, found["id"]))
    return {"id": None, "username": f"token:{found['name']}", "role": found["role"], "can_chat": 0, "token": True}


# Two-step sign-in (T-313). The secret is sealed with the vault; recovery codes are kept as hashes.
PENDING_SECONDS = 300  # a login that passed the password step waits this long for its code


async def start_two_step(db: DB, user_id: int) -> str:
    """A new secret for the user to add to their app. Two-step stays off until `confirm_two_step`."""
    secret = totp.new_secret()
    await db.execute(
        "UPDATE users SET totp_secret=?, totp_on=0, totp_last=0, recovery='[]' WHERE id=?",
        (db.vault.seal(secret), user_id),
    )
    return secret


async def confirm_two_step(db: DB, user_id: int, code: str) -> list[str] | None:
    """Turn two-step on once a code from the app matches. Returns the recovery codes (shown once), or None."""
    u = await db.one("SELECT totp_secret, totp_on FROM users WHERE id=?", (user_id,))
    if not u or u["totp_on"] or not u["totp_secret"]:
        return None
    step = totp.match(db.vault.open(u["totp_secret"]), code, time.time())
    if step is None:
        return None
    codes = totp.new_recovery_codes()
    await db.execute(
        "UPDATE users SET totp_on=1, totp_last=?, recovery=? WHERE id=?",
        (step, json.dumps([totp.hash_recovery(c) for c in codes]), user_id),
    )
    return codes


async def new_recovery_codes(db: DB, user_id: int) -> list[str]:
    codes = totp.new_recovery_codes()
    await db.execute(
        "UPDATE users SET recovery=? WHERE id=? AND totp_on=1",
        (json.dumps([totp.hash_recovery(c) for c in codes]), user_id),
    )
    return codes


async def check_code(db: DB, user_id: int, code: str) -> str | None:
    """The second step: "code" for a valid code from the app (each works once), "recovery" for an unused recovery
    code (now used up), None otherwise."""
    u = await db.one("SELECT totp_secret, totp_last, recovery FROM users WHERE id=? AND totp_on=1", (user_id,))
    if not u:
        return None
    step = totp.match(db.vault.open(u["totp_secret"]), code, time.time(), u["totp_last"])
    if step is not None:
        await db.execute("UPDATE users SET totp_last=? WHERE id=?", (step, user_id))
        return "code"
    hashes, given = json.loads(u["recovery"] or "[]"), totp.hash_recovery(code)
    for h in hashes:
        if secrets.compare_digest(h, given):
            hashes.remove(h)
            await db.execute("UPDATE users SET recovery=? WHERE id=?", (json.dumps(hashes), user_id))
            return "recovery"
    return None


async def reset_two_step(db: DB, user_id: int) -> None:
    await db.execute("UPDATE users SET totp_secret='', totp_on=0, totp_last=0, recovery='[]' WHERE id=?", (user_id,))
    await db.execute("DELETE FROM login_pending WHERE user_id=?", (user_id,))


async def new_pending(db: DB, user_id: int, next_url: str) -> str:
    """The half-logged-in state between the password and the code, kept here rather than in the browser."""
    token = secrets.token_urlsafe(32)
    await db.execute("DELETE FROM login_pending WHERE expires<?", (time.time(),))
    await db.execute(
        "INSERT INTO login_pending(token, user_id, expires, next) VALUES(?,?,?,?)",
        (token, user_id, time.time() + PENDING_SECONDS, next_url),
    )
    return token


async def pending_user(db: DB, token: str | None) -> dict | None:
    if not token:
        return None
    return await db.one(
        "SELECT p.token, p.next, u.id, u.username FROM login_pending p JOIN users u ON u.id=p.user_id "
        "WHERE p.token=? AND p.expires>?",
        (token, time.time()),
    )
