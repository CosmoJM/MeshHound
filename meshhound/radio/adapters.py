"""USB Bluetooth adapters for the direct path (Bumble): what each one needs, and which one is plugged in.

One list feeds `meshhound check-ble`, the hints the Bumble connection gives, and the udev rule install.sh writes
(`python -m meshhound.radio.adapters udev`). docs/HARDWARE.md has the same table for people; a test keeps the IDs in
step. Everything here reads /sys only: no libusb, no Bumble import, nothing that touches the adapter.

What Bumble does with each chip comes from its own source (bumble/drivers/rtk.py and intel.py, 0.0.230 and 0.0.236):
it has drivers for Realtek and Intel only, and looks for their firmware in the places `firmware_dirs` lists.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass

SYS_USB = "/sys/bus/usb/devices"


@dataclass(frozen=True)
class Adapter:
    chip: str
    ids: tuple[str, ...]  # "vvvv:pppp", lower case
    status: str  # tested, expected to work, known problem, use BlueZ
    expect: str
    driver: str = ""  # the Bumble driver that loads firmware: "rtk", "intel" or ""
    firmware: tuple[str, ...] = ()  # files (or patterns) that driver must find
    get_firmware: str = ""

    @property
    def status_text(self) -> str:
        return self.status if self.status == "tested" else f"{self.status} (untested)"


ADAPTERS = (
    Adapter(
        "Qualcomm Atheros AR3012",
        ("0cf3:3004",),
        "tested",
        "Works directly; the UniFi Cloud Key Gen1's built-in adapter. No firmware to load.",
    ),
    Adapter(
        "CSR8510 A10",
        ("0a12:0001",),
        "expected to work",
        "Genuine chips need no firmware. Many cheap clones share this ID and fail to scan or pair: try another dongle.",
    ),
    Adapter(
        "Realtek RTL8761B/BU",
        ("0bda:8771", "0bda:a728", "0bda:a729", "2357:0604", "0b05:190e", "2550:8761"),
        "expected to work",
        "Bumble's Realtek driver loads the firmware each time MeshHound opens the adapter.",
        driver="rtk",
        firmware=("rtl8761bu_fw.bin",),
        get_firmware="Debian's firmware-realtek package or linux-firmware's rtl_bt folder "
        "(rtl8761bu_fw.bin, and rtl8761bu_config.bin next to it)",
    ),
    Adapter(
        "Broadcom BCM20702",
        ("0a5c:21e8",),
        "expected to work",
        "Runs on its ROM firmware: Bumble has no Broadcom driver, so the .hcd patch Linux loads isn't loaded.",
    ),
    Adapter(
        "Intel AX200",
        ("8087:0029",),
        "known problem",
        "Bumble's Intel driver doesn't cover this chip, so it gets no firmware. Use the Bluetooth (BlueZ) radio type.",
    ),
    Adapter(
        "Intel AX210",
        ("8087:0032",),
        "use BlueZ",
        "Bumble's Intel driver can load its firmware, but BlueZ drives it better: use the Bluetooth (BlueZ) radio type.",
        driver="intel",
        firmware=("ibt-*.sfi",),
        get_firmware="Debian's firmware-iwlwifi package or linux-firmware's intel folder (ibt-*.sfi and .ddc)",
    ),
)

_ENV = {"rtk": "BUMBLE_RTK_FIRMWARE_DIR", "intel": "BUMBLE_INTEL_FIRMWARE_DIR"}
_SUB = {"rtk": "realtek", "intel": "intel"}
_LINUX = {"rtk": "/lib/firmware/rtl_bt", "intel": "/lib/firmware/intel"}
_DRIVER_NAME = {"rtk": "Realtek", "intel": "Intel"}


def find(usb_id: str) -> Adapter | None:
    usb_id = usb_id.lower()
    return next((a for a in ADAPTERS if usb_id in a.ids), None)


def firmware_dirs(driver: str) -> list[str]:
    """Where Bumble's driver looks for firmware, in its order (the package's own folder aside)."""
    if _ENV[driver] in os.environ:  # then Bumble looks nowhere else
        return [os.environ[_ENV[driver]]]
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return [os.path.join(data, "bumble", "firmware", _SUB[driver]), _LINUX[driver], os.getcwd()]


def _present(folder: str, pattern: str) -> bool:
    rx = re.compile(re.escape(pattern).replace(r"\*", ".*") + "$")
    try:
        return any(rx.match(n) and os.path.isfile(os.path.join(folder, n)) for n in os.listdir(folder))
    except OSError:
        return False


def missing_firmware(a: Adapter | None) -> list[str]:
    if a is None or not a.driver:
        return []
    dirs = firmware_dirs(a.driver)
    return [f for f in a.firmware if not any(_present(d, f) for d in dirs)]


def firmware_message(a: Adapter) -> str:
    missing = missing_firmware(a)
    dirs = firmware_dirs(a.driver)
    target = os.environ.get(_ENV[a.driver]) or _LINUX[a.driver]  # the system folder works for every user
    msg = (
        f"{a.chip} needs {' and '.join(missing)} for Bumble's {_DRIVER_NAME[a.driver]} driver, and it isn't in "
        f"{', '.join(dirs)}. Get it from {a.get_firmware} and copy it into {target}."
    )
    if any(_present(_LINUX[a.driver], f + ext) for f in missing for ext in (".zst", ".xz")):
        msg += f" {_LINUX[a.driver]} has a compressed copy: Bumble reads only the unpacked file (unzstd or unxz it)."
    return msg


@dataclass(frozen=True)
class UsbAdapter:
    busid: str  # the device's name in /sys, e.g. 1-1.2
    id: str  # vvvv:pppp
    product: str
    interface: str  # its Bluetooth interface, e.g. 1-1.2:1.0
    driver: str  # the kernel driver bound to that interface ("btusb"), or ""

    @property
    def known(self) -> Adapter | None:
        return find(self.id)


def _read(*parts: str) -> str:
    try:
        with open(os.path.join(*parts), encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def list_usb(root: str | None = None) -> list[UsbAdapter]:
    """USB Bluetooth adapters plugged in now: a Bluetooth interface (class e0, subclass 01), or in the table."""
    root = root or SYS_USB
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    out = []
    for name in names:
        vid, pid = _read(root, name, "idVendor"), _read(root, name, "idProduct")
        if ":" in name or not vid or not pid:
            continue
        usb_id = f"{vid}:{pid}".lower()
        intfs = [i for i in names if i.startswith(name + ":")]
        bt = [
            i for i in intfs if [_read(root, i, k) for k in ("bInterfaceClass", "bInterfaceSubClass")] == ["e0", "01"]
        ]
        if not bt and not find(usb_id):
            continue
        intf = (bt or intfs or [""])[0]
        link = os.path.join(root, intf, "driver")
        driver = os.path.basename(os.path.realpath(link)) if intf and os.path.exists(link) else ""
        out.append(UsbAdapter(name, usb_id, _read(root, name, "product"), intf, driver))
    return out


def for_transport(spec: str, found: list[UsbAdapter]) -> UsbAdapter | None:
    """The plugged-in adapter a Bumble transport moniker names, when that's clear without opening anything."""
    m = re.match(r"usb:([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})(#(\d+))?", spec or "")
    if m:
        hits = [a for a in found if a.id == f"{m[1]}:{m[2]}".lower()]
        n = int(m[4] or 0)
        return hits[n] if n < len(hits) else None
    if re.fullmatch(r"usb:\d+!?", spec or "") and len(found) == 1:
        return found[0]  # with several, Bumble's numbering is libusb's, which /sys doesn't show
    return None


