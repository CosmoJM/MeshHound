"""Mesh input isn't trusted blindly: forged adverts, replayed or repeated commands, room posts, short allow-lists."""

import asyncio
import time

from meshhound.core import Hub
from tests.fakeradio import fake_key
from tests.test_ack_mute import ask, trusted
from tests.test_core import add_monitor, mon
from tests.test_radio import fake, hub  # noqa: F401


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
