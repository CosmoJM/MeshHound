"""Backups (T-314): scheduled snapshots of the database, and full backups to download and restore.

A snapshot is a consistent copy made with SQLite's backup API in a worker thread, so checks keep running while it's
written. A full backup is a .tar.gz holding a fresh copy of the database, the key that opens saved secrets
(`secret.key`) and manifest.json; it can be encrypted with a passphrase (AES-256-GCM, key from scrypt).
Blocking functions here run in a thread (`asyncio.to_thread`); the async ones are for the hub and the web app.
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import tarfile
import tempfile
import time
from urllib.parse import quote

from Crypto.Cipher import AES  # nosec B413  # pycryptodome, as in vault.py

from . import __version__
from .db import DB, MIGRATIONS
from .vault import KEY_FILE, Vault

NAME_RE = re.compile(r"(meshhound|pre-restore)-(\d{8}-\d{6})\.(db|tar\.gz)")  # files listed on the Settings page
SCHEDULES = {"off": 0, "daily": 86400, "weekly": 7 * 86400}
MIN_FREE = 200 * 1024 * 1024  # skip a snapshot when the disk has less than this free
MAX_SIZE = 2 * 1024**3  # largest backup file, and largest database in one
DB_NAME, MANIFEST = "meshhound.db", "manifest.json"
MEMBERS = {MANIFEST: 65536, KEY_FILE: 32, DB_NAME: MAX_SIZE}  # the only names a full backup may hold, with size limits
MAGIC = b"MHBK1\n"  # an encrypted backup starts with this, then salt (16), nonce (12), ciphertext, tag (16)


class BackupError(ValueError):
    """A backup can't be made or restored; the message says why in plain words."""


def backup_dir(db: DB) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db.path)), "backups")


def size_text(n: int) -> str:
    return f"{n / 1048576:.1f} MB"


def stamp(now: float) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))


def listing(folder: str) -> list[dict]:
    """Snapshots and pre-restore copies in the backups folder, newest first."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    out = []
    for n in names:
        if m := NAME_RE.fullmatch(n):
            ts = calendar.timegm(time.strptime(m[2], "%Y%m%d-%H%M%S"))
            out.append({"name": n, "size": os.path.getsize(os.path.join(folder, n)), "ts": ts, "full": m[3] != "db"})
    return sorted(out, key=lambda s: (s["ts"], s["name"]), reverse=True)


def _new_file(path: str) -> None:
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))


def copy_db(src: str, dst: str) -> None:
    """A consistent copy of a live database as one 0600 file. In WAL mode the copy doesn't hold up writers."""
    _new_file(dst)
    s, d = sqlite3.connect(src), sqlite3.connect(dst)
    try:
        s.backup(d)  # one step: a single read transaction, so the copy is one point in time
        d.execute("PRAGMA journal_mode=DELETE")  # no -wal file beside the copy
    finally:
        d.close()
        s.close()


def _take(db_path: str, folder: str, keep: int, now: float) -> tuple[int, int]:
    os.makedirs(folder, mode=0o700, exist_ok=True)
    free = shutil.disk_usage(folder).free
    if free < MIN_FREE:
        raise BackupError(f"Snapshot skipped: only {size_text(free)} free on the disk")
    path = os.path.join(folder, f"meshhound-{stamp(now)}.db")
    if os.path.exists(path):
        raise BackupError("Snapshot skipped: one was taken this second")
    try:
        copy_db(db_path, path + ".partial")
        os.replace(path + ".partial", path)
    finally:
        if os.path.exists(path + ".partial"):
            os.remove(path + ".partial")
    snaps = [s for s in listing(folder) if s["name"].startswith("meshhound-")]
    for s in snaps[keep:]:
        os.remove(os.path.join(folder, s["name"]))
    return os.path.getsize(path), min(len(snaps), keep)


async def snapshot(db: DB, keep: int, now: float | None = None) -> str:
    """Write a snapshot now and keep the newest `keep`; logs one event and returns its text."""
    try:
        size, kept = await asyncio.to_thread(_take, db.path, backup_dir(db), max(1, keep), now or time.time())
    except BackupError as e:
        await db.log("backup", str(e), "warn")
        raise
    text = f"Snapshot saved, {size_text(size)}; {kept} kept"
    await db.log("backup", text)
    return text


