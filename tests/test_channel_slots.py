"""T-207: read every channel slot the radio has, not just 0-7."""

import re

import pytest

from meshhound.radio.manager import RadioManager
from tests.fakeradio import CMD_DEVICE_QUERY, FakeCompanion
from tests.test_radio import FAST_BACKOFF, until
from tests.test_web import client, csrf, setup_admin  # noqa: F401


async def connect(fake: FakeCompanion) -> RadioManager:
    async def nothing(*_a):
        return None

    r = RadioManager(on_message=nothing, on_status=nothing)
    r.BACKOFF = FAST_BACKOFF
    await r.configure({"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    await until(lambda: r.connected)
    return r


@pytest.mark.parametrize("slots", [8, 16, 40])
async def test_reads_every_slot_the_device_reports(slots):
    fake = FakeCompanion(name="Big Base", max_channels=slots)
    fake.set_channel(1, "Alerts")
    fake.set_channel(slots - 1, "Last slot")
    await fake.start()
    r = await connect(fake)
    try:
        st = r.status()
        assert st["max_channels"] == slots
        assert {"idx": slots - 1, "name": "Last slot", "open": False} in st["channels"]
        assert {c["name"] for c in st["channels"]} == {"Public", "Alerts", "Last slot"}
        assert st["model"] == "Fake Board" and st["firmware"] == "v1.10.0"
    finally:
        await r.stop()
        await fake.stop()


async def test_old_firmware_without_device_info_falls_back_to_8():
    fake = FakeCompanion(name="Old Base", max_channels=8)
    fake.refuse_commands.add(CMD_DEVICE_QUERY)
    fake.set_channel(7, "Slot seven")
    await fake.start()
    r = await connect(fake)
    try:
        assert r.max_channels == 8
        assert {"idx": 7, "name": "Slot seven", "open": False} in r.channels
        assert r.status()["model"] is None
    finally:
        await r.stop()
        await fake.stop()


async def test_a_silly_count_is_ignored():
    fake = FakeCompanion(name="Odd Base", max_channels=200)
    await fake.start()
    r = await connect(fake)
    try:
        assert r.max_channels == 8
    finally:
        await r.stop()
        await fake.stop()


def connected(client, monkeypatch, max_channels, channels):  # noqa: F811
    radio = client.app.state.hub.radio
    monkeypatch.setattr(radio, "max_channels", max_channels)
    monkeypatch.setattr(radio, "channels", channels)
    status = radio.status

    def st():
        return {**status(), "connected": True, "state": "connected"}

    monkeypatch.setattr(radio, "status", st)
    return radio


def test_create_form_offers_only_free_slots_up_to_the_device_limit(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    connected(client, monkeypatch, 16, [{"idx": 0, "name": "Public"}, {"idx": 3, "name": "Family"}])
    html = client.get("/radio").text
    slot_select = re.search(r'<select id="f-idx" name="idx">(.*?)</select>', html).group(1)
    offered = [int(x) for x in re.findall(r"<option>(\d+)</option>", slot_select)]
    assert offered == [i for i in range(1, 16) if i != 3]


def test_full_radio_says_so(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    connected(client, monkeypatch, 4, [{"idx": i, "name": f"C{i}"} for i in range(4)])
    html = client.get("/radio").text
    assert "All 4 channel slots on this radio are in use" in html
    assert 'id="f-idx"' not in html


def test_create_checks_slot_range_and_free(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    radio = connected(client, monkeypatch, 16, [{"idx": 0, "name": "Public"}, {"idx": 3, "name": "Family"}])
    calls = []

    async def set_channel(idx, name, secret):
        calls.append(idx)
        return True, ""

    monkeypatch.setattr(radio, "set_channel", set_channel)
    t = csrf(client.get("/radio").text)
    r = client.post("/radio/channel", data={"csrf": t, "idx": "12", "name": "Alerts"})
    assert "created" in r.text and calls == [12]
    r = client.post("/radio/channel", data={"csrf": t, "idx": "16", "name": "Alerts"})
    assert "Pick a slot 1-15" in r.text
    r = client.post("/radio/channel", data={"csrf": t, "idx": "3", "name": "Alerts"})
    assert "Slot 3 already holds a channel" in r.text
    assert calls == [12]
