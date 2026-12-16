"""T-201: hourly summaries of check results, separate retention for raw results, uptime over 24 h to 90 days."""

import time

import pytest
from fastapi.testclient import TestClient

from meshhound import db as dbmod
from meshhound.core import Hub
from meshhound.db import DB
from meshhound.monitors import Result
from meshhound.web.app import create_app
from tests.test_core import FakeRadio, add_monitor, mon
from tests.test_web import csrf, setup_admin

HOUR = 3600


@pytest.fixture
async def hub(tmp_path):
    db = DB(str(tmp_path / "h.db"))
    await db.open()
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    yield h
    await db.close()


async def add_result(db, mid, ts, ok, ms=10.0):
    await db.execute("INSERT INTO results(monitor_id, ts, ok, ms, msg) VALUES(?,?,?,?,'')", (mid, ts, ok, ms))


async def test_upgrade_from_v0_1_1_backfills_the_hourly_summaries(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])  # the v0.1.1 schema
    old = DB(path)
    await old.open()
    mid = await add_monitor(old, "NAS")
    h0 = int(time.time() // HOUR) * HOUR - 5 * HOUR
    for i, (ok, ms) in enumerate([(1, 10.0), (1, 30.0), (0, None)]):
        await old.execute("INSERT INTO results(monitor_id, ts, ok, ms, msg) VALUES(?,?,?,?,'')", (mid, h0 + i, ok, ms))
    await add_result(old, mid, h0 + HOUR + 5, 1, 50.0)
    await old.close()

    monkeypatch.undo()
    new = DB(path)
    await new.open()
    assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
    rows = await new.all("SELECT hour, checks, ok, ms_sum, ms_n FROM results_hourly ORDER BY hour")
    assert rows == [
        {"hour": h0, "checks": 3, "ok": 2, "ms_sum": 40.0, "ms_n": 2},
        {"hour": h0 + HOUR, "checks": 1, "ok": 1, "ms_sum": 50.0, "ms_n": 1},
    ]
    assert await new.get_setting("raw_retention_days") == 7
    await new.close()


async def test_each_check_updates_its_hour(hub):
    mid = await add_monitor(hub.db, "Router")
    m = await mon(hub.db, mid)
    for res in (Result(True, 4.0, "ok"), Result(False, None, "timeout"), Result(True, 8.0, "ok")):
        await hub.record(m, res)
    (row,) = await hub.db.all("SELECT hour, checks, ok, ms_sum, ms_n FROM results_hourly")
    assert row == {"hour": int(time.time() // HOUR) * HOUR, "checks": 3, "ok": 2, "ms_sum": 12.0, "ms_n": 2}
    (dash,) = await hub.dashboard()
    assert (dash["uptime24"], dash["avg_ms"]) == (66.67, 6)


async def test_uptime_spans_and_pruning(hub):
    db = hub.db
    a = await add_monitor(db, "A")
    b = await add_monitor(db, "B")
    now = int(time.time() // HOUR) * HOUR
    # A: up all of the last day, down for a whole hour 3 days ago, up 60 days ago; B has no data at all
    rows = [(a, now - h * HOUR, 60, 60) for h in range(24)] + [
        (a, now - 72 * HOUR, 60, 0),
        (a, now - 60 * 86400, 60, 60),
    ]
    for mid, hour, checks, ok in rows:
        await db.execute(
            "INSERT INTO results_hourly(monitor_id, hour, checks, ok, ms_sum, ms_n) VALUES(?,?,?,?,?,?)",
            (mid, hour, checks, ok, checks * 20.0, checks),
        )
    up = {days: (await hub.uptime(days * 86400, a))[a][0] for days in (1, 7, 90)}
    assert up == {1: 100.0, 7: 96.0, 90: 96.15}
    assert b not in await hub.uptime(90 * 86400)

    await add_result(db, a, time.time() - 8 * 86400, 1)
    await add_result(db, a, time.time() - 6 * 86400, 1)
    await db.prune(30, 7)
    assert len(await db.all("SELECT * FROM results")) == 1  # raw: 7 days
    hours = [r["hour"] for r in await db.all("SELECT hour FROM results_hourly")]
    assert now - 60 * 86400 not in hours and now - 72 * HOUR in hours  # summaries: 30 days
    await db.prune(5, 7)  # raw never outlives the rest of the history
    assert await db.all("SELECT * FROM results") == []


def test_settings_and_monitor_page(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        t = csrf(c.get("/settings").text)
        c.post("/settings/general", data={"csrf": t, "retention_days": "30", "raw_retention_days": "60"})
        s = c.get("/settings").text
        assert 'name="retention_days" value="30"' in s and 'name="raw_retention_days" value="30"' in s
        r = c.post("/settings/general", data={"csrf": t, "retention_days": "x"})
        assert "enter a number of days" in r.text

        t = csrf(c.get("/monitors/new?type=tcp").text)
        data = {"csrf": t, "type": "tcp", "name": "NAS", "host": "nas.local", "port": "445", "interval": "60"}
        c.post("/monitors/new", data=data)
        page = c.get("/monitors/1").text
        for label in ("24 hours", "7 days", "30 days", "90 days"):
            assert f"Uptime, {label}" in page
