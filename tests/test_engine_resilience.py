"""The engine keeps going after errors: a monitor's loop, an alert batch, migrations, a failed start, /healthz."""

import asyncio
import sqlite3
import time

import pytest

from meshhound import db as dbmod
from meshhound.core import Hub
from meshhound.db import DB, NewerDatabase
from meshhound.monitors import Result
from tests.test_core import FakeRadio, add_monitor, add_target, mon


@pytest.fixture
async def hub(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    await db.set_setting("batch_seconds", 0)
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    h.LOOP_ERROR_WAIT = 0.05
    yield h
    for t in [*h._tasks.values(), *([h._flush_task] if h._flush_task else [])]:
        t.cancel()
    await asyncio.gather(*h._tasks.values(), return_exceptions=True)
    await db.close()


async def until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not await pred():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.02)


async def test_an_error_while_storing_a_result_doesnt_stop_the_monitor(hub, monkeypatch):
    mid = await add_monitor(hub.db, "NAS")
    calls, real = {"n": 0}, hub.record

    async def flaky(m, res):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return await real(m, res)

    async def check(m):
        return Result(True, 1, "ok")

    monkeypatch.setattr(hub, "record", flaky)
    monkeypatch.setattr(hub, "run_check", check)
    hub._start_monitor(await mon(hub.db, mid))
    await until(lambda: asyncio.sleep(0, calls["n"] >= 2))
    assert not hub._tasks[mid].done()
    ev = await hub.db.one("SELECT text FROM events WHERE source='system' AND text LIKE 'monitor%'")
    assert "trying again" in ev["text"] and "OperationalError" not in ev["text"]


async def test_a_failed_alert_batch_is_kept_and_sent_on_the_next_try(hub, monkeypatch):
    mid = await add_monitor(hub.db, "Router")
    await add_target(hub.db)
    m = await mon(hub.db, mid)
    await hub.record(m, Result(True, 1, "ok"))
    real, calls = hub.db.settings, {"n": 0}

    async def locked():
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return await real()

    monkeypatch.setattr(hub.db, "settings", locked)
    await hub.record(m, Result(False, None, "no answer"))

    async def sent():
        return bool(await hub.db.all("SELECT * FROM outbox"))

    await until(sent)
    rows = await hub.db.all("SELECT body FROM outbox")
    assert [r["body"] for r in rows] == ["MH DOWN: Router"]
    assert await hub.db.one("SELECT * FROM events WHERE source='alerts' AND text LIKE 'sending alerts failed%'")


async def test_health_reports_a_monitor_that_isnt_checked(hub, monkeypatch):
    mid = await add_monitor(hub.db, "NAS")
    assert await hub.health() == []
    hub._bg.append(asyncio.create_task(asyncio.sleep(3600), name="outbox"))
    try:
        assert await hub.health() == ["monitor 'NAS' isn't being checked"]
        hub._tasks[mid] = asyncio.create_task(asyncio.sleep(3600))
        hub.loop_tick[mid] = time.monotonic() - 10_000
        assert "hasn't been checked" in (await hub.health())[0]
        hub.loop_tick[mid] = time.monotonic()
        assert await hub.health() == []
        hub._bg[0].cancel()
        await asyncio.sleep(0)
        assert await hub.health() == ["the outbox job has stopped"]
    finally:
        for t in hub._bg:
            t.cancel()
        hub._bg.clear()


async def test_a_migration_that_fails_part_way_leaves_nothing_behind(tmp_path, monkeypatch):
    path = str(tmp_path / "m.db")
    db = DB(path)
    await db.open()
    await db.close()
    n = len(dbmod.MIGRATIONS)
    broken = "CREATE TABLE extra(x); ALTER TABLE extra ADD COLUMN y; INSERT INTO nope VALUES(1);"
    monkeypatch.setattr(dbmod, "MIGRATIONS", [*dbmod.MIGRATIONS, broken])
    db = DB(path)
    with pytest.raises(sqlite3.OperationalError, match="nope"):
        await db.open()
    assert db.conn is None  # closed, so a failed start exits instead of hanging
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == n
    assert con.execute("SELECT name FROM sqlite_master WHERE name='extra'").fetchone() is None
    con.close()

    monkeypatch.setattr(
        dbmod, "MIGRATIONS", [*dbmod.MIGRATIONS[:-1], "CREATE TABLE extra(x); ALTER TABLE extra ADD COLUMN y;"]
    )
    db = DB(path)
    await db.open()  # the fixed step applies cleanly
    assert await db.one("SELECT name FROM sqlite_master WHERE name='extra'")
    await db.close()


async def test_a_database_from_a_newer_version_is_refused(tmp_path):
    path = str(tmp_path / "n.db")
    db = DB(path)
    await db.open()
    await db.close()
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA user_version={len(dbmod.MIGRATIONS) + 3}")
    con.commit()
    con.close()
    db = DB(path)
    with pytest.raises(NewerDatabase, match="newer MeshHound"):
        await db.open()
    assert db.conn is None