async def scheduled(db: DB, now: float | None = None) -> str | None:
    """Called every hour: snapshot when the newest one is older than the schedule. Returns the event text."""
    s = await db.settings()
    every = SCHEDULES.get(s.get("backup_schedule"), 0)
    if not every:
        return None
    now = now or time.time()
    snaps = [x for x in await asyncio.to_thread(listing, backup_dir(db)) if x["name"].startswith("meshhound-")]
    if snaps and now - snaps[0]["ts"] < every - 900:  # a little slack, so the hourly tick doesn't drift later
        return None
    try:
        return await snapshot(db, int(s.get("backup_keep") or 7), now)
    except BackupError:
        return None


# --- full backups ------------------------------------------------------------------------------------
def _kdf(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2**14, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


class _Sealer:
    """A write-only file that encrypts what tarfile writes to it."""

    def __init__(self, raw, passphrase: str):
        salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
        self.raw, self.c = raw, AES.new(_kdf(passphrase, salt), AES.MODE_GCM, nonce=nonce)
        raw.write(MAGIC + salt + nonce)

    def write(self, b) -> int:
        self.raw.write(self.c.encrypt(bytes(b)))
        return len(b)

    def flush(self) -> None:
        pass

    def finish(self) -> None:
        self.raw.write(self.c.digest())


def _unseal(src: str, dst: str, passphrase: str) -> None:
    size = os.path.getsize(src)
    with open(src, "rb") as f:
        head = f.read(len(MAGIC) + 28)
        c = AES.new(_kdf(passphrase, head[6:22]), AES.MODE_GCM, nonce=head[22:34])
        left = size - len(head) - 16
        _new_file(dst)
        with open(dst, "wb") as out:
            while left > 0:
                chunk = f.read(min(left, 1 << 20))
                if not chunk:
                    break
                out.write(c.decrypt(chunk))
                left -= len(chunk)
        try:
            c.verify(f.read(16))
        except ValueError:
            raise BackupError("Wrong passphrase, or the backup file is damaged.") from None


def manifest(key: bytes) -> dict:
    return {
        "meshhound": __version__,
        "schema": len(MIGRATIONS),
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "instance": hashlib.sha256(b"meshhound-instance:" + key).hexdigest()[:16],  # names the install, hides the key
    }


def _member(name: str, size: int) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mode, ti.mtime = size, 0o600, int(time.time())
    return ti


def make_archive(db_path: str, key: bytes, out: str, passphrase: str = "") -> None:
    """Write a full backup to `out` (created 0600): database copy, key and manifest, encrypted if a passphrase is set."""
    tmp_db = out + ".db.partial"
    copy_db(db_path, tmp_db)
    created = False
    try:
        _new_file(out)
        created = True
        with open(out, "wb") as raw:
            sink = _Sealer(raw, passphrase) if passphrase else raw
            with tarfile.open(fileobj=sink, mode="w:gz") as tar:
                info = json.dumps(manifest(key), indent=1).encode()
                for name, data in ((MANIFEST, info), (KEY_FILE, key)):
                    tar.addfile(_member(name, len(data)), io.BytesIO(data))
                with open(tmp_db, "rb") as f:
                    tar.addfile(_member(DB_NAME, os.path.getsize(tmp_db)), f)
            if passphrase:
                sink.finish()
    except BaseException:
        if created:  # never leave a half-written backup that looks complete
            os.remove(out)
        raise
    finally:
        os.remove(tmp_db)


def check_db(path: str) -> int:
    """Check a database file before it replaces the live one; returns its schema version."""
    try:
        con = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True)
        try:
            (ok,) = con.execute("PRAGMA integrity_check").fetchone()
            if ok != "ok":
                raise BackupError("The database in the backup is damaged (its integrity check failed).")
            (ver,) = con.execute("PRAGMA user_version").fetchone()
            if ver > len(MIGRATIONS):
                raise BackupError(
                    f"This backup is from a newer MeshHound (database version {ver}; this one knows up to "
                    f"{len(MIGRATIONS)}). Update MeshHound first."
                )
            con.execute("SELECT id FROM monitors LIMIT 1").fetchall()
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        raise BackupError("The database in the backup is damaged or isn't a MeshHound database.") from e
    return ver


