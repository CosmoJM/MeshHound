"""Local accounts: argon2 password hashes, server-side sessions, per-session CSRF tokens."""

from __future__ import annotations

import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from .db import DB

SESSION_DAYS = 30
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
        (username, hash_password(password), role, int(can_chat), time.time()),
    )


async def authenticate(db: DB, username: str, password: str) -> dict | None:
    u = await db.one("SELECT * FROM users WHERE username=?", (username.strip(),))
    try:
        _ph.verify(u["pw_hash"] if u else _DUMMY, password)
    except (VerificationError, InvalidHashError):
        return None
    if u is None:
        return None
    if _ph.check_needs_rehash(u["pw_hash"]):
        await db.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_password(password), u["id"]))
    return u


async def new_session(db: DB, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    await db.execute(
        "INSERT INTO sessions(token, user_id, csrf, created, expires) VALUES(?,?,?,?,?)",
        (token, user_id, secrets.token_urlsafe(24), now, now + SESSION_DAYS * 86400),
    )
    return token


async def session_user(db: DB, token: str | None) -> dict | None:
    if not token:
        return None
    row = await db.one(
        "SELECT u.id, u.username, u.role, u.can_chat, s.csrf, s.token FROM sessions s "
        "JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?",
        (token, time.time()),
    )
    return row


async def end_session(db: DB, token: str | None) -> None:
    if token:
        await db.execute("DELETE FROM sessions WHERE token=?", (token,))


async def set_password(db: DB, user_id: int, password: str) -> None:
    err = check_password_strength(password)
    if err:
        raise ValueError(err)
    await db.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_password(password), user_id))
    await db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
