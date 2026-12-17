"""RadioManager against the fake companion radio (tests/fakeradio.py), over real TCP on localhost."""

import asyncio
import json
import time

import pytest

from meshhound.core import Hub
from meshhound.db import DB
from meshhound.radio.manager import RadioManager
from tests.fakeradio import ADV_REPEATER, FakeCompanion

FAST_BACKOFF = (0.05, 0.1, 0.2)


async def until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


@pytest.fixture
async def fake():
    f = FakeCompanion(name="Test Base")
    f.add_contact("Phone A")
    f.add_contact("Solar Repeater", type=ADV_REPEATER)
    f.set_channel(1, "Alerts")
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def radio(fake):
    inbox: list[dict] = []
    states: list[str] = []

    async def on_message(m):
        inbox.append(m)

    async def on_status(state, detail):
        states.append(state)

    r = RadioManager(on_message=on_message, on_status=on_status)
    r.BACKOFF = FAST_BACKOFF
    r.inbox, r.states = inbox, states
    await r.configure({"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    await until(lambda: r.connected)
    yield r
    await r.stop()


async def test_connect_reads_self_info_contacts_and_channels(radio, fake):
    st = radio.status()
    assert st["state"] == "connected" and st["name"] == "Test Base"
    assert st["freq"] == 910.525 and st["bw"] == 62.5 and st["sf"] == 7
    assert st["battery_mv"] == 4012
    assert st["contacts"] == 2
    assert {c["name"] for c in st["channels"]} == {"Public", "Alerts"}
    assert radio.contact_by_prefix(next(iter(fake.contacts))[:12])["adv_name"] in ("Phone A", "Solar Repeater")
    assert "connected" in radio.states


async def test_channel_send_and_receive(radio, fake):
    ok, info = await radio.send_channel(1, "MH DOWN: Router")
    assert (ok, info) == (True, "sent")
    assert fake.sent_to_channel(1) == ["MH DOWN: Router"]

    await fake.inject_channel_msg(1, "anyone home?", sender="Phone A", snr=5.5)
    await until(lambda: radio.inbox)
    m = radio.inbox[0]
    assert m["kind"] == "chan" and m["channel_idx"] == 1
    assert m["sender"] == "Phone A" and m["text"] == "anyone home?" and m["snr"] == 5.5


async def test_dm_receive_names_the_contact(radio, fake):
    key = next(k for k, c in fake.contacts.items() if c.name == "Phone A")
    await fake.inject_dm(key, "!status")
    await until(lambda: radio.inbox)
    m = radio.inbox[0]
    assert m["kind"] == "dm" and m["peer"] == key[:12] and m["sender"] == "Phone A" and m["text"] == "!status"


async def test_dm_acked(radio, fake):
    key = next(k for k, c in fake.contacts.items() if c.name == "Phone A")
    ok, info = await radio.send_dm(key[:12], "hello")
    assert (ok, info) == (True, "acked")
    assert len(fake.sent_dms(key)) == 1


async def test_dm_not_acked_retries_then_gives_up(radio, fake):
    fake.set_ack(False)
    key = next(k for k, c in fake.contacts.items() if c.name == "Phone A")
    ok, info = await radio.send_dm(key, "hello?")
    assert (ok, info) == (False, "no reply: the message may not have arrived")
    sent = fake.sent_dms(key)
    assert [s.attempt for s in sent] == [0, 1, 2]  # three attempts, then the library gives up
    assert fake.contacts[key].out_path_len == -1  # path reset to flood before the last attempt


async def test_dm_to_unknown_contact(radio):
    assert await radio.send_dm("abcdef123456", "x") == (False, "that contact isn't saved on the radio")


async def test_set_channel_writes_the_radio(radio, fake):
    ok, _ = await radio.set_channel(2, "MeshHound", bytes(range(16)))
    assert ok and fake.channels[2] == ("MeshHound", bytes(range(16)))
    assert {"idx": 2, "name": "MeshHound", "open": False} in radio.channels


async def test_link_drop_reconnects_with_backoff(radio, fake):
    assert fake.connections == 1
    await fake.power_off()  # radio stays off for a moment
    await until(lambda: not radio.connected)
    await until(lambda: radio.state == "waiting")
    assert radio.last_error
    await asyncio.sleep(0.3)  # a few refused attempts
    assert not radio.connected
    await fake.power_on()
    await until(lambda: radio.connected, timeout=5)
    assert fake.connections >= 2
    assert radio.states.count("connected") == 2
    ok, _ = await radio.send_channel(1, "after reconnect")
    assert ok and fake.sent_to_channel(1) == ["after reconnect"]


async def test_send_while_down_is_refused_not_raised(radio, fake):
    await fake.power_off()
    await until(lambda: not radio.connected)
    assert await radio.send_channel(1, "x") == (False, "the radio isn't connected")
    assert await radio.send_dm("abcdef123456", "x") == (False, "the radio isn't connected")


# --- outbox + radio: messages queued while the link is down are delivered after it comes back ----------------
@pytest.fixture
async def hub(tmp_path, fake):
    db = DB(str(tmp_path / "r.db"))
    await db.open()
    await db.set_setting("batch_seconds", 3600)
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    h = Hub(db, str(tmp_path))
    h.radio.BACKOFF = FAST_BACKOFF
    await h.apply_radio_settings()
    await until(lambda: h.radio.connected)
    yield h
    await h.stop()
    await db.close()


async def test_outbox_holds_mesh_messages_until_the_radio_is_back(hub, fake):
    db = hub.db
    tid = await db.execute(
        "INSERT INTO targets(name, kind, config, created) VALUES(?,?,?,?)",
        ("Family", "mesh_channel", json.dumps({"channel_idx": 1}), time.time()),
    )
    await fake.power_off()
    await until(lambda: not hub.radio.connected)

    await hub.enqueue(tid, "MH DOWN: Internet")
    await hub.process_outbox()
    row = await db.one("SELECT * FROM outbox")
    assert row["status"] == "queued" and row["last_error"] == "the radio isn't connected"
    assert fake.sent_to_channel(1) == []

    hub._outbox_wake.clear()  # enqueue set it; wait for the one the reconnect sets
    await fake.power_on()
    await until(lambda: hub._outbox_wake.is_set())
    await hub.process_outbox()  # the reconnect makes waiting rows due again
    row = await db.one("SELECT * FROM outbox")
    assert row["status"] == "sent", row["last_error"]
    assert fake.sent_to_channel(1) == ["MH DOWN: Internet"]
    tx = await db.one("SELECT * FROM mesh_messages WHERE direction='out'")
    assert tx["text"] == "MH DOWN: Internet" and tx["status"] == "sent"


async def test_inbound_messages_are_stored(hub, fake):
    await fake.inject_channel_msg(1, "hi there", sender="Phone A")
    await until(lambda: fake.commands.count(10) >= 2)
    for _ in range(50):
        row = await hub.db.one("SELECT * FROM mesh_messages WHERE direction='in'")
        if row:
            break
        await asyncio.sleep(0.02)
    assert row["kind"] == "chan" and row["sender"] == "Phone A" and row["text"] == "hi there"


async def test_status_command_over_dm(hub, fake):
    key = next(k for k, c in fake.contacts.items() if c.name == "Phone A")
    await hub.db.set_setting("mesh_commands", True)
    await hub.db.set_setting("mesh_command_contacts", [key[:12]])
    await hub.db.execute(
        "INSERT INTO monitors(name, type, created) VALUES('Router', 'ping', ?)",
        (time.time(),),
    )
    await fake.inject_dm(key, "!status")
    await fake.wait_for(lambda: fake.sent_dms(key))
    assert fake.sent_dms(key)[0].text.startswith("MH: ")
