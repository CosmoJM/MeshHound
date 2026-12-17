"""The plumbing around a radio link: USB serial discovery, plain-words connection errors, and Bluetooth pairings.

Everything here that touches the file system is synchronous; callers run it through ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import errno
import glob
import json
import os
import re
import shutil

from .. import plain

# USB vendor:product -> the chip, for the port list (None = any product of that vendor)
CHIPS = {
    ("1a86", "7523"): "CH340",
    ("1a86", "55d4"): "CH9102",
    ("10c4", "ea60"): "CP210x",
    ("0403", "6001"): "FTDI",
    ("0403", "6015"): "FTDI",
    ("303a", "1001"): "ESP32-S3 native USB",
    ("239a", None): "nRF52 native USB",
}
DOCKER_MARK = "/.dockerenv"  # present inside a Docker container
MAC_RE = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")
UNSTABLE_RE = re.compile(r"/dev/tty(USB|ACM)\d+")
# BlueZ, bleak and Bumble wording for "the keys we hold don't match the radio's"
WRONG_PIN_SIGNS = ("confirm_value_failed", "passkey_entry_failed", "numeric_comparison_failed")
WRONG_PIN_TEXT = (
    "The radio refused the Bluetooth PIN. If you changed the PIN, or the radio shows a 6-digit number on its "
    "screen, enter that number under Connection and press Save. MeshHound keeps trying until then."
)
NOT_FOUND_SIGNS = ("failed to connect to device", "no meshcore radio", "device not found", "no device found")
NOT_FOUND_TEXT = (
    "Can't find the radio over Bluetooth. Check it is switched on and close by, and disconnect it from the "
    "MeshCore phone app: a radio takes only one Bluetooth connection at a time. MeshHound keeps trying."
)
NO_ANSWER_TEXT = (
    "The radio connected but didn't answer. Check it runs MeshCore companion firmware (not repeater or room server "
    "firmware), then restart it. MeshHound keeps trying."
)
LINK_LOST_TEXT = "Lost the connection to the radio. MeshHound reconnects by itself."
STALE_BOND_SIGNS = (
    "authenticationfailed",
    "authentication failed",
    "authentication_failure",
    "insufficient authentication",
    "insufficient encryption",
    "pin_or_key_missing",
    "key missing",
)
STALE_BOND_TEXT = (
    "Pairing failed. Check the PIN; if it is right, the radio may have forgotten this pairing (after a re-flash or "
    "a reset). Press Remove pairing, and MeshHound pairs again on its next try."
)


def chip_name(vid: str, pid: str) -> str:
    vid, pid = vid.lower(), pid.lower()
    return CHIPS.get((vid, pid)) or CHIPS.get((vid, None)) or ""


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def usb_info(tty: str, sys_root: str = "/sys/class/tty") -> dict:
    """Vendor, product and names of the USB device behind ``tty`` (e.g. ttyUSB0), from sysfs."""
    path = os.path.realpath(os.path.join(sys_root, tty, "device"))
    for _ in range(4):  # ttyUSB: tty dir -> interface -> device; ttyACM: interface -> device
        if os.path.exists(os.path.join(path, "idVendor")):
            vid, pid = _read(os.path.join(path, "idVendor")), _read(os.path.join(path, "idProduct"))
            return {
                "vid": vid,
                "pid": pid,
                "chip": chip_name(vid, pid),
                "product": _read(os.path.join(path, "product")),
                "maker": _read(os.path.join(path, "manufacturer")),
            }
        path = os.path.dirname(path)
    return {}


def scan_serial(dev_root: str = "/dev", sys_root: str = "/sys/class/tty") -> list[dict]:
    """USB serial devices that look like a radio: ``{path, device, label}``, the stable by-id path when there is one."""
    by_id = {}
    for link in sorted(glob.glob(os.path.join(dev_root, "serial/by-id/*"))):
        by_id.setdefault(os.path.basename(os.path.realpath(link)), link)
    ttys = {os.path.basename(p) for g in ("ttyUSB*", "ttyACM*") for p in glob.glob(os.path.join(dev_root, g))}
    ports = []
    for tty in sorted(ttys | set(by_id)):
        info = usb_info(tty, sys_root)
        bits = [info.get("chip", ""), info.get("product") or info.get("maker", "")]
        if info.get("vid"):
            bits.append(f"{info['vid']}:{info['pid']}")
        bits.append(f"on {tty}" if tty in by_id else "no stable name")
        ports.append(
            {
                "path": by_id.get(tty, os.path.join(dev_root, tty)),
                "device": tty,
                "label": " · ".join(b for b in bits if b),
            }
        )
    return sorted(ports, key=lambda p: (p["device"] not in by_id, p["path"]))


async def serial_ports() -> list[dict]:
    return await asyncio.to_thread(scan_serial)


def stable_path(port: str, ports: list[dict]) -> str:
    """The /dev/serial/by-id name for /dev/ttyUSBn or /dev/ttyACMn, if the device has one; else ``port``."""
    if UNSTABLE_RE.fullmatch(port):
        tty = port.rsplit("/", 1)[1]
        for p in ports:
            if p["device"] == tty and p["path"] != port:
                return p["path"]
    return port


def port_hint(port: str, ports: list[dict]) -> str:
    """A warning when the saved port is a name the kernel hands out in plug-in order."""
    if not UNSTABLE_RE.fullmatch(port or ""):
        return ""
    better = stable_path(port, ports)
    use = f"use {better}" if better != port else "use its /dev/serial/by-id/… name (in Docker, map that path)"
    return f"{port}: this name can change after a reboot or when another USB device is plugged in; {use}."


# --- connection errors ----------------------------------------------------------------------------
def _errno(exc: BaseException) -> int | None:
    n = getattr(exc, "errno", None)
    if n is None and exc.args and isinstance(exc.args[0], int):
        n = exc.args[0]
    return n


def classify(kind: str, exc: BaseException) -> str:
    """'permission', 'busy', 'missing' (serial), 'wrong_pin', 'not_found', 'stale_bond' (Bluetooth), 'no_answer',
    'link_lost' or '' for anything else."""
    text = f"{type(exc).__name__}: {exc}".lower()
    n = _errno(exc)
    if kind == "serial":
        if isinstance(exc, PermissionError) or n in (errno.EACCES, errno.EPERM) or "permission denied" in text:
            return "permission"
        if n == errno.EBUSY or "resource busy" in text or "exclusively lock" in text:
            return "busy"
        if isinstance(exc, FileNotFoundError) or n in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
            return "missing"
    if kind in ("ble", "bumble"):
        if any(s in text for s in WRONG_PIN_SIGNS):
            return "wrong_pin"
        if any(s in text for s in STALE_BOND_SIGNS):
            return "stale_bond"
        if any(s in text for s in NOT_FOUND_SIGNS):
            return "not_found"
    if "radio did not answer" in text:
        return "no_answer"
    if text.endswith("link lost"):
        return "link_lost"
    return ""


def _who() -> str:
    try:
        import pwd

        return pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, KeyError):
        return "meshhound"


def _group(port: str) -> tuple[str, int | None]:
    """The serial device's group (dialout on Debian, uucp on Arch) and its id."""
    try:
        import grp

        gid = os.stat(port).st_gid
        try:
            return grp.getgrgid(gid).gr_name, gid
        except KeyError:
            return str(gid), gid
    except (ImportError, OSError):
        pass
    try:
        import grp

        grp.getgrnam("dialout")
    except (ImportError, KeyError):
        if os.path.isdir("/etc/pacman.d"):
            return "uucp", None
    return "dialout", None


