"""T-302b: acknowledging an outage, muting a monitor, and the !ack / !mute / !help mesh commands."""

import asyncio
import time

import pytest

from meshhound import db as dbmod
from meshhound.core import Hub, parse_span
from meshhound.db import DB
from meshhound.monitors import Result
from tests.test_core import FakeRadio, add_monitor, add_target, mon
from tests.test_radio import fake, hub  # noqa: F401
from tests.test_web import client, csrf, setup_admin  # noqa: F401


@pytest.fixture
async def core_hub(tmp_path):
    """The hub with the stand-in radio from test_core (alerts flushed by hand)."""
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    await db.set_setting("batch_seconds", 3600)
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    yield h
    if h._flush_task:
        h._flush_task.cancel()
    await db.close()


async def sent(h):
    await h.flush_alerts()
    return [r["body"] for r in await h.db.all("SELECT body FROM outbox ORDER BY id")]


def test_parse_span():
    assert parse_span("30m") == 1800 and parse_span("1h") == 3600 and parse_span("2d") == 172800
    assert parse_span("4") == 4 * 3600 and parse_span(" 2H ") == 7200
    assert parse_span("soon") is None and parse_span("1w") is None and parse_span("") is None


async def test_ack_marks_the_open_outage_only(core_hub):
    h = core_hub
    mid = await add_monitor(h.db, "Router")
    assert not await h.ack(mid, "jo")  # not down
    m = await mon(h.db, mid)
    await h.record(m, Result(False, msg="refused"))
    assert await h.ack(mid, "jo")
    inc = await h.db.one("SELECT * FROM incidents WHERE monitor_id=?", (mid,))
    assert inc["acked_by"] == "jo" and inc["acked"] > 0
    ev = await h.db.one("SELECT text FROM events WHERE text LIKE '%acknowledged%'")
    assert ev["text"] == "jo acknowledged Router being down"


async def test_mute_holds_alerts_and_sends_one_after_if_still_changed(core_hub):
    h = core_hub
    await add_target(h.db)
    mid = await add_monitor(h.db, "NAS")
    await h.record(await mon(h.db, mid), Result(True))
    await h.flush_alerts()
    before = len(await sent(h))
    await h.mute(mid, 3600, "jo")
    m = await mon(h.db, mid)
    assert h.maintenance_for(m) == "muted"
    await h.record(m, Result(False, msg="refused"))
    assert len(await sent(h)) == before
    await h.mute(mid, 0, "jo")
    m = await mon(h.db, mid)
    assert m["muted_until"] is None and h.maintenance_for(m) is None
    await h.record(m, Result(False, msg="refused"))
    out = await sent(h)
    assert len(out) == before + 1 and "DOWN: NAS" in out[-1]
    texts = [r["text"] for r in await h.db.all("SELECT text FROM events WHERE source='monitor'")]
    assert "jo muted NAS for 1 h" in texts and "jo unmuted NAS" in texts


async def test_mute_is_capped_at_a_week(core_hub):
    mid = await add_monitor(core_hub.db, "NAS")
    await core_hub.mute(mid, 10**9, "jo")
    m = await mon(core_hub.db, mid)
    assert m["muted_until"] <= time.time() + 7 * 86400 + 1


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
        assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
        cols = [r["name"] for r in await new.all("PRAGMA table_info(incidents)")]
        assert "acked" in cols and "acked_by" in cols
        cols = [r["name"] for r in await new.all("PRAGMA table_info(monitors)")]
        assert "muted_until" in cols
    finally:
        await new.close()


# --- mesh commands -------------------------------------------------------------------------------------------


async def trusted(h, f, name="Phone A"):
    key = next(k for k, c in f.contacts.items() if c.name == name)
    await h.db.set_setting("mesh_commands", True)
    await h.db.set_setting("mesh_command_contacts", [key[:12]] if name == "Phone A" else [])
    return key


async def ask(f, key, text, n):
    await f.inject_dm(key, text)
    await f.wait_for(lambda: len(f.sent_dms(key)) >= n)
    return f.sent_dms(key)[n - 1].text


