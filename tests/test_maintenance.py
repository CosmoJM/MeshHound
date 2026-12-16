"""T-302a: maintenance windows: when they are on, what they cover, and alerts held until they end."""

import datetime as dt
import time
import zoneinfo

import pytest

from meshhound import db as dbmod
from meshhound import maintenance as mw
from meshhound.db import DB
from meshhound.monitors import Result
from tests.test_core import add_monitor, add_target, hub, mon  # noqa: F401
from tests.test_web import client, csrf, setup_admin  # noqa: F401

NY = zoneinfo.ZoneInfo("America/New_York")


def at(y, mo, d, h, mi, tz=NY):
    return dt.datetime(y, mo, d, h, mi, tzinfo=tz).timestamp()


def weekly(days, start, end):
    return {"starts": None, "days": days, "start_time": start, "end_time": end}


def test_one_off_window():
    w = {"starts": 1000.0, "ends": 2000.0}
    assert not mw.is_active(w, 999) and mw.is_active(w, 1000) and not mw.is_active(w, 2000)
    assert mw.is_over(w, 2000) and not mw.is_over(w, 1999)
    assert mw.describe(w) == "once"


def test_weekly_window_in_the_alert_time_zone():
    w = weekly("sun", "02:00", "03:00")  # 2026-12-20 is a Sunday
    assert mw.is_active(w, at(2026, 12, 20, 2, 30), NY)
    assert not mw.is_active(w, at(2026, 12, 20, 3, 0), NY)
    assert not mw.is_active(w, at(2026, 12, 21, 2, 30), NY)
    assert not mw.is_active(w, at(2026, 12, 20, 2, 30), zoneinfo.ZoneInfo("Europe/London"))
    assert mw.describe(w) == "Sun, 02:00 to 03:00"


def test_window_past_midnight_belongs_to_the_day_it_starts():
    w = weekly("fri", "23:00", "01:00")  # 2026-12-18 is a Friday
    assert mw.is_active(w, at(2026, 12, 18, 23, 30), NY)
    assert mw.is_active(w, at(2026, 12, 19, 0, 30), NY)  # Saturday morning, still Friday's window
    assert not mw.is_active(w, at(2026, 12, 19, 23, 30), NY)
    assert not mw.is_active(w, at(2026, 12, 18, 0, 30), NY)  # Friday morning is Thursday's part
    assert mw.describe(w) == "Fri, 23:00 to 01:00 next day"


def test_whole_days_and_names():
    assert mw.is_active(weekly("sat,sun", "00:00", "00:00"), at(2026, 12, 19, 15, 0), NY)
    assert mw.describe(weekly("mon,tue,wed,thu,fri", "09:00", "10:00")) == "weekdays, 09:00 to 10:00"
    assert mw.describe(weekly(",".join(mw.DAYS), "09:00", "10:00")).startswith("every day")
    assert not mw.is_active(weekly("", "09:00", "10:00"), time.time())


def test_hhmm():
    assert mw.parse_hhmm("23:59") == 23 * 60 + 59
    for bad in ("24:00", "9:00", "09:60", "", "0900"):
        with pytest.raises(ValueError):
            mw.parse_hhmm(bad)


def test_what_a_window_covers():
    m = {"id": 3, "tags": "lan, Backup"}
    assert mw.covers({"monitor_id": 3}, m) and not mw.covers({"monitor_id": 4}, m)
    assert mw.covers({"tag": "backup"}, m) and not mw.covers({"tag": "wan"}, m)
    assert mw.covers({}, m)


# --- alerts held during a window --------------------------------------------------------------------------


async def window(hub, minutes=60, **kw):  # noqa: F811
    now = time.time()
    await hub.db.execute(
        "INSERT INTO maintenance(name, starts, ends, monitor_id, tag, created) VALUES(?,?,?,?,?,?)",
        (kw.get("name", "Router update"), now - 60, now + minutes * 60, kw.get("monitor_id"), kw.get("tag", ""), now),
    )
    await hub.reload_maintenance()


async def sent(hub):  # noqa: F811
    await hub.flush_alerts()
    return [r["body"] for r in await hub.db.all("SELECT body FROM outbox ORDER BY id")]


async def test_no_alert_during_a_window_and_one_after_it_if_still_down(hub):  # noqa: F811
    await add_target(hub.db)
    mid = await add_monitor(hub.db, "Router")
    m = await mon(hub.db, mid)
    await hub.record(m, Result(True))
    await window(hub, monitor_id=mid)
    await hub.record(m, Result(False, msg="refused"))
    assert await sent(hub) == []
    ev = await hub.db.one("SELECT text FROM events WHERE text LIKE 'Router:%' ORDER BY id DESC")
    assert "maintenance 'Router update', no alert" in ev["text"]
    assert hub.maintenance_for(m) == "Router update"
    await hub.db.execute("UPDATE maintenance SET ends=?", (time.time() - 1,))
    await hub.reload_maintenance()
    await hub.record(m, Result(False, msg="refused"))
    out = await sent(hub)
    assert len(out) == 1 and "Router" in out[0] and "DOWN" in out[0]
    await hub.record(m, Result(False, msg="refused"))
    assert len(await sent(hub)) == 1  # alerted once, not on every check


