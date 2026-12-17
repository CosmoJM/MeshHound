"""Bluetooth direct over USB (Bumble), against a fake adapter and a fake BLE companion radio (T-219)."""

import os
import stat

import pytest

pytest.importorskip("bumble")

from meshhound.radio import bumble_cx
from meshhound.radio.bumble_cx import BumbleConnection
from meshhound.radio.manager import RadioManager, valid_bumble_transport
from tests.fakebumble import RADIO_ADDRESS, FakeBumble
from tests.fakeradio import CMD_DEVICE_QUERY, RESP_DEVICE_INFO, FakeCompanion
from tests.test_radio import FAST_BACKOFF, until

pytestmark = pytest.mark.timeout(60)


@pytest.fixture
async def companion():
    f = FakeCompanion(name="Bumble Base")
    f.add_contact("Phone A")
    f.set_channel(1, "Alerts")
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def ble(companion, monkeypatch):
    fb = FakeBumble(companion)
    await fb.start()
    monkeypatch.setattr(bumble_cx, "open_transport", fb.open_transport)
    yield fb
    await fb.stop()


@pytest.fixture
async def radio(ble, tmp_path):
    inbox, states = [], []

    async def on_message(m):
        inbox.append(m)

    async def on_status(state, detail):
        states.append((state, detail))

    r = RadioManager(on_message=on_message, on_status=on_status)
    r.BACKOFF = FAST_BACKOFF
    r.inbox, r.states = inbox, states
    await r.configure({"type": "bumble", "transport": "usb:0", "data_dir": str(tmp_path)})
    yield r
    await r.stop()


class Reader:
    def __init__(self):
        self.frames = []

    async def handle_rx(self, data):
        self.frames.append(bytes(data))


@pytest.mark.parametrize(
    "spec,ok",
    [
        ("usb:0", True),
        ("usb:0CF3:3004", True),
        ("usb:04b4:f901#2", True),
        ("usb:04b4:f901/00E04C239987", True),
        ("usb:0B05:17CB!", True),
        ("serial:/dev/ttyUSB0", True),
        ("serial:/dev/ttyAMA0,1000000", True),
        ("serial:/dev/../etc/shadow", False),
        ("tcp-client:192.168.1.10:1234", False),
        ("usb:0 extra", False),
        ("usb:0\n", False),
        ("", False),
    ],
)
def test_transport_monikers(spec, ok):
    assert valid_bumble_transport(spec) is ok


async def test_full_stack_over_fake_bluetooth(radio, ble, companion):
    await until(lambda: radio.connected)
    assert radio.self_info.get("name") == "Bumble Base"
    assert len(ble.transports) == 1 and ble.transports[0].spec == "usb:0"
    ok, info = await radio.send_channel(1, "MH DOWN: NAS")
    assert ok, info
    await until(lambda: companion.sent_to_channel(1) == ["MH DOWN: NAS"])
    key = next(k for k, c in companion.contacts.items() if c.name == "Phone A")
    await companion.inject_dm(key, "!status")
    await until(lambda: radio.inbox)
    assert radio.inbox[0]["kind"] == "dm" and radio.inbox[0]["text"] == "!status"


async def test_reconnects_after_the_radio_drops_and_keeps_the_adapter(radio, ble):
    await until(lambda: radio.connected)
    await ble.drop()
    await until(lambda: not radio.connected)
    await until(lambda: radio.connected)
    assert len(ble.transports) == 1  # same adapter, no reopen


async def test_stop_releases_the_adapter(radio, ble):
    await until(lambda: radio.connected)
    await radio.stop()
    assert ble.transports and not ble.open_adapters
    assert radio.state == "off"


async def test_switching_radio_type_releases_the_adapter(radio, ble, tmp_path):
    await until(lambda: radio.connected)
    await radio.configure({"type": "none"})
    assert not ble.open_adapters


async def test_missing_adapter_is_a_clear_error(ble, tmp_path):
    ble.open_error = OSError("no such device")
    cx = BumbleConnection("usb:0CF3:3004", keystore=str(tmp_path / "k.json"))
    with pytest.raises(ConnectionError, match=r"no Bluetooth adapter at usb:0CF3:3004"):
        await cx.connect()
    assert cx.device is None and cx._transport is None
    ble.open_error = None
    cx.set_reader(Reader())
    assert await cx.connect() == RADIO_ADDRESS
    await cx.close()
    assert not ble.open_adapters


