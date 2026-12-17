"""T-203: "last heard" comes from MeshHound's own radio, not from the node's advert clock."""

import json
import time

import pytest
from fastapi.testclient import TestClient

import meshhound.db as dbmod
from meshhound.core import Hub
from meshhound.db import DB
from meshhound.web.app import create_app
from tests.fakeradio import ADV_REPEATER, FakeCompanion
from tests.test_radio import FAST_BACKOFF, until
from tests.test_web import csrf, setup_admin


@pytest.fixture
async def fake():
    f = FakeCompanion(name="Test Base")
    f.add_contact("Phone A")
    # The repeater's clock says it adverted just now. MeshHound has never heard it, so that must not count.
    f.add_contact("Solar Repeater", type=ADV_REPEATER, last_advert=int(time.time()))
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def hub(tmp_path, fake):
    db = DB(str(tmp_path / "h.db"))
    await db.open()
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    h = Hub(db, str(tmp_path))
    h.radio.BACKOFF = FAST_BACKOFF
    await h.apply_radio_settings()
    await until(lambda: h.radio.connected)
    yield h
    await h.stop()
    await db.close()


def key_of(fake, name):
    return next(k for k, c in fake.contacts.items() if c.name == name)


async def check(hub, node="Solar Repeater", max_minutes=60):
    m = {"id": 1, "type": "mesh_node", "interval": 60, "timeout": 10}
    m["config"] = json.dumps({"node": node, "max_minutes": max_minutes})
    return await hub.run_check(m)


async def test_an_advert_is_recorded_with_local_time(hub, fake):
    key = key_of(fake, "Solar Repeater")
    t0 = time.time()
    await fake.push_advert(key)
    await until(lambda: key.lower() in hub.nodes)
    row = await hub.db.one("SELECT * FROM mesh_nodes WHERE pubkey=?", (key.lower(),))
    assert row["name"] == "Solar Repeater" and row["type"] == ADV_REPEATER
    assert t0 <= row["first_heard"] == row["last_heard"] <= time.time()

    hub.nodes[key.lower()]["last_heard"] -= 100  # pretend the first advert was a while ago
    first = row["first_heard"]
    await fake.push_advert(key)
    await until(lambda: hub.nodes[key.lower()]["last_heard"] > first)
    row = await hub.db.one("SELECT * FROM mesh_nodes WHERE pubkey=?", (key.lower(),))
    assert row["first_heard"] == first and row["last_heard"] > first


async def test_a_message_counts_as_heard_with_its_signal(hub, fake):
    key = key_of(fake, "Phone A")
    await fake.inject_dm(key, "hello", snr=4.25)
    await until(lambda: key.lower() in hub.nodes)
    assert hub.nodes[key.lower()]["snr"] == 4.25
    assert hub.nodes[key.lower()]["name"] == "Phone A"


async def test_the_check_ignores_the_nodes_own_advert_time(hub, fake):
    hub.radio.since = time.time() - 3 * 3600  # listening for three hours, never heard it
    r = await check(hub)
    assert not r.ok and r.msg.startswith("not heard yet")

    await fake.push_advert(key_of(fake, "Solar Repeater"))
    await until(lambda: key_of(fake, "Solar Repeater").lower() in hub.nodes)
    r = await check(hub)
    assert r.ok and r.msg == "heard 0 min ago"


async def test_quiet_for_longer_than_the_limit_is_down(hub, fake):
    key = key_of(fake, "Solar Repeater").lower()
    hub.radio.since = time.time() - 5 * 3600
    hub.nodes[key] = {"pubkey": key, "last_heard": time.time() - 2 * 3600}
    r = await check(hub, node=key[:12], max_minutes=90)
    assert not r.ok and r.msg == "last heard 120 min ago"
    r = await check(hub, node=key[:12], max_minutes=180)
    assert r.ok and r.msg == "heard 120 min ago"


async def test_blank_limit_gives_repeaters_13_hours_and_companions_3(hub, fake):
    rep, phone = key_of(fake, "Solar Repeater").lower(), key_of(fake, "Phone A").lower()
    hub.radio.since = time.time() - 24 * 3600
    for key in (rep, phone):
        hub.nodes[key] = {"pubkey": key, "last_heard": time.time() - 11 * 3600}  # inside a 12-hour advert gap
    assert (await check(hub, node=rep[:12], max_minutes="")).ok
    assert not (await check(hub, node=phone[:12], max_minutes="")).ok
    hub.nodes[rep]["last_heard"] = time.time() - 14 * 3600
    assert not (await check(hub, node=rep[:12], max_minutes="")).ok
    hub.nodes[rep]["last_heard"] = time.time() - 11 * 3600
    assert not (await check(hub, node=rep[:12], max_minutes=600)).ok  # a value set by the user wins


async def test_a_fresh_radio_link_gets_time_to_hear_the_node(hub, fake):
    key = key_of(fake, "Solar Repeater").lower()
    hub.nodes[key] = {"pubkey": key, "last_heard": time.time() - 10 * 3600}  # heard before a long outage
    hub.radio.since = time.time() - 5 * 60
    r = await check(hub)
    assert r.ok and "waiting for an advert" in r.msg and r.msg.startswith("last heard 600 min ago")


async def test_radio_down_and_unknown_node(hub, fake):
    assert (await check(hub, node="Nobody")).msg == "that node isn't saved on the radio"
    await fake.power_off()
    await until(lambda: not hub.radio.connected)
    r = await check(hub)
    assert not r.ok and r.msg == "the radio isn't connected"


async def test_heard_nodes_survive_a_restart(tmp_path):
    db = DB(str(tmp_path / "n.db"))
    await db.open()
    h = Hub(db, str(tmp_path))
    await h._on_node_heard({"public_key": "ab" * 32, "name": "Hill", "snr": 3.5, "rssi": -101, "path_len": 2})
    await h._on_node_heard({"public_key": "ab" * 32, "snr": None})  # missing readings keep the last ones
    assert h.nodes["ab" * 32]["snr"] == 3.5
    h2 = Hub(db, str(tmp_path))
    h2.nodes = {r["pubkey"]: r for r in await db.all("SELECT * FROM mesh_nodes")}
    assert h2.nodes["ab" * 32]["name"] == "Hill" and h2.nodes["ab" * 32]["path_len"] == 2
    await db.close()


async def test_upgrade_from_v0_1_1_adds_the_node_table(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
    assert await new.all("SELECT * FROM mesh_nodes") == []
    await new.close()


def test_radio_page_shows_when_each_contact_was_heard(tmp_path, monkeypatch):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as client:
        setup_admin(client)
        hub = client.app.state.hub
        key = "cd" * 32
        monkeypatch.setattr(hub.radio, "contacts", lambda: {key: {"adv_name": "Hill", "type": 2}})
        status = hub.radio.status()
        monkeypatch.setattr(hub.radio, "status", lambda: status | {"state": "connected", "connected": True})
        hub.nodes[key] = {"pubkey": key, "last_heard": time.time() - 120, "snr": 6.5, "rssi": -98, "path_len": 1}
        page = client.get("/radio").text
        assert "Last heard" in page and "<td>2m ago</td>" in page
        assert "SNR 6.5 dB · RSSI -98 · 1 hop" in page
        assert csrf(page)
