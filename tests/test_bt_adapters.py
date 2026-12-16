"""USB Bluetooth adapters for the direct path (T-408): the table, identification from /sys, and the plain messages.

There is no USB here: a fake /sys/bus/usb/devices tree stands in for it.
"""

import logging
import re
from pathlib import Path

import pytest

from meshhound.__main__ import main
from meshhound.radio import adapters

ROOT = Path(__file__).resolve().parent.parent
ALL_IDS = [i for a in adapters.ADAPTERS for i in a.ids]


def plug(root: Path, busid: str, usb_id: str, driver: str = "btusb", bt: bool = True, product: str = "") -> None:
    """One USB device in a fake /sys tree, with its first interface (Bluetooth, unless bt is False)."""
    dev = root / busid
    dev.mkdir(parents=True)
    vid, pid = usb_id.split(":")
    (dev / "idVendor").write_text(vid + "\n")
    (dev / "idProduct").write_text(pid + "\n")
    if product:
        (dev / "product").write_text(product + "\n")
    intf = root / f"{busid}:1.0"
    intf.mkdir()
    (intf / "bInterfaceClass").write_text("e0\n" if bt else "08\n")
    (intf / "bInterfaceSubClass").write_text("01\n")
    if driver:
        target = root.parent / "drivers" / driver
        target.mkdir(parents=True, exist_ok=True)
        (intf / "driver").symlink_to(target)


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    root = tmp_path / "sys" / "devices"
    root.mkdir(parents=True)
    monkeypatch.setattr(adapters, "SYS_USB", str(root))
    return root