def explain(kind: str, cfg: dict, exc: BaseException) -> tuple[str, str]:
    """(hint, a plain sentence for the Radio page and the event log). Reads the file system: run in a thread."""
    hint = classify(kind, exc)
    port = cfg.get("serial_port", "")
    if hint == "permission":
        group, gid = _group(port)
        if os.path.exists(DOCKER_MARK):
            return hint, (
                f"MeshHound isn't allowed to open {port}. In compose.yml, under the meshhound service, add "
                f'devices: ["{port}:{port}"] and group_add: ["{gid if gid is not None else group}"] (the '
                f"device's group id on the host: stat -c %g {port}), then run docker compose up -d."
            )
        user = _who()
        return hint, (
            f"MeshHound runs as user '{user}', which isn't allowed to open {port}: it needs the '{group}' group. "
            f"Run sudo usermod -aG {group} {user}, then restart the service (sudo systemctl restart meshhound)."
        )
    if hint == "busy":
        return hint, (
            f"{port} is in use by another program: the MeshCore app or flasher, a serial console (screen, minicom) "
            "or ModemManager. Close it; MeshHound connects on its next try."
        )
    if hint == "missing":
        return hint, (
            f"{port} isn't there: the radio is unplugged, or it came back under another name. Plug it in; "
            "MeshHound keeps trying. A /dev/serial/by-id/… name doesn't change."
        )
    if hint == "stale_bond":
        return hint, STALE_BOND_TEXT
    texts = {"wrong_pin": WRONG_PIN_TEXT, "not_found": NOT_FOUND_TEXT, "no_answer": NO_ANSWER_TEXT}
    if hint in texts:
        return hint, texts[hint]
    if hint == "link_lost":
        return "", LINK_LOST_TEXT
    return "", "Can't reach the radio: " + plain.explain(exc, 170)


# --- Bluetooth pairings ---------------------------------------------------------------------------
async def remove_bluez_bond(address: str, timeout: float = 15.0) -> tuple[bool, str]:
    """Forget the radio's pairing in BlueZ (``bluetoothctl remove``), so the next connect pairs afresh."""
    address = (address or "").upper()
    if not MAC_RE.fullmatch(address):
        return False, "Enter the radio's Bluetooth address (AA:BB:CC:DD:EE:FF) first."
    exe = await asyncio.to_thread(shutil.which, "bluetoothctl")
    if not exe:
        return False, "bluetoothctl isn't installed on this machine (it comes with the bluez package)."
    proc = await asyncio.create_subprocess_exec(
        exe,
        "remove",
        address,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, "bluetoothctl didn't answer. Is the bluetooth service running?"
    text = out.decode(errors="replace").lower()
    if "has been removed" in text:
        return True, f"Removed the pairing with {address}. MeshHound pairs again as it reconnects."
    if "not available" in text:
        return True, f"{address} wasn't paired with this machine. MeshHound pairs again as it reconnects."
    last = next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip()), f"exit code {proc.returncode}")
    return False, f"bluetoothctl couldn't remove the pairing: {last[:120]}"


def remove_bumble_keys(path: str, address: str = "") -> tuple[bool, str]:
    """Drop the radio's keys (all of them when ``address`` is blank) from Bumble's key store file."""
    address = (address or "").upper()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return True, "No saved pairing. MeshHound pairs again as it reconnects."
    except (OSError, ValueError) as e:
        return False, f"Couldn't read the Bluetooth key file: {e}"
    removed = 0
    for ns in data.values() if isinstance(data, dict) else ():
        if isinstance(ns, dict):
            for peer in [k for k in ns if not address or k.split("/")[0].upper() == address]:
                del ns[peer]
                removed += 1
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)
    return True, f"Removed {removed} saved pairing(s). MeshHound pairs again as it reconnects."