def lookup(spec: str) -> UsbAdapter | None:
    try:
        return for_transport(spec, list_usb())
    except OSError:
        return None


def btusb_message(u: UsbAdapter) -> str:
    return (
        f"the kernel's btusb driver holds the adapter at USB {u.busid}: use the Bluetooth (BlueZ) radio type, or "
        f"unbind it (echo {u.interface} | sudo tee /sys/bus/usb/drivers/btusb/unbind)"
    )


def describe(u: UsbAdapter) -> list[str]:
    """What `meshhound check-ble` prints for one adapter."""
    a = u.known
    lines = [f"{u.id}  {a.chip if a else (u.product or 'unknown adapter')}  (USB {u.busid})"]
    if a:
        lines.append(f"  {a.status_text}: {a.expect}")
        if missing_firmware(a):
            lines.append("  " + firmware_message(a))
    else:
        lines.append("  Not in MeshHound's adapter list (docs/HARDWARE.md): it may work; untested.")
    if u.driver == "btusb":
        lines.append(
            "  Held by the kernel's btusb driver now: the Bluetooth (BlueZ) radio type can use it as it is. "
            "Bluetooth direct over USB detaches it while MeshHound runs."
        )
    return lines


def open_error(spec: str, u: UsbAdapter | None, e: BaseException) -> str:
    """A plain reason for an adapter Bumble couldn't open."""
    text = str(e)
    if "BUSY" in text.upper() and u is not None and u.driver == "btusb":
        return btusb_message(u)
    if "ACCESS" in text.upper():
        return (
            f"no permission to open the Bluetooth adapter at {spec}: re-run the installer with --bumble, then replug it"
        )
    return f"no Bluetooth adapter at {spec} ({e})"


def setup_error(u: UsbAdapter | None, e: Exception) -> str | None:
    """A plain reason when powering on failed because a driver's firmware was missing or wouldn't load, else None.

    Short enough for the Radio page; firmware_message (in the log and from check-ble) has the details.
    """
    a = u.known if u else None
    if a is None or not a.driver:
        return None
    missing = missing_firmware(a)
    if missing:
        target = os.environ.get(_ENV[a.driver]) or _LINUX[a.driver]
        return f"{a.chip} needs {' and '.join(missing)}: copy it into {target} (meshhound check-ble says where from)"
    if type(e).__module__.startswith("bumble.drivers"):
        return f"Bumble's {_DRIVER_NAME[a.driver]} driver couldn't load the {a.chip} firmware ({e})."
    return None


def udev_rules(group: str = "meshhound") -> str:
    return "".join(
        f'SUBSYSTEM=="usb", ENV{{DEVTYPE}}=="usb_device", ATTR{{idVendor}}=="{i[:4]}", ATTR{{idProduct}}=="{i[5:]}", '
        f'GROUP="{group}", MODE="0660"\n'
        for a in ADAPTERS
        for i in a.ids
    )


if __name__ == "__main__":
    if sys.argv[1:] != ["udev"]:
        sys.exit("usage: python -m meshhound.radio.adapters udev")
    sys.stdout.write(udev_rules())
