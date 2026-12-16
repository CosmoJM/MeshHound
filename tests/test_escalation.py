"""T-303: reminders about critical outages nobody acknowledged, and the on-call list."""

import pytest

from meshhound import db as dbmod
from meshhound.core import Hub
from meshhound.db import DB
from meshhound.monitors import Result
from tests.test_core import FakeRadio, add_monitor, add_target, mon
from tests.test_web import client, csrf, setup_admin  # noqa: F401

MIN = 60


@pytest.fixture
async def h(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    await db.set_setting("batch_seconds", 3600)
    hub = Hub(db, str(tmp_path))
    hub.radio = FakeRadio()
    yield hub
    if hub._flush_task:
        hub._flush_task.cancel()
    await db.close()


async def outbox(h):
    return [(r["target_id"], r["title"], r["body"]) for r in await h.db.all("SELECT * FROM outbox ORDER BY id")]


async def down(h, name="NAS", crit="critical", **kw):
    """A monitor that went down and was alerted; returns (monitor id, when the outage started)."""
    mid = await add_monitor(h.db, name, crit=crit, **kw)
    m = await mon(h.db, mid)
    await h.record(m, Result(True))
    await h.record(m, Result(False, msg="refused"))
    await h.flush_alerts()
    await h.db.execute("DELETE FROM outbox")
    started = (await h.db.one("SELECT started FROM incidents WHERE monitor_id=?", (mid,)))["started"]
    return mid, started


async def test_off_by_default(h):
    await add_target(h.db)
    _, t0 = await down(h)
    assert await h.escalate(t0 + 600 * MIN) == 0


async def test_reminders_are_bounded_and_spaced(h):
    tid = await add_target(h.db)
    await h.db.set_setting("escalation_minutes", 30)
    await h.db.set_setting("escalation_repeats", 2)
    _, t0 = await down(h)
    assert await h.escalate(t0 + 29 * MIN) == 0
    assert await h.escalate(t0 + 31 * MIN) == 1
    assert await h.escalate(t0 + 40 * MIN) == 0  # the second is due at 60
    assert await h.escalate(t0 + 61 * MIN) == 1
    assert await h.escalate(t0 + 200 * MIN) == 0  # at most two
    out = await outbox(h)
    assert [o[0] for o in out] == [tid, tid]
    assert out[0][2] == "MH STILL DOWN 31m: NAS. !ack NAS"
    ev = await h.db.one("SELECT text FROM events WHERE text LIKE 'Reminder%' ORDER BY id DESC")
    assert ev["text"] == "Reminder 2 of 2: NAS still down, sent to mesh_channel"


async def test_only_critical_unacked_down_monitors(h):
    await add_target(h.db)
    await h.db.set_setting("escalation_minutes", 10)
    _, t0 = await down(h, "Printer", crit="normal")
    acked, _ = await down(h, "NAS")
    await h.ack(acked, "jo")
    back, _ = await down(h, "Router")
    await h.record(await mon(h.db, back), Result(True))
    assert await h.escalate(t0 + 30 * MIN) == 0


async def test_muted_and_dependent_monitors_get_no_reminders(h):
    await add_target(h.db)
    await h.db.set_setting("escalation_minutes", 10)
    muted, t0 = await down(h, "NAS")
    await h.mute(muted, 3600, "jo")
    parent, _ = await down(h, "Switch")
    await h.ack(parent, "jo")  # the switch itself is acked, so it's quiet too
    await down(h, "Camera", depends_on=parent)
    assert await h.escalate(t0 + 30 * MIN) == 0


async def test_on_call_list_and_no_repeat(h):
    first = await add_target(h.db, "mesh_dm", {"contact": "aa" * 32})
    second = await add_target(h.db, "apprise", {"url": "json://example.com"})
    await h.db.set_setting("escalation_minutes", 15)
    await h.db.set_setting("escalation_repeats", 3)
    await h.db.set_setting("escalation_repeat", False)
    await h.db.set_setting("escalation_targets", [first, second])
    _, t0 = await down(h)
    assert await h.escalate(t0 + 16 * MIN) == 1
    assert await h.escalate(t0 + 31 * MIN) == 1
    assert await h.escalate(t0 + 46 * MIN) == 0  # third reminder: nobody left on the list
    out = await outbox(h)
    assert [o[0] for o in out] == [first, second]
    assert out[1][1] == "MeshHound: NAS still down"
    assert "Reminder 2 of 3" in out[1][2] and "!ack NAS" in out[1][2]


async def test_after_a_restart_only_the_latest_reminder_goes(h):
    await add_target(h.db)
    await h.db.set_setting("escalation_minutes", 10)
    await h.db.set_setting("escalation_repeats", 5)
    _, t0 = await down(h)
    assert await h.escalate(t0 + 35 * MIN) == 1
    assert (await h.db.one("SELECT escalated FROM incidents"))["escalated"] == 3


async def test_mesh_reminders_leave_room_in_the_hourly_limit(h):
    mesh = await add_target(h.db)
    mail = await add_target(h.db, "apprise", {"url": "json://example.com"})
    await h.db.set_setting("escalation_minutes", 10)
    await h.db.set_setting("mesh_budget_per_hour", 3)
    _, t0 = await down(h)
    for _ in range(2):  # two of the three messages this hour are already waiting
        await h.enqueue(mesh, "other news")
    assert await h.escalate(t0 + 11 * MIN) == 1
    out = await outbox(h)
    assert out[-1][0] == mail
    ev = await h.db.one("SELECT text FROM events WHERE text LIKE '%hourly limit%'")
    assert ev["text"] == "Reminder about NAS not sent over the mesh: hourly limit nearly used"


async def test_upgrade_from_v0_1_1(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        cols = [r["name"] for r in await new.all("PRAGMA table_info(incidents)")]
        assert "escalated" in cols
    finally:
        await new.close()


def test_settings_form(client):  # noqa: F811
    setup_admin(client)
    db = client.app.state.db
    tid = client.portal.call(add_target, db)
    page = client.get("/alerts").text
    assert "Reminders for critical outages" in page
    data = {
        "csrf": csrf(page),
        "batch_seconds": "20",
        "mesh_budget_per_hour": "10",
        "mesh_max_bytes": "130",
        "escalation_minutes": "2",
        "escalation_repeats": "9",
        "escalation_target0": "",
        "escalation_target1": str(tid),
        "escalation_target2": "9999",
    }
    r = client.post("/alerts/settings", data=data, follow_redirects=True)
    assert "Alert settings saved." in r.text
    s = client.portal.call(db.settings)
    assert s["escalation_minutes"] == 5 and s["escalation_repeats"] == 5
    assert s["escalation_targets"] == [tid] and s["escalation_repeat"] is False
    data.update(csrf=csrf(r.text), escalation_minutes="0", escalation_repeat="on")
    client.post("/alerts/settings", data=data)
    s = client.portal.call(db.settings)
    assert s["escalation_minutes"] == 0 and s["escalation_repeat"] is True


def test_import_maps_the_on_call_list_to_the_new_targets(client):  # noqa: F811
    setup_admin(client)
    db = client.app.state.db
    client.portal.call(add_target, db)
    second = client.portal.call(add_target, db, "mesh_dm", {"contact": "bb" * 32})
    client.portal.call(db.set_setting, "escalation_targets", [second, 999])
    y = client.get("/settings/export").content
    client.portal.call(db.execute, "DELETE FROM targets")
    t = csrf(client.get("/settings").text)
    client.post("/settings/import", data={"csrf": t}, files={"file": ("c.yaml", y)})
    dm = client.portal.call(db.one, "SELECT id FROM targets WHERE kind='mesh_dm'")
    assert client.portal.call(db.get_setting, "escalation_targets") == [dm["id"]]
