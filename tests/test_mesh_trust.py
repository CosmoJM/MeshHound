"""Mesh input isn't trusted blindly: forged adverts, replayed or repeated commands, room posts, short allow-lists."""

import asyncio
import json
import time

from meshhound.core import Hub
from tests.fakeradio import fake_key
from tests.test_ack_mute import ask, trusted
from tests.test_core import add_monitor, mon
from tests.test_radio import fake, hub  # noqa: F401
from tests.test_web import client, csrf, setup_admin  # noqa: F401


async def node_row(h, key):
    return await h.db.one("SELECT * FROM mesh_nodes WHERE pubkey=?", (key,))


async def until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not await pred():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


async def test_an_advert_counts_only_once_the_firmware_confirms_it(hub, fake):  # noqa: F811
    key = fake_key("Solar Repeater")
    await fake.push_rx_advert(key, snr=4.0, valid=False)  # forged or replayed: only the RX log sees it
    await asyncio.sleep(0.4)
    assert await node_row(hub, key) is None or (await node_row(hub, key))["last_heard"] is None

    await fake.push_rx_advert(key, snr=4.0)  # a genuine one: RX log, then the firmware's own advert push

    async def heard():
        row = await node_row(hub, key)
        return bool(row and row["last_heard"])

    await until(heard)
    assert (await node_row(hub, key))["snr"] == 4.0  # the confirmed advert's signal is kept


async def test_an_old_or_repeated_command_is_not_run(hub, fake):  # noqa: F811
    key = await trusted(hub, fake)
    mid = await add_monitor(hub.db, "NAS")
    await fake.inject_dm(key, "!mute NAS 7d", sent=time.time() - 30 * 86400)  # a month-old packet, replayed
    await asyncio.sleep(0.4)
    assert (await mon(hub.db, mid))["muted_until"] is None and fake.sent_dms(key) == []
    ev = await hub.db.one("SELECT text FROM events WHERE source='mesh' AND text LIKE '%not run%'")
    assert "old, or replayed" in ev["text"]

    sent = time.time()
    assert await ask(fake, key, "!help", 1)  # answered once
    await fake.inject_dm(key, "!help", sent=sent - 5)  # a different message: answered too
    await fake.wait_for(lambda: len(fake.sent_dms(key)) >= 2)
    await fake.inject_dm(key, "!help", sent=sent - 5)  # the same message again: not answered twice
    await asyncio.sleep(0.4)
    assert len(fake.sent_dms(key)) == 2


async def test_commands_passed_on_by_a_room_server_are_not_run(hub, fake):  # noqa: F811
    room = fake.add_contact("Town Room", type=3).public_key
    mid = await add_monitor(hub.db, "NAS")
    await hub.db.set_setting("mesh_commands", True)
    await hub.db.set_setting("mesh_command_contacts", [room[:12]])  # someone trusted the room by mistake
    await fake.inject_room_msg(room, fake_key("stranger"), "!mute NAS 24h")
    await asyncio.sleep(0.4)
    assert (await mon(hub.db, mid))["muted_until"] is None


def test_the_allow_list_needs_real_keys():
    s = {"mesh_commands": True, "mesh_command_contacts": ["a", "phone a", "a1b2c3d4e5f6"]}
    t = Hub._trusted
    assert t(None, s, "a1b2c3d4e5f6") and t(None, s, "a1b2c3d4e5f6aabb")
    assert not t(None, s, "a1b2c3d4e5f7") and not t(None, s, "")  # "a" trusts nobody, an empty sender neither
    assert not t(None, s, "a1b2c3")  # a sender prefix too short to tell nodes apart


# --- channel targets: never to a public channel by accident, never to whoever owns the slot now ---------------


async def test_alerts_wait_when_the_channel_slot_now_holds_another_channel(hub, fake):  # noqa: F811
    await until(lambda: asyncio.sleep(0, bool(hub.radio.channels)))
    tid = await hub.db.execute(
        "INSERT INTO targets(name, kind, config, created) VALUES(?,?,?,?)",
        ("Alerts", "mesh_channel", json.dumps({"channel_idx": 1, "channel_name": "Alerts"}), time.time()),
    )
    fake.set_channel(1, "#town")  # the slot was reused, in the phone app or after a reset
    await hub.radio.refresh()
    await hub.enqueue(tid, "MH DOWN: nas.home.lan")
    await hub.process_outbox()
    row = await hub.db.one("SELECT status, last_error FROM outbox")
    assert row["status"] == "queued" and "now holds '#town'" in row["last_error"]
    assert fake.sent_to_channel(1) == []


def test_new_channel_targets_prefer_private_and_public_needs_consent(client):  # noqa: F811
    setup_admin(client)
    client.app.state.hub.radio.channels = [
        {"idx": 0, "name": "Public", "open": True},
        {"idx": 1, "name": "Alerts", "open": False},
    ]
    page = client.get("/alerts").text
    assert page.index('<option value="1">1: Alerts') < page.index('<option value="0">0: Public (public')
    data = {"csrf": csrf(page), "kind": "mesh_channel", "name": "Ops", "channel_idx": "0"}
    r = client.post("/targets/new", data=data, follow_redirects=True)
    assert "is a public channel" in r.text
    assert client.portal.call(client.app.state.db.all, "SELECT * FROM targets WHERE name='Ops'") == []
    client.post("/targets/new", data=data | {"public_ok": "on"})
    t = client.portal.call(client.app.state.db.one, "SELECT config FROM targets WHERE name='Ops'")
    assert '"public_ok": true' in t["config"] and '"channel_name": "Public"' in t["config"]


def test_repeater_form_swaps_a_name_for_the_key(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    radio = client.app.state.hub.radio
    contacts = {
        "aa" * 32: {"public_key": "aa" * 32, "adv_name": "Hill", "type": 2},
        "bb" * 32: {"public_key": "bb" * 32, "adv_name": "Twin", "type": 2},
        "cc" * 32: {"public_key": "cc" * 32, "adv_name": "Twin", "type": 2},
    }
    monkeypatch.setattr(radio, "contacts", lambda: contacts)
    t = csrf(client.get("/monitors/new?type=mesh_repeater").text)

    def save(node, password="hello"):
        data = {"csrf": t, "type": "mesh_repeater", "name": f"R {node}", "node": node, "password": password}
        return client.post("/monitors/new", data=data)

    assert "Saved." in save("aaaaaaaa").text  # a short prefix becomes the full key too
    assert "2 nodes are called Twin" in save("Twin").text
    assert "No node called Nobody" in save("Nobody").text
    assert "Saved." in save("Twin", password="").text  # no password: the name may stay
    import re

    def node_of(r):
        mid = r.url.path.rsplit("/", 1)[-1]
        html = client.get(f"/monitors/{mid}/edit").text
        return re.search(r'id="f-mesh_repeater-node" name="node" value="([^"]*)"', html).group(1)

    assert node_of(save("Hill")) == "aa" * 32