async def test_down_and_back_within_a_window_sends_nothing(hub):  # noqa: F811
    await add_target(hub.db)
    mid = await add_monitor(hub.db, "NAS")
    m = await mon(hub.db, mid)
    await hub.record(m, Result(True))
    await window(hub)  # every monitor
    await hub.record(m, Result(False, msg="x"))
    await hub.record(m, Result(True))
    await hub.db.execute("DELETE FROM maintenance")
    await hub.reload_maintenance()
    await hub.record(m, Result(True))
    assert await sent(hub) == []


async def test_tag_windows_cover_only_tagged_monitors(hub):  # noqa: F811
    await add_target(hub.db)
    a, b = await add_monitor(hub.db, "Backup A"), await add_monitor(hub.db, "Printer")
    await hub.db.execute("UPDATE monitors SET tags='backup' WHERE id=?", (a,))
    await window(hub, tag="backup")
    for mid in (a, b):
        m = await mon(hub.db, mid)
        await hub.record(m, Result(True))
        await hub.record(m, Result(False, msg="x"))
    out = await sent(hub)
    assert len(out) == 1 and "Printer" in out[0] and "Backup A" not in out[0]
    dash = {m["name"]: m["maintenance"] for m in await hub.dashboard()}
    assert dash == {"Backup A": "Router update", "Printer": None}


async def test_upgrade_keeps_what_was_already_alerted(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:6])
    old = DB(path)
    await old.open()
    mid = await add_monitor(old, "Router")
    await old.execute("INSERT INTO monitor_state(monitor_id, status) VALUES(?, 'down')", (mid,))
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
    assert (await new.one("SELECT alerted FROM monitor_state"))["alerted"] == "down"
    await new.close()


async def test_upgrade_from_v0_1_1(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    assert await new.all("SELECT * FROM maintenance") == []
    await new.close()


# --- the page ------------------------------------------------------------------------------------------------


def add(c, **data):
    h = csrf(c.get("/maintenance").text)
    return c.post("/maintenance/new", data={"csrf": h, **data}, follow_redirects=True)


def rows(c):
    return c.portal.call(c.app.state.db.all, "SELECT * FROM maintenance ORDER BY id")


def test_add_end_and_delete_windows(client):  # noqa: F811
    setup_admin(client)
    assert "No maintenance windows" in client.get("/maintenance").text
    soon = dt.datetime.now().replace(second=0, microsecond=0) - dt.timedelta(minutes=5)
    r = add(client, name="Router update", kind="once", starts=soon.strftime("%Y-%m-%dT%H:%M"), minutes="90")
    assert "Added Router update" in r.text
    r = add(client, name="Backups", kind="weekly", day_sun="on", day_wed="on", start_time="23:30", end_time="00:30")
    w1, w2 = rows(client)
    assert w1["ends"] - w1["starts"] == 90 * 60 and abs(w1["starts"] - soon.timestamp()) < 1
    assert (w2["days"], w2["start_time"], w2["end_time"]) == ("wed,sun", "23:30", "00:30")
    page = client.get("/maintenance").text
    assert "Wed, Sun, 23:30 to 00:30 next day" in page and "every monitor" in page and ">now<" in page
    assert 'class="banner maint"' not in client.get("/").text  # no monitors yet
    h = csrf(page)
    client.post(f"/maintenance/{w1['id']}/end", data={"csrf": h})
    assert rows(client)[0]["ends"] <= time.time()
    client.post(f"/maintenance/{w2['id']}/delete", data={"csrf": h})
    assert len(rows(client)) == 1
    assert client.post("/maintenance/999/delete", data={"csrf": h}).status_code == 404


def test_form_mistakes(client):  # noqa: F811
    setup_admin(client)
    assert "Give the window a name" in add(client, name="", kind="once", starts="2026-12-20T02:00").text
    assert "Pick when the window starts" in add(client, name="x", kind="once", starts="").text
    assert "Pick at least one day" in add(client, name="x", kind="weekly", start_time="02:00", end_time="03:00").text
    assert "HH:MM" in add(client, name="x", kind="weekly", day_mon="on", start_time="2am", end_time="03:00").text
    assert "no longer exists" in add(client, name="x", kind="once", starts="2026-12-20T02:00", scope="monitor:99").text
    assert rows(client) == []


def test_dashboard_shows_monitors_in_maintenance(client):  # noqa: F811
    setup_admin(client)
    h = csrf(client.get("/monitors/new?type=push").text)
    client.post("/monitors/new", data={"csrf": h, "type": "push", "name": "Nightly backup", "tags": "backup"})
    soon = (dt.datetime.now() - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")
    add(client, name="Disk swap", kind="once", starts=soon, scope="tag:backup")
    page = client.get("/").text
    assert 'class="banner maint"' in page and "Disk swap" in page
    status = client.get("/api/status").json()
    assert status["monitors"][0]["maintenance"] == "Disk swap"
    assert "tag <span" in client.get("/maintenance").text
