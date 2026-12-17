"""Radio connection types (T-402): serial discovery, plain-words errors, removing a Bluetooth pairing, and a TCP
radio whose Wi-Fi drops (a half-open link) being noticed and reconnected."""

import asyncio
import errno
import json
import os
import time

import pytest
import serial

from meshhound.core import Hub
from meshhound.db import DB
from meshhound.radio import links
from meshhound.radio.manager import RadioManager
from tests.fakeradio import FakeCompanion

BYID = "usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0"


async def until(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while True:
        got = pred()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


def usb_dev(sysfs, tty, usb_dir, iface, vid, pid, product, nested):
    """A sysfs tree like the kernel's: /sys/class/tty/<tty>/device -> the interface (ttyACM) or a dir below it."""
    dev = sysfs / "devices" / usb_dir
    (dev / iface).mkdir(parents=True)
    for name, val in (("idVendor", vid), ("idProduct", pid), ("product", product)):
        (dev / name).write_text(val + "\n")
    target = dev / iface / tty if nested else dev / iface
    target.mkdir(exist_ok=True)
    (sysfs / "class/tty" / tty).mkdir(parents=True)
    os.symlink(target, sysfs / "class/tty" / tty / "device")


@pytest.fixture
def devtree(tmp_path):
    dev, sysfs = tmp_path / "dev", tmp_path / "sys"
    (dev / "serial/by-id").mkdir(parents=True)
    for tty in ("ttyUSB0", "ttyACM0"):
        (dev / tty).touch()
    os.symlink("../../ttyUSB0", dev / "serial/by-id" / BYID)
    usb_dev(sysfs, "ttyUSB0", "1-1", "1-1:1.0", "10c4", "ea60", "CP2102 USB to UART Bridge Controller", True)
    usb_dev(sysfs, "ttyACM0", "1-2", "1-2:1.0", "239a", "8029", "WisCore RAK4631 Board", False)
    return str(dev), str(sysfs / "class/tty")


def test_serial_scan_labels_chips_and_prefers_by_id(devtree):
    ports = links.scan_serial(*devtree)
    assert [p["device"] for p in ports] == ["ttyUSB0", "ttyACM0"]  # the stable name first
    usb, acm = ports
    assert usb["path"].endswith("/serial/by-id/" + BYID)
    assert usb["label"] == "CP210x · CP2102 USB to UART Bridge Controller · 10c4:ea60 · on ttyUSB0"
    assert acm["path"].endswith("/ttyACM0")
    assert acm["label"].startswith("nRF52 native USB · WisCore RAK4631 Board · 239a:8029")
    assert acm["label"].endswith("no stable name")

    dev = devtree[0]
    assert links.stable_path(f"{dev}/ttyUSB0", ports) == f"{dev}/ttyUSB0"  # only /dev/ttyUSBn names are swapped
    fixed = [{**p, "path": p["path"].replace(dev, "/dev")} for p in ports]
    assert links.stable_path("/dev/ttyUSB0", fixed) == f"/dev/serial/by-id/{BYID}"
    assert links.stable_path("/dev/ttyACM0", fixed) == "/dev/ttyACM0"
    assert f"use /dev/serial/by-id/{BYID}" in links.port_hint("/dev/ttyUSB0", fixed)
    assert "can change after a reboot" in links.port_hint("/dev/ttyACM0", fixed)
    assert links.port_hint(f"/dev/serial/by-id/{BYID}", fixed) == ""


@pytest.mark.parametrize(
    ("vid", "pid", "chip"),
    [
        ("1a86", "7523", "CH340"),
        ("1A86", "55D4", "CH9102"),
        ("0403", "6015", "FTDI"),
        ("303a", "1001", "ESP32-S3 native USB"),
        ("dead", "beef", ""),
    ],
)
def test_chip_names(vid, pid, chip):
    assert links.chip_name(vid, pid) == chip


def test_serial_errors_in_plain_words(tmp_path, monkeypatch):
    monkeypatch.setattr(links, "DOCKER_MARK", str(tmp_path / "no-docker"))
    cfg = {"serial_port": "/dev/ttyUSB0"}
    denied = serial.SerialException(errno.EACCES, "could not open port /dev/ttyUSB0: [Errno 13] Permission denied")
    hint, text = links.explain("serial", cfg, denied)
    assert hint == "permission"
    assert f"runs as user '{links._who()}'" in text and "sudo usermod -aG" in text
    assert "systemctl restart meshhound" in text and "Traceback" not in text

    (tmp_path / "docker").touch()
    monkeypatch.setattr(links, "DOCKER_MARK", str(tmp_path / "docker"))
    _, text = links.explain("serial", cfg, PermissionError(errno.EACCES, "Permission denied"))
    assert "devices:" in text and "group_add:" in text and "docker compose up -d" in text

    busy = serial.SerialException(errno.EBUSY, "could not open port /dev/ttyUSB0: [Errno 16] Device or resource busy")
    assert links.explain("serial", cfg, busy)[0] == "busy"
    gone = serial.SerialException(errno.ENOENT, "could not open port /dev/ttyUSB0: [Errno 2] No such file or directory")
    hint, text = links.explain("serial", cfg, gone)
    assert hint == "missing" and "unplugged" in text
    hint, text = links.explain("serial", cfg, ConnectionError("radio did not answer"))
    assert hint == "no_answer" and "companion firmware" in text and "Error" not in text
    hint, text = links.explain("tcp", {}, OSError(113, "No route to host"))
    assert hint == "" and text.startswith("Can't reach the radio: no route to that address")


def test_bluetooth_errors_in_plain_words():
    hint, text = links.explain("bumble", {}, Exception("ProtocolError(smp/CONFIRM_VALUE_FAILED [0x4])"))
    assert hint == "wrong_pin" and "refused the Bluetooth PIN" in text and "Protocol" not in text
    hint, text = links.explain("bumble", {}, ConnectionError("Failed to connect to device"))
    assert hint == "not_found" and "phone app" in text
    hint, text = links.explain("ble", {}, ConnectionError("link lost"))
    assert hint == "" and text == links.LINK_LOST_TEXT


@pytest.mark.parametrize(
    "message",
    [
        "org.bluez.Error.AuthenticationFailed",
        "BLE pairing failed: org.bluez.Error.AuthenticationFailed: Authentication Failed",
        "Insufficient Authentication",
        "HCI_PIN_OR_KEY_MISSING_ERROR",
    ],
)
def test_stale_bond_errors(message):
    assert links.classify("ble", Exception(message)) == "stale_bond"
    assert links.classify("bumble", RuntimeError(message)) == "stale_bond"
    assert links.classify("serial", Exception(message)) == ""
    assert "may have forgotten this pairing" in links.explain("ble", {}, Exception(message))[1]


class FakeProc:
    def __init__(self, out: bytes, rc: int = 0):
        self.out, self.returncode = out, rc

    async def communicate(self):
        return self.out, b""


@pytest.fixture
def bluetoothctl(monkeypatch):
    calls = []
    out = {"text": b"[CHG] Controller 00:1A:7D:DA:71:13 Discovering: no\nDevice has been removed\n"}

    async def fake_exec(*args, **kw):
        calls.append((args, kw))
        return FakeProc(out["text"])

    monkeypatch.setattr(links.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(links.asyncio, "create_subprocess_exec", fake_exec)
    return calls, out


async def test_remove_bluez_bond_runs_bluetoothctl_without_a_shell(bluetoothctl):
    calls, out = bluetoothctl
    ok, msg = await links.remove_bluez_bond("aa:bb:cc:dd:ee:ff")
    assert ok and "Removed the pairing with AA:BB:CC:DD:EE:FF" in msg
    assert calls[0][0] == ("/usr/bin/bluetoothctl", "remove", "AA:BB:CC:DD:EE:FF")
    assert "shell" not in calls[0][1]

    out["text"] = b"Device AA:BB:CC:DD:EE:FF not available\n"
    assert (await links.remove_bluez_bond("AA:BB:CC:DD:EE:FF"))[0]
    out["text"] = b"Failed to remove device: org.bluez.Error.NotReady\n"
    ok, msg = await links.remove_bluez_bond("AA:BB:CC:DD:EE:FF")
    assert not ok and "notready" in msg

    for bad in ("", "AA:BB:CC:DD:EE", "AA:BB:CC:DD:EE:FF; reboot", "-h"):
        assert not (await links.remove_bluez_bond(bad))[0]
    assert len(calls) == 3


def test_remove_bumble_keys(tmp_path):
    path = tmp_path / "bumble-keys.json"
    assert links.remove_bumble_keys(str(path), "")[0]  # nothing saved yet
    keys = {"meshhound": {"AA:BB:CC:DD:EE:FF/P": {"ltk": {}}, "11:22:33:44:55:66/P": {"ltk": {}}}}
    path.write_text(json.dumps(keys))
    ok, msg = links.remove_bumble_keys(str(path), "aa:bb:cc:dd:ee:ff")
    assert ok and "Removed 1" in msg
    assert json.loads(path.read_text()) == {"meshhound": {"11:22:33:44:55:66/P": {"ltk": {}}}}
    assert links.remove_bumble_keys(str(path), "")[0]
    assert json.loads(path.read_text()) == {"meshhound": {}}
    assert oct(path.stat().st_mode & 0o777) == "0o600"


async def test_remove_pairing_forgets_then_reconnects(monkeypatch):
    r = RadioManager()
    r.cfg = {"type": "ble", "address": "", "pin": "123456"}
    assert not (await r.remove_pairing())[0]  # no address known yet
    r.address = "AA:BB:CC:DD:EE:FF"  # learned while connected
    seen, configured = [], []

    async def remove(addr):
        seen.append(addr)
        return True, "removed"

    async def configure(cfg):
        configured.append(cfg)

    monkeypatch.setattr(links, "remove_bluez_bond", remove)
    monkeypatch.setattr(r, "configure", configure)
    assert await r.remove_pairing() == (True, "removed")
    assert seen == ["AA:BB:CC:DD:EE:FF"] and configured == [{"type": "ble", "address": "", "pin": "123456"}]
    r.cfg = {"type": "tcp", "host": "192.168.1.50"}
    assert not (await r.remove_pairing())[0]


async def test_unplugged_serial_radio_waits_with_a_plain_reason(tmp_path):
    r = RadioManager()
    r.BACKOFF = (30,)
    try:
        await r.configure({"type": "serial", "serial_port": str(tmp_path / "ttyUSB7"), "baud": 115200})
        await until(lambda: r.state == "waiting")
        st = r.status()
        assert st["hint"] == "missing" and "isn't there" in st["error"]
        assert st["attempt"] == 1 and 25 <= st["retry_in"] <= 30
    finally:
        await r.stop()


# --- a Wi-Fi radio that drops off: the link stays open, nothing comes back ------------------------------------
@pytest.fixture
async def fake():
    f = FakeCompanion(name="Wifi Base")
    f.set_channel(1, "Alerts")
    await f.start()
    yield f
    await f.stop()


async def test_bluetooth_link_dropping_right_after_connect_hints_at_a_stale_pairing(fake, monkeypatch):
    from meshcore import TCPConnection

    r = RadioManager()
    r.BACKOFF = (0.05,)
    monkeypatch.setattr(r, "_make_connection", lambda: TCPConnection("127.0.0.1", fake.port))  # stands in for BLE
    try:
        await r.configure({"type": "ble", "address": ""})
        for n in (1, 2):
            await until(lambda n=n: r.connected and fake.connections == n)
            await fake.drop()
        await fake.power_off()
        await until(lambda: r.state == "waiting" and r.hint == "stale_bond")
        assert "drops the link right after connecting" in r.last_error
        assert "may have forgotten this pairing" in r.last_error
    finally:
        await r.stop()


async def test_half_open_tcp_link_is_noticed_and_queued_alerts_go_out_once(tmp_path, fake):
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    hub = Hub(db, str(tmp_path))
    try:
        await db.set_setting("batch_seconds", 3600)
        await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
        tid = await db.execute(
            "INSERT INTO targets(name, kind, config, created) VALUES(?,?,?,?)",
            ("Family", "mesh_channel", json.dumps({"channel_idx": 1}), time.time()),
        )
        r = hub.radio
        r.BACKOFF, r.LINK_IDLE, r.PROBE_TIMEOUT = (0.1, 0.2, 0.4), 0.3, 0.3
        await hub.start()
        await until(lambda: r.connected)

        fake.silent = True  # the radio's Wi-Fi is gone: no reset, no close, just nothing
        await until(lambda: not r.connected, timeout=5)

        async def logged():  # the hub writes the event a moment after the state changes
            return await db.one("SELECT text FROM events WHERE source='radio' AND text LIKE 'waiting%'") is not None

        await until(logged, timeout=5)
        ev = await db.one("SELECT text FROM events WHERE source='radio' AND text LIKE 'waiting%'")
        assert "the radio stopped answering" in ev["text"]
        await hub.enqueue(tid, "MH DOWN: NAS")
        await until(lambda: r.attempt >= 2, timeout=10)  # retries while the radio still says nothing
        assert fake.sent_to_channel(1) == []

        fake.silent = False  # back on the network
        await until(lambda: r.connected, timeout=10)
        assert r.attempt == 0 and r.status()["retry_in"] is None

        async def sent():
            row = await db.one("SELECT status FROM outbox")
            return row["status"] == "sent"

        await until(sent)
        await asyncio.sleep(0.5)
        assert fake.sent_to_channel(1) == ["MH DOWN: NAS"]  # once, not again after the reconnect
        assert len(await db.all("SELECT * FROM mesh_messages WHERE direction='out'")) == 1
    finally:
        await hub.stop()
        await db.close()


# --- the Radio page ----------------------------------------------------------------------------------------------
def test_radio_page_shows_retry_and_remove_pairing_and_saves_the_stable_port(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from meshhound.web import wizard
    from meshhound.web.app import create_app
    from tests.test_web import csrf, setup_admin

    byid = f"/dev/serial/by-id/{BYID}"

    async def ports():
        return [{"path": byid, "device": "ttyUSB0", "label": "CP210x · 10c4:ea60 · on ttyUSB0"}]

    monkeypatch.setattr(wizard, "serial_ports", ports)
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        radio = c.app.state.hub.radio
        radio.cfg, radio.state, radio.attempt = {"type": "ble"}, "waiting", 3
        radio.hint, radio.last_error, radio.retry_at = "stale_bond", links.STALE_BOND_TEXT, time.time() + 40
        page = c.get("/radio").text
        assert "Reconnecting in 40 s (attempt 3)" in page or "Reconnecting in 39 s (attempt 3)" in page
        assert "may have forgotten this pairing" in page and 'action="/radio/unpair"' in page
        assert "123456" in page and "CP210x · 10c4:ea60" in page

        radio.cfg = {"type": "tcp"}  # nothing to unpair: a plain message, no error page
        r = c.post("/radio/unpair", data={"csrf": csrf(page)})
        assert r.status_code == 200 and "Only a Bluetooth radio" in r.text

        r = c.post("/radio/settings", data={"csrf": csrf(page), "type": "serial", "serial_port": "/dev/ttyUSB0"})
        assert f"Saved as {byid}" in r.text
        page = c.get("/radio").text
        assert f'value="{byid}"' in page and "can change after a reboot" not in page