async def test_help_ack_mute_unmute_over_dm(hub, fake):  # noqa: F811
    key = await trusted(hub, fake)
    mid = await add_monitor(hub.db, "Router")
    await add_monitor(hub.db, "NAS backup")
    assert (await ask(fake, key, "!help", 1)).startswith("MH: !status, !ack")
    assert await ask(fake, key, "!ack router", 2) == "MH: Router isn't down"
    await hub.record(await mon(hub.db, mid), Result(False, msg="refused"))
    assert await ask(fake, key, "!ack Router", 3) == "MH: acked Router"
    inc = await hub.db.one("SELECT acked_by FROM incidents")
    assert inc["acked_by"].endswith("(mesh)")
    assert await ask(fake, key, "!mute nas 30m", 4) == "MH: muted NAS backup for 30 min"
    assert await ask(fake, key, "!mute nas", 5) == "MH: muted NAS backup for 1 h"
    assert await ask(fake, key, "!unmute NAS", 6) == "MH: unmuted NAS backup"
    assert await ask(fake, key, "!ack printer", 7) == "MH: no monitor called printer"
    assert await ask(fake, key, "!ack", 8) == "MH: which one? !ack <name>"


async def test_ambiguous_prefix_is_not_guessed(hub, fake):  # noqa: F811
    key = await trusted(hub, fake)
    await add_monitor(hub.db, "NAS one")
    await add_monitor(hub.db, "NAS two")
    assert await ask(fake, key, "!mute NAS 1h", 1) == "MH: no monitor called NAS"
    assert all(r["muted_until"] is None for r in await hub.db.all("SELECT muted_until FROM monitors"))


async def test_commands_ignored_from_others_and_on_channels(hub, fake):  # noqa: F811
    key = next(k for k, c in fake.contacts.items() if c.name == "Phone A")
    mid = await add_monitor(hub.db, "Router")
    await hub.db.set_setting("mesh_commands", True)
    await hub.db.set_setting("mesh_command_contacts", ["ffffffffffff"])
    await fake.inject_dm(key, "!mute Router 1h")
    await fake.inject_channel_msg(1, "!mute Router 1h", sender="Phone A")
    await asyncio.sleep(0.3)
    assert fake.sent_dms(key) == []
    assert (await mon(hub.db, mid))["muted_until"] is None


async def test_commands_off_by_default(hub, fake):  # noqa: F811
    key = next(k for k, c in fake.contacts.items() if c.name == "Phone A")
    await fake.inject_dm(key, "!help")
    await asyncio.sleep(0.3)
    assert fake.sent_dms(key) == []


# --- the page ------------------------------------------------------------------------------------------------


def test_ack_and_mute_from_the_monitor_page(client):  # noqa: F811
    setup_admin(client)
    db, h = client.app.state.db, client.app.state.hub
    mid = client.portal.call(add_monitor, db, "Router")
    m = client.portal.call(mon, db, mid)
    client.portal.call(h.record, m, Result(False, msg="refused"))
    page = client.get(f"/monitors/{mid}").text
    assert "Acknowledge" in page and "Mute" in page
    r = client.post(f"/monitors/{mid}/ack", data={"csrf": csrf(page)}, follow_redirects=True)
    assert "Acknowledged by admin" in r.text and ">Acknowledge<" not in r.text
    r = client.post(f"/monitors/{mid}/mute", data={"csrf": csrf(r.text), "hours": "4"}, follow_redirects=True)
    assert "Muted until" in r.text and "Unmute" in r.text
    assert "muted" in client.get("/").text
    r = client.post(f"/monitors/{mid}/mute", data={"csrf": csrf(r.text), "hours": "999"}, follow_redirects=True)
    assert "Mute for 1 to 168 hours." in r.text
    r = client.post(f"/monitors/{mid}/unmute", data={"csrf": csrf(r.text)}, follow_redirects=True)
    assert "Muted until" not in r.text


def test_span_text():
    from meshhound.core import span_text

    assert span_text(1800) == "30 min" and span_text(3600) == "1 h" and span_text(4 * 3600) == "4 h"
    assert span_text(7 * 86400) == "7 d" and span_text(5) == "1 min"