async def test_power_on_failure_releases_the_adapter(ble, tmp_path, monkeypatch):
    async def broken(self):
        raise RuntimeError("controller did not answer")

    monkeypatch.setattr(bumble_cx.Device, "power_on", broken)
    cx = BumbleConnection("usb:0", keystore=str(tmp_path / "k.json"))
    with pytest.raises(RuntimeError):
        await cx.connect()
    assert len(ble.transports) == 1 and not ble.open_adapters
    assert cx.device is None


async def test_no_radio_in_range_stops_scanning(companion, tmp_path, monkeypatch):
    fb = FakeBumble(companion)
    await fb.start(advertise=False)
    monkeypatch.setattr(bumble_cx, "open_transport", fb.open_transport)
    monkeypatch.setattr(BumbleConnection, "SCAN_TIMEOUT", 0.5)
    cx = BumbleConnection("usb:0", keystore=str(tmp_path / "k.json"))
    try:
        assert await cx.connect() is None
        assert not cx.device.is_scanning
        assert not cx.device.listeners("advertisement")
        assert len(fb.open_adapters) == 1  # kept for the next scan
    finally:
        await cx.close()
        await fb.stop()
    assert not fb.open_adapters


async def test_failed_setup_releases_the_adapter(ble, tmp_path, monkeypatch):
    async def no_services(self, uuids=()):
        return []

    monkeypatch.setattr(bumble_cx.Peer, "discover_services", no_services)
    cx = BumbleConnection("usb:0", keystore=str(tmp_path / "k.json"))
    with pytest.raises(RuntimeError, match="companion firmware"):
        await cx.connect()
    assert cx.conn is None and cx.device is None
    assert not ble.open_adapters


async def test_close_is_safe_twice_and_when_the_adapter_errors(ble, tmp_path):
    ble.close_error = OSError("device gone")
    cx = BumbleConnection("usb:0", keystore=str(tmp_path / "k.json"))
    cx.set_reader(Reader())
    assert await cx.connect() == RADIO_ADDRESS
    await cx.close()
    await cx.close()
    assert cx.device is None and cx._transport is None and cx.conn is None
    assert ble.transports[0].closed


async def test_send_and_notify(ble, tmp_path):
    cx = BumbleConnection("usb:0", keystore=str(tmp_path / "k.json"))
    reader = Reader()
    cx.set_reader(reader)
    assert await cx.connect() == RADIO_ADDRESS
    try:
        assert cx.is_usable
        frame = bytes([CMD_DEVICE_QUERY, 3])
        assert await cx.send(frame)
        await until(lambda: reader.frames)
        assert ble.writes == [frame]
        assert reader.frames[0][0] == RESP_DEVICE_INFO
    finally:
        await cx.close()


async def test_lost_link_is_reported(ble, tmp_path):
    reasons = []

    async def on_lost(reason):
        reasons.append(reason)

    cx = BumbleConnection("usb:0", keystore=str(tmp_path / "k.json"))
    cx.set_reader(Reader())
    cx.set_disconnect_callback(on_lost)
    assert await cx.connect() == RADIO_ADDRESS
    try:
        await ble.drop()
        await until(lambda: reasons)
        assert reasons[0].startswith("ble_disconnected:")
        assert not cx.is_usable
        assert await cx.send(b"x") is False
    finally:
        await cx.close()


async def test_bond_store_folder_is_private(ble, tmp_path):
    folder = tmp_path / "data" / "nested"
    cx = BumbleConnection("usb:0", keystore=str(folder / "bumble-keys.json"))
    cx.set_reader(Reader())
    assert await cx.connect() == RADIO_ADDRESS
    await cx.close()
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700


async def test_bond_store_in_working_folder(ble, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cx = BumbleConnection("usb:0", keystore="bumble-keys.json")  # no folder part
    cx.set_reader(Reader())
    assert await cx.connect() == RADIO_ADDRESS
    await cx.close()


async def test_manager_refuses_an_odd_transport(tmp_path):
    states = []

    async def on_status(state, detail):
        states.append((state, detail))

    r = RadioManager(on_status=on_status)
    r.BACKOFF = FAST_BACKOFF
    await r.configure({"type": "bumble", "transport": "tcp-client:192.168.1.10:9", "data_dir": str(tmp_path)})
    try:
        await until(lambda: any(s == "waiting" for s, _ in states))
        assert "not a Bluetooth adapter" in r.last_error
    finally:
        await r.stop()