def unpack(path: str, work: str, passphrase: str = "") -> tuple[str, bytes, dict]:
    """Check a full backup and unpack it into `work`: returns (database path, key, manifest)."""
    if os.path.getsize(path) > MAX_SIZE:
        raise BackupError("That file is too big for a MeshHound backup.")
    with open(path, "rb") as f:
        encrypted = f.read(len(MAGIC)) == MAGIC
    if encrypted:
        if not passphrase:
            raise BackupError("This backup is encrypted: enter its passphrase.")
        _unseal(path, os.path.join(work, "plain.tar.gz"), passphrase)
        path = os.path.join(work, "plain.tar.gz")
    got: dict[str, str] = {}
    try:
        with tarfile.open(path, "r:gz") as tar:
            for m in tar:
                if m.name not in MEMBERS or m.name in got or not m.isfile():  # fixed names: no paths, no links
                    raise BackupError(
                        f"That backup holds something unexpected ({m.name[:60]!r}); nothing was restored."
                    )
                if m.size > MEMBERS[m.name]:
                    raise BackupError(f"{m.name} in the backup is too big.")
                got[m.name] = os.path.join(work, m.name)
                _new_file(got[m.name])
                with tar.extractfile(m) as src, open(got[m.name], "wb") as out:
                    shutil.copyfileobj(src, out)
    except (tarfile.TarError, EOFError, OSError) as e:
        raise BackupError("That isn't a MeshHound backup file.") from e
    if set(got) != set(MEMBERS):
        raise BackupError(f"That backup is missing {', '.join(sorted(set(MEMBERS) - set(got)))}.")
    with open(got[KEY_FILE], "rb") as f:
        key = f.read()
    try:
        with open(got[MANIFEST], encoding="utf-8") as f:
            info = json.load(f)
        schema = int(info["schema"])
    except (ValueError, KeyError, TypeError) as e:
        raise BackupError("The backup's manifest.json can't be read.") from e
    if len(key) != 32:
        raise BackupError("The key in the backup is damaged.")
    if schema > len(MIGRATIONS):
        raise BackupError(
            f"This backup is from a newer MeshHound ({info.get('meshhound', '?')}). Update MeshHound first."
        )
    check_db(got[DB_NAME])
    return got[DB_NAME], key, info


def save_upload(src, path: str) -> None:
    """Copy an uploaded file (already spooled by the web server) to a 0600 file, up to MAX_SIZE."""
    src.seek(0)
    _new_file(path)
    with open(path, "wb") as out:
        while chunk := src.read(1 << 20):
            out.write(chunk)
            if out.tell() > MAX_SIZE:
                raise BackupError("That file is too big for a MeshHound backup.")


def work_dir(db: DB) -> str:
    """A private scratch folder inside backups/ (same disk, so files can be moved into place)."""
    os.makedirs(backup_dir(db), mode=0o700, exist_ok=True)
    return tempfile.mkdtemp(prefix=".work-", dir=backup_dir(db))


def _swap(db_path: str, new_db: str, key_path: str, key: bytes | None) -> tuple[str, bytes]:
    """Move the live files aside and the new ones in; returns what's needed to undo it."""
    aside = db_path + ".before-restore"
    for suffix in ("", "-wal", "-shm"):  # a stale -wal must never be read with another database
        if os.path.exists(db_path + suffix):
            os.replace(db_path + suffix, aside + suffix)
    with open(key_path, "rb") as f:
        old_key = f.read()
    os.replace(new_db, db_path)
    if key is not None and key != old_key:
        _write_key(key_path, key)
    return aside, old_key


def _write_key(key_path: str, key: bytes) -> None:
    tmp = key_path + ".new"
    _new_file(tmp)
    with open(tmp, "wb") as f:
        f.write(key)
    os.replace(tmp, key_path)


def _undo(db_path: str, aside: str, key_path: str, old_key: bytes) -> None:
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
        if os.path.exists(aside + suffix):
            os.replace(aside + suffix, db_path + suffix)
    _write_key(key_path, old_key)


async def swap_in(db: DB, new_db: str, key: bytes | None) -> None:
    """Replace the live database (and key) with checked files, then reopen it (migrations run) and end every
    session. The hub must be stopped first. On any error the old files are put back and reopened."""
    key_path = db.vault.path
    db.vault.key  # noqa: B018  # make sure the key file exists before it is set aside
    await db.close()
    aside, old_key = await asyncio.to_thread(_swap, db.path, new_db, key_path, key)
    try:
        db.vault = Vault(os.path.dirname(key_path))
        await db.open()
        await db.execute("DELETE FROM sessions")
    except Exception:
        await db.close()
        await asyncio.to_thread(_undo, db.path, aside, key_path, old_key)
        db.vault = Vault(os.path.dirname(key_path))
        await db.open()
        raise
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(aside + suffix):  # noqa: ASYNC240  # a few stat calls, once per restore
            os.remove(aside + suffix)
