"""Backups (T-314): scheduled snapshots, full backup archives, and restore."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import stat
import tarfile
from collections import namedtuple

import pytest
from fastapi.testclient import TestClient

from meshhound import backup
from meshhound.db import DB, MIGRATIONS
from meshhound.web.app import create_app
from tests.test_route_security import build_world

DAY = 86400
T0 = 1_800_000_000.0


@pytest.fixture
async def db(tmp_path):
    d = DB(str(tmp_path / "meshhound.db"))
    await d.open()
    try:
        yield d
    finally:
        await d.close()


def names(db: DB) -> list[str]:
    return [s["name"] for s in backup.listing(backup.backup_dir(db))]


async def test_snapshots_follow_the_schedule_and_are_pruned(db):
    await db.set_setting("backup_keep", 3)
    for day in range(5):
        assert (await backup.scheduled(db, T0 + day * DAY)).startswith("Snapshot saved, ")
        assert await backup.scheduled(db, T0 + day * DAY + 3600) is None  # the next hourly tick: not due yet
    assert names(db) == [f"meshhound-{backup.stamp(T0 + d * DAY)}.db" for d in (4, 3, 2)]
    for s in names(db):
        assert stat.S_IMODE(os.stat(os.path.join(backup.backup_dir(db), s)).st_mode) == 0o600
    last = await db.one("SELECT text FROM events WHERE source='backup' ORDER BY id DESC LIMIT 1")
    assert last["text"].endswith("; 3 kept")
    await db.set_setting("backup_schedule", "weekly")
    assert await backup.scheduled(db, T0 + 6 * DAY) is None
    assert await backup.scheduled(db, T0 + 11 * DAY)
    await db.set_setting("backup_schedule", "off")
    assert await backup.scheduled(db, T0 + 30 * DAY) is None


async def test_low_disk_skips_with_a_warning(db, monkeypatch):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(10**9, 10**9 - 50 * 2**20, 50 * 2**20))
    assert await backup.scheduled(db, T0) is None
    assert names(db) == []
    ev = await db.one("SELECT level, text FROM events WHERE source='backup'")
    assert ev == {"level": "warn", "text": "Snapshot skipped: only 50.0 MB free on the disk"}


async def test_snapshot_is_consistent_while_writes_go_on(db):
    await db.execute("CREATE TABLE t (n INTEGER, pad TEXT)")
    await db.conn.executemany("INSERT INTO t VALUES (?, ?)", [(i, "x" * 500) for i in range(20000)])
    await db.conn.commit()
    stop, written = asyncio.Event(), []

    async def writer():
        i = 0
        while not stop.is_set():
            await db.execute("INSERT INTO t VALUES (?, 'y')", (i,))
            written.append(i)
            i += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(writer())
    await asyncio.sleep(0.01)
    try:
        await backup.snapshot(db, 7)
    finally:
        stop.set()
        await task
    assert written  # the loop kept running: the copy didn't block it
    (snap,) = names(db)
    con = sqlite3.connect(os.path.join(backup.backup_dir(db), snap))
    try:
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert con.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        (n,) = con.execute("SELECT COUNT(*) FROM t").fetchone()
    finally:
        con.close()
    assert 20000 <= n <= 20000 + len(written)


async def test_archive_contents_modes_and_passphrase(db, tmp_path):
    out = str(tmp_path / "plain.tar.gz")
    await asyncio.to_thread(backup.make_archive, db.path, db.vault.key, out)
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    with tarfile.open(out) as tar:
        members = {m.name: m for m in tar}
        assert set(members) == {"manifest.json", "secret.key", "meshhound.db"}
        assert {m.mode for m in members.values()} == {0o600}
        info = json.load(tar.extractfile("manifest.json"))
        assert tar.extractfile("secret.key").read() == db.vault.key
    assert info["schema"] == len(MIGRATIONS) and len(info["instance"]) == 16 and info["meshhound"]
    enc = str(tmp_path / "b.tar.gz.enc")
    await asyncio.to_thread(backup.make_archive, db.path, db.vault.key, enc, "long passphrase")
    assert (await asyncio.to_thread((tmp_path / "b.tar.gz.enc").read_bytes))[:6] == backup.MAGIC
    for bad in ("", "wrong passphrase"):
        work = tmp_path / f"w{len(bad)}"
        work.mkdir()
        with pytest.raises(backup.BackupError):
            backup.unpack(enc, str(work), bad)
    (tmp_path / "ok").mkdir()
    path, key, info = backup.unpack(enc, str(tmp_path / "ok"), "long passphrase")
    assert key == db.vault.key and backup.check_db(path) == len(MIGRATIONS)


def tar_of(tmp_path, files: dict[str, bytes], name="t.tar.gz") -> str:
    path = str(tmp_path / name)
    with tarfile.open(path, "w:gz") as tar:
        for n, data in files.items():
            ti = tarfile.TarInfo(n)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return path


async def test_unpack_refuses_bad_archives(db, tmp_path):
    good = tmp_path / "good.tar.gz"
    await asyncio.to_thread(backup.make_archive, db.path, db.vault.key, str(good))
    with tarfile.open(good) as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar}
    newer = sqlite3.connect(tmp_path / "newer.db")
    newer.execute(f"PRAGMA user_version={len(MIGRATIONS) + 1}")
    newer.close()
    cases = {
        "unexpected": files | {"../secret.key": b"k" * 32},
        "unexpected ": files | {"/etc/cron.d/x": b"x"},
        "missing": {k: v for k, v in files.items() if k != "secret.key"},
        "damaged": files | {"meshhound.db": b"not a database at all" * 100},
        "newer MeshHound": files | {"manifest.json": json.dumps({"schema": len(MIGRATIONS) + 1}).encode()},
        "newer MeshHound ": files | {"meshhound.db": (tmp_path / "newer.db").read_bytes()},
        "key in the backup is damaged": files | {"secret.key": b"short"},
    }
    for i, (why, content) in enumerate(cases.items()):
        work = tmp_path / f"w{i}"
        work.mkdir()
        with pytest.raises(backup.BackupError, match=why.strip()):
            backup.unpack(tar_of(tmp_path, content, f"{i}.tar.gz"), str(work))
    (tmp_path / "junk").write_bytes(b"\x1f\x8b junk")
    with pytest.raises(backup.BackupError, match="isn't a MeshHound backup"):
        backup.unpack(str(tmp_path / "junk"), str(work))


def admin_post(w, path, **kw):
    return w.call("POST", path, "admin", w.sessions["admin"][1], **kw)


def test_restore_round_trip_on_a_new_machine(tmp_path):
    """A full backup from one install restores on another: monitors come back, sealed secrets open, sessions end."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    with TestClient(create_app(str(a / "meshhound.db"), str(a))) as ca:
        wa = build_world(ca, str(a / "meshhound.db"), plain_users=False)
        admin_post(wa, "/targets/new", data={"kind": "apprise", "name": "Phone", "url": "ntfy://nas.local/alerts"})
        admin_post(wa, "/monitors/new", data={"type": "push", "name": "NAS backup", "interval": "60"})
        r = admin_post(wa, "/settings/backup", data={"passphrase": "long passphrase"})
        assert r.status_code == 200 and r.headers["content-disposition"].endswith('.tar.gz.enc"')
        archive = r.content
        assert not [n for n in os.listdir(a / "backups") if n.startswith(".work-")]  # the temporary copy is gone
    with TestClient(create_app(str(b / "meshhound.db"), str(b))) as cb:
        wb = build_world(cb, str(b / "meshhound.db"), plain_users=False)
        upload = {"file": ("backup.tar.gz.enc", archive)}
        r = admin_post(wb, "/settings/restore", data={"passphrase": "long passphrase"}, files=upload)
        assert "Type%20RESTORE" in r.headers["set-cookie"]
        r = admin_post(wb, "/settings/restore", data={"confirm": "RESTORE", "passphrase": "nope nope"}, files=upload)
        assert "Wrong%20passphrase" in r.headers["set-cookie"]
        assert wb.sql("SELECT COUNT(*) FROM monitors") == [(1,)]
        r = admin_post(
            wb, "/settings/restore", data={"confirm": "RESTORE", "passphrase": "long passphrase"}, files=upload
        )
        assert r.headers["location"] == "/login"
        assert wb.sql("SELECT name FROM monitors ORDER BY id") == [("Backup job",), ("NAS backup",)]
        assert wb.sql("SELECT COUNT(*) FROM sessions") == [(0,)]  # everyone logged out
        assert wb.call("GET", "/settings", "admin").headers["location"] == "/login?next=/settings"
        db = cb.app.state.db
        (cfg,) = wb.sql("SELECT config FROM targets WHERE kind='apprise'")
        assert db.vault.open(json.loads(cfg[0])["url"]) == "ntfy://nas.local/alerts"
        assert (b / "secret.key").read_bytes() == (a / "secret.key").read_bytes()
        (pre,) = [n for n in os.listdir(b / "backups") if n.startswith("pre-restore-")]
        assert stat.S_IMODE(os.stat(b / "backups" / pre).st_mode) == 0o600
        assert cb.app.state.hub._bg  # a new hub is running on the restored data
        assert wb.call("GET", "/healthz").status_code == 200


def test_restore_a_listed_snapshot(tmp_path):
    with TestClient(create_app(str(tmp_path / "m.db"), str(tmp_path))) as c:
        w = build_world(c, str(tmp_path / "m.db"), plain_users=False)
        admin_post(w, "/monitors/new", data={"type": "push", "name": "Added later", "interval": "60"})
        html = w.call("GET", "/settings", "admin").text
        assert html.count("Download full backup") == 1 and w.ids["snap"] in html
        r = admin_post(w, "/settings/backups/{snap}/restore", data={"confirm": "restore"})
        assert "Type%20RESTORE" in r.headers["set-cookie"]
        assert admin_post(w, "/settings/backups/x.db/restore", data={"confirm": "RESTORE"}).status_code == 404
        r = admin_post(w, "/settings/backups/{snap}/restore", data={"confirm": "RESTORE"})
        assert r.headers["location"] == "/login"
        assert w.sql("SELECT name FROM monitors") == [("Backup job",)]
        assert w.sql("SELECT COUNT(*) FROM sessions") == [(0,)]
