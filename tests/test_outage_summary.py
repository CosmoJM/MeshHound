"""T-204: when the internet comes back, one outage summary per regular target instead of every held notification."""

import time

import pytest
from fastapi.testclient import TestClient

from meshhound.core import Hub, outage_text
from meshhound.db import DB
from meshhound.web.app import create_app
from tests.test_core import FakeRadio, add_monitor, add_target
from tests.test_web import csrf, setup_admin

H = 3600


@pytest.fixture
async def hub(tmp_path):
    db = DB(str(tmp_path / "o.db"))
    await db.open()
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    yield h
    await db.close()


async def incident(db, mid, started, ended=None):
    await db.execute("INSERT INTO incidents(monitor_id, started, ended) VALUES(?,?,?)", (mid, started, ended))


async def outage(hub, now):
    """Internet down from 2h13m ago until now; NAS down for 40 minutes and Camera still down during it."""
    db = hub.db
    inet = await add_monitor(db, "Internet", "internet")
    nas = await add_monitor(db, "NAS")
    cam = await add_monitor(db, "Camera", crit="critical")
    old = await add_monitor(db, "Printer")
    await incident(db, old, now - 5 * H)  # down before the outage: not part of it
    await incident(db, inet, now - 2 * H - 13 * 60, now)
    await incident(db, nas, now - 2 * H, now - 2 * H + 40 * 60)
    await incident(db, cam, now - H)
    return inet


async def held(hub, tid, body, created):
    oid = await hub.enqueue(tid, body, title="MeshHound: 1 down", status="held")
    await hub.db.execute("UPDATE outbox SET created=? WHERE id=?", (created, oid))
    return oid


def test_outage_text():
    start = time.mktime((2026, 12, 1, 14, 2, 0, 0, 0, -1))
    items = [
        {"name": "NAS", "started": start + 600, "ended": start + 3000},
        {"name": "Camera", "started": start + 3600, "ended": None},
    ]
    title, body = outage_text(start, start + 2 * H + 13 * 60, items)
    assert title == "Internet was down 2h13m"
    assert body.splitlines() == [
        "Internet was down 2h13m, from 14:02 to 16:15.",
        "During it:",
        "- NAS: down 40m, back up",
        "- Camera: still down (for 73m)",
    ]
    assert outage_text(start, start + 120, [])[1].endswith("Nothing else went down during it.")
    many = [{"name": f"M{i}", "started": start, "ended": None} for i in range(25)]
    assert outage_text(start, start + 120, many, limit=20)[1].splitlines()[-1] == "…and 5 more (see the event log)"


async def test_held_notifications_become_one_summary_per_target(hub):
    now = time.time()
    await outage(hub, now)
    a = await add_target(hub.db, "apprise", {"url": "json://example.com"})
    b = await add_target(hub.db, "apprise", {"url": "json://nas.local"}, crit="critical")
    for i in range(3):
        await held(hub, a, f"DOWN  thing {i}", now - H + i)
    await held(hub, b, "DOWN  Camera", now - H)

    await hub.release_held()
    rows = await hub.db.all("SELECT target_id, status, title, body FROM outbox ORDER BY id")
    assert [r["status"] for r in rows[:4]] == ["summarized"] * 4
    summaries = {r["target_id"]: r for r in rows[4:]}
    assert len(rows) == 6 and {r["status"] for r in summaries.values()} == {"queued"}
    assert summaries[a]["title"] == "MeshHound: Internet was down 2h13m"
    assert "- NAS: down 40m, back up" in summaries[a]["body"] and "Camera: still down" in summaries[a]["body"]
    assert "Printer" not in summaries[a]["body"]
    assert "NAS" not in summaries[b]["body"]  # this target only wants critical alerts
    log = await hub.db.one("SELECT text FROM events WHERE text LIKE 'internet back%'")
    assert log["text"] == "internet back: sent an outage summary in place of 4 held notification(s)"

    await hub.release_held()  # nothing held any more: nothing new
    assert len(await hub.db.all("SELECT id FROM outbox")) == 6


async def test_summary_off_releases_each_held_notification(hub):
    now = time.time()
    await outage(hub, now)
    await hub.db.set_setting("outage_summary", False)
    a = await add_target(hub.db, "apprise", {"url": "json://example.com"})
    await held(hub, a, "DOWN  NAS", now - H)
    await hub.release_held()
    rows = await hub.db.all("SELECT status, body FROM outbox")
    assert rows == [{"status": "queued", "body": "DOWN  NAS"}]


async def test_disabled_target_gets_no_summary(hub):
    now = time.time()
    await outage(hub, now)
    a = await add_target(hub.db, "apprise", {"url": "json://example.com"})
    await held(hub, a, "DOWN  NAS", now - H)
    await hub.db.execute("UPDATE targets SET enabled=0 WHERE id=?", (a,))
    await hub.release_held()
    assert [r["status"] for r in await hub.db.all("SELECT status FROM outbox")] == ["summarized"]


async def test_two_callers_send_one_summary(hub):
    import asyncio

    now = time.time()
    await outage(hub, now)
    a = await add_target(hub.db, "apprise", {"url": "json://example.com"})
    await held(hub, a, "DOWN  NAS", now - H)
    await asyncio.gather(hub.release_held(), hub.release_held())
    assert len(await hub.db.all("SELECT id FROM outbox WHERE status='queued'")) == 1


async def test_outage_start_falls_back_to_the_first_held_alert(hub):
    a = await add_target(hub.db, "apprise", {"url": "json://example.com"})
    now = time.time()
    await held(hub, a, "DOWN  NAS", now - 600)  # no internet incident recorded (monitor deleted, say)
    await hub.release_held()
    body = (await hub.db.one("SELECT body FROM outbox WHERE status='queued'"))["body"]
    assert body.startswith("Internet was down 10m,")


def test_setting_is_on_by_default_and_can_be_turned_off(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        page = c.get("/alerts").text
        assert 'name="outage_summary" checked' in page
        form = {"csrf": csrf(page), "batch_seconds": "20", "mesh_budget_per_hour": "10", "mesh_max_bytes": "130"}
        r = c.post("/alerts/settings", data=form)
        assert "Alert settings saved." in r.text
        assert 'name="outage_summary" checked' not in c.get("/alerts").text


async def test_internet_back_goes_over_the_mesh_but_not_twice_to_apprise(hub):
    from meshhound.core import Change

    inet = await add_monitor(hub.db, "Internet", "internet")
    mesh = await add_target(hub.db)
    app = await add_target(hub.db, "apprise", {"url": "json://example.com"})
    hub._pending.append(Change(inet, "Internet", "down", "up", "ok", "normal", True, duration=600))
    await hub.flush_alerts()
    rows = await hub.db.all("SELECT target_id, body FROM outbox")
    assert [r["target_id"] for r in rows] == [mesh]

    await hub.db.set_setting("outage_summary", False)
    hub._pending.append(Change(inet, "Internet", "down", "up", "ok", "normal", True, duration=600))
    await hub.flush_alerts()
    assert app in [r["target_id"] for r in await hub.db.all("SELECT target_id FROM outbox")]