@pytest.fixture
def no_firmware(tmp_path, monkeypatch):
    """Point Bumble's firmware folders at empty ones."""
    for env in ("BUMBLE_RTK_FIRMWARE_DIR", "BUMBLE_INTEL_FIRMWARE_DIR"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.setattr(adapters, "_LINUX", {"rtk": str(tmp_path / "rtl_bt"), "intel": str(tmp_path / "intel")})
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_ids_are_unique_and_well_formed():
    assert len(ALL_IDS) == len(set(ALL_IDS))
    assert all(re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", i) for i in ALL_IDS)
    for i in ("0cf3:3004", "0a12:0001", "0bda:8771", "0a5c:21e8", "8087:0029", "8087:0032"):
        assert i in ALL_IDS


def test_hardware_doc_lists_every_id():
    doc = (ROOT / "docs" / "HARDWARE.md").read_text()
    for i in ALL_IDS:
        assert f"`{i}`" in doc, i


def test_udev_rule_covers_every_id_for_the_group_only():
    rules = adapters.udev_rules().splitlines()
    assert len(rules) == len(ALL_IDS)
    for i, line in zip(ALL_IDS, rules, strict=True):
        assert f'ATTR{{idVendor}}=="{i[:4]}", ATTR{{idProduct}}=="{i[5:]}"' in line
        assert line.endswith('GROUP="meshhound", MODE="0660"')
    assert "-m meshhound.radio.adapters udev" in (ROOT / "install.sh").read_text()


def test_ar3012_takes_the_existing_path(sysfs, no_firmware):
    """The tested Cloud Key adapter: no Bumble driver, no firmware, no warnings."""
    plug(sysfs, "1-1", "0cf3:3004")
    u = adapters.lookup("usb:0CF3:3004")
    assert u.known.chip == "Qualcomm Atheros AR3012" and u.known.status == "tested"
    assert not u.known.driver and adapters.missing_firmware(u.known) == []
    assert adapters.setup_error(u, RuntimeError("controller did not answer")) is None
    lines = adapters.describe(u)
    assert lines[1] == "  tested: Works directly; the UniFi Cloud Key Gen1's built-in adapter. No firmware to load."
    assert len(lines) == 3 and "Held by the kernel's btusb driver" in lines[2]


def test_list_usb_finds_bluetooth_and_listed_devices(sysfs):
    plug(sysfs, "1-1", "0bda:8771", product="Bluetooth Radio")
    plug(sysfs, "1-2", "1234:5678", driver="", product="Odd BT dongle")
    plug(sysfs, "1-3", "0781:5567", driver="usb-storage", bt=False)  # a USB stick
    found = adapters.list_usb()
    assert [(u.busid, u.id, u.driver) for u in found] == [("1-1", "0bda:8771", "btusb"), ("1-2", "1234:5678", "")]
    assert found[0].interface == "1-1:1.0"
    assert "Not in MeshHound's adapter list" in "\n".join(adapters.describe(found[1]))


def test_no_sysfs_is_fine(tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "SYS_USB", str(tmp_path / "missing"))
    assert adapters.list_usb() == [] and adapters.lookup("usb:0") is None


@pytest.mark.parametrize(
    "spec,busid",
    [("usb:0bda:8771", "1-1"), ("usb:0BDA:8771#1", "1-2"), ("usb:0BDA:8771#2", None), ("usb:0", None)],
)
def test_transport_names_the_adapter(sysfs, spec, busid):
    plug(sysfs, "1-1", "0bda:8771")
    plug(sysfs, "1-2", "0bda:8771")
    u = adapters.lookup(spec)
    assert (u.busid if u else None) == busid


def test_usb_index_with_one_adapter(sysfs):
    plug(sysfs, "2-1", "0a12:0001")
    assert adapters.lookup("usb:0").known.chip == "CSR8510 A10"
    assert "clones" in adapters.lookup("usb:0!").known.expect


def test_realtek_firmware_missing_says_where(sysfs, no_firmware):
    plug(sysfs, "1-1", "2357:0604")
    u = adapters.lookup("usb:2357:0604")
    short = adapters.setup_error(u, TimeoutError("HCI reset timed out"))
    assert short == (
        f"Realtek RTL8761B/BU needs rtl8761bu_fw.bin: copy it into {no_firmware / 'rtl_bt'} "
        "(meshhound check-ble says where from)"
    )
    msg = adapters.firmware_message(u.known)
    assert msg.startswith("Realtek RTL8761B/BU needs rtl8761bu_fw.bin for Bumble's Realtek driver")
    assert str(no_firmware / "share" / "bumble" / "firmware" / "realtek") in msg
    assert "firmware-realtek" in msg and "rtl_bt" in msg
    assert msg in "\n".join(adapters.describe(u))


def test_realtek_compressed_firmware_is_pointed_out(sysfs, no_firmware):
    (no_firmware / "rtl_bt").mkdir()
    (no_firmware / "rtl_bt" / "rtl8761bu_fw.bin.zst").write_bytes(b"x")
    assert "compressed copy" in adapters.firmware_message(adapters.find("0bda:8771"))


@pytest.mark.parametrize("where", ["env", "data", "system"])
def test_realtek_firmware_found(sysfs, no_firmware, monkeypatch, where):
    folder = {
        "env": no_firmware / "fw",
        "data": no_firmware / "share" / "bumble" / "firmware" / "realtek",
        "system": no_firmware / "rtl_bt",
    }[where]
    folder.mkdir(parents=True)
    (folder / "rtl8761bu_fw.bin").write_bytes(b"x")
    if where == "env":
        monkeypatch.setenv("BUMBLE_RTK_FIRMWARE_DIR", str(folder))
    plug(sysfs, "1-1", "0bda:8771")
    u = adapters.lookup("usb:0bda:8771")
    assert adapters.missing_firmware(u.known) == []
    assert adapters.setup_error(u, RuntimeError("other trouble")) is None


def test_env_folder_is_the_only_place_bumble_looks(no_firmware, monkeypatch):
    (no_firmware / "rtl_bt").mkdir()
    (no_firmware / "rtl_bt" / "rtl8761bu_fw.bin").write_bytes(b"x")
    monkeypatch.setenv("BUMBLE_RTK_FIRMWARE_DIR", str(no_firmware / "empty"))
    assert adapters.missing_firmware(adapters.find("0bda:8771")) == ["rtl8761bu_fw.bin"]


def test_intel_firmware_pattern(sysfs, no_firmware):
    plug(sysfs, "1-1", "8087:0032")
    u = adapters.lookup("usb:8087:0032")
    assert "ibt-*.sfi" in adapters.setup_error(u, RuntimeError("boom"))
    assert len(f"ConnectionError: {adapters.setup_error(u, RuntimeError('boom'))}") <= 200
    (no_firmware / "intel").mkdir()
    (no_firmware / "intel" / "ibt-0041-0041.sfi").write_bytes(b"x")
    assert adapters.missing_firmware(u.known) == []
    assert "BlueZ" in u.known.expect


def test_broken_driver_firmware_is_plain(sysfs, no_firmware):
    (no_firmware / "rtl_bt").mkdir()
    (no_firmware / "rtl_bt" / "rtl8761bu_fw.bin").write_bytes(b"x")
    plug(sysfs, "1-1", "0bda:8771")
    err = type("RtkFirmwareError", (Exception,), {"__module__": "bumble.drivers.rtk"})("Firmware too short")
    msg = adapters.setup_error(adapters.lookup("usb:0bda:8771"), err)
    assert msg == "Bumble's Realtek driver couldn't load the Realtek RTL8761B/BU firmware (Firmware too short)."


def test_open_errors(sysfs):
    plug(sysfs, "3-1.4", "0a5c:21e8")
    u = adapters.lookup("usb:0a5c:21e8")
    busy = adapters.open_error("usb:0a5c:21e8", u, OSError("LIBUSB_ERROR_BUSY [-6]"))
    denied = adapters.open_error("usb:0a5c:21e8", u, OSError("LIBUSB_ERROR_ACCESS [-3]"))
    for m in (busy, denied):  # the Radio page shows the first 200 characters of "ConnectionError: ..."
        assert len(f"ConnectionError: {m}") <= 200
    assert "btusb driver holds the adapter at USB 3-1.4" in busy
    assert "echo 3-1.4:1.0 | sudo tee /sys/bus/usb/drivers/btusb/unbind" in busy and "BlueZ" in busy
    assert "no permission" in denied and "--bumble" in denied
    assert adapters.open_error("usb:0", None, OSError("gone")) == "no Bluetooth adapter at usb:0 (gone)"


def test_check_ble_prints_the_matching_row(sysfs, no_firmware, tmp_path, monkeypatch, capsys):
    bleak = pytest.importorskip("bleak")
    plug(sysfs, "1-1", "0cf3:3004")
    plug(sysfs, "1-2", "0bda:8771")

    async def nothing(**kw):
        return {}

    monkeypatch.setattr(bleak.BleakScanner, "discover", nothing)
    assert main(["--data", str(tmp_path / "data"), "check-ble"]) == 1
    out = capsys.readouterr().out
    assert "0cf3:3004  Qualcomm Atheros AR3012  (USB 1-1)" in out and "  tested: Works directly" in out
    assert "0bda:8771  Realtek RTL8761B/BU" in out and "needs rtl8761bu_fw.bin" in out
    assert "Held by the kernel's btusb driver" in out
    assert "No MeshCore radios found" in out


def test_check_ble_reports_a_failed_bluez_scan(sysfs, tmp_path, monkeypatch, capsys):
    bleak = pytest.importorskip("bleak")

    async def broken(**kw):
        raise RuntimeError("org.bluez.Error.NotReady")

    monkeypatch.setattr(bleak.BleakScanner, "discover", broken)
    assert main(["--data", str(tmp_path / "data"), "check-ble"]) == 1
    assert "Scanning through BlueZ failed: org.bluez.Error.NotReady" in capsys.readouterr().err


# --- the Bumble connection path --------------------------------------------------------------------------
async def test_bumble_ar3012_connects_as_before(sysfs, no_firmware, tmp_path, monkeypatch, caplog):
    pytest.importorskip("bumble")
    from meshhound.radio import bumble_cx
    from tests.fakebumble import RADIO_ADDRESS, FakeBumble
    from tests.test_bumble import Reader

    plug(sysfs, "1-1", "0cf3:3004")
    fb = FakeBumble()
    await fb.start()
    monkeypatch.setattr(bumble_cx, "open_transport", fb.open_transport)
    cx = bumble_cx.BumbleConnection("usb:0CF3:3004", keystore=str(tmp_path / "k.json"))
    cx.set_reader(Reader())
    caplog.set_level(logging.INFO, "meshhound.bumble")
    try:
        assert await cx.connect() == RADIO_ADDRESS
        assert [t.spec for t in fb.transports] == ["usb:0CF3:3004"]
        assert "Bluetooth adapter 0cf3:3004: Qualcomm Atheros AR3012, tested" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    finally:
        await cx.close()
        await fb.stop()


async def test_bumble_missing_firmware_replaces_the_raw_error(sysfs, no_firmware, tmp_path, monkeypatch, caplog):
    pytest.importorskip("bumble")
    from meshhound.radio import bumble_cx
    from tests.fakebumble import FakeBumble

    async def stuck(self):
        raise TimeoutError()

    plug(sysfs, "1-1", "0bda:8771")
    fb = FakeBumble()
    await fb.start()
    monkeypatch.setattr(bumble_cx, "open_transport", fb.open_transport)
    monkeypatch.setattr(bumble_cx.Device, "power_on", stuck)
    cx = bumble_cx.BumbleConnection("usb:0bda:8771", keystore=str(tmp_path / "k.json"))
    try:
        with pytest.raises(ConnectionError, match=r"needs rtl8761bu_fw\.bin: copy it into"):
            await cx.connect()
        assert "Bluetooth adapter may not start" in caplog.text
        assert not fb.open_adapters and cx.device is None
    finally:
        await cx.close()
        await fb.stop()


async def test_bumble_busy_adapter_explains_btusb(sysfs, tmp_path, monkeypatch):
    pytest.importorskip("bumble")
    from meshhound.radio import bumble_cx

    async def busy(spec):
        raise OSError("LIBUSB_ERROR_BUSY [-6]")

    plug(sysfs, "1-1", "0a12:0001")
    monkeypatch.setattr(bumble_cx, "open_transport", busy)
    cx = bumble_cx.BumbleConnection("usb:0a12:0001", keystore=str(tmp_path / "k.json"))
    with pytest.raises(
        ConnectionError, match=r"btusb driver holds the adapter at USB 1-1: use the Bluetooth \(BlueZ\)"
    ):
        await cx.connect()
