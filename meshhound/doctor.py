"""`meshhound doctor`: checks what most often stops MeshHound working, one line each with a fix.

Only local checks: no traffic leaves this machine except a TCP connect to a Wi-Fi radio (and a Bluetooth scan with
--ble). Run it as the service user (sudo -u meshhound meshhound doctor) to see what the service sees.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import socket
from dataclasses import asdict, dataclass

from . import cli
from .radio import compat, links

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARK = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}
LOW_DISK = 200 * 1024 * 1024
SERVICE_USER = "meshhound"


@dataclass
class Line:
    check: str
    status: str
    detail: str
    fix: str = ""


async def run_cmd(*args: str, timeout: float = 5) -> str | None:
    """A program's output, or None when it isn't installed, fails or hangs."""
    if not shutil.which(args[0]):
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (OSError, TimeoutError):
        return None
    return out.decode(errors="replace").strip() if proc.returncode == 0 else None


def ping_line() -> Line:
    try:
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP).close()
        return Line("Ping", OK, "unprivileged ICMP sockets work")
    except OSError:
        pass
    fix = "allow ICMP sockets: sudo sysctl -w net.ipv4.ping_group_range='0 2147483647'"
    if shutil.which("ping"):
        return Line("Ping", WARN, "no ICMP socket for this user; ping monitors use the ping command", fix)
    return Line("Ping", FAIL, "no ICMP socket and no ping command", fix + ", or install iputils-ping")


async def bluez_line(radio: dict) -> Line:
    out = await run_cmd("bluetoothctl", "--version")
    if out:
        return Line("BlueZ", OK, out.replace("bluetoothctl:", "BlueZ").strip())
    if radio.get("type") == "ble":
        return Line(
            "BlueZ",
            FAIL,
            "bluetoothctl not found, and the radio uses Bluetooth through BlueZ",
            "sudo apt install bluez",
        )
    return Line("BlueZ", SKIP, "not installed (only needed for a Bluetooth radio through BlueZ)")


def user_can_open(port: str, user: str) -> bool:
    import grp
    import pwd

    st = os.stat(port)
    if st.st_mode & 0o006 == 0o006:
        return True
    pw = pwd.getpwnam(user)
    if pw.pw_uid in (0, st.st_uid):
        return True
    groups = {pw.pw_gid} | {g.gr_gid for g in grp.getgrall() if user in g.gr_mem}
    return st.st_gid in groups


def service_user() -> str:
    import pwd

    try:
        return pwd.getpwnam(SERVICE_USER).pw_name
    except KeyError:
        return pwd.getpwuid(os.geteuid()).pw_name


def serial_lines() -> list[Line]:
    """Each USB serial device, and whether the service user may open it (reads the file system: run in a thread)."""
    ports = links.scan_serial()
    if not ports:
        return [Line("Serial ports", SKIP, "no USB serial devices plugged in")]
    user, out = service_user(), []
    for p in ports:
        try:
            ok = user_can_open(p["path"], user)
        except (OSError, KeyError):
            ok = False
        if ok:
            out.append(Line("Serial port", OK, f"{p['path']} ({p['label']}): {user} can open it"))
        else:
            group, _ = links._group(p["path"])
            fix = f"sudo usermod -aG {group} {user}, then sudo systemctl restart meshhound"
            out.append(Line("Serial port", FAIL, f"{p['path']} ({p['label']}): {user} can't open it", fix))
    return out


async def radio_line(radio: dict, ble: bool) -> Line:
    kind = radio.get("type") or "none"
    if kind == "none":
        return Line("Radio", WARN, "no radio set, so mesh alerts are off", "choose one on the Radio page")
    if kind == "tcp":
        host, port = radio.get("host", ""), int(radio.get("port") or 5000)
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
            w.close()
            return Line("Radio", OK, f"Wi-Fi radio at {host}:{port} accepts connections")
        except (OSError, TimeoutError) as e:
            fix = "check the radio is on, on Wi-Fi, and at that address (Radio page)"
            return Line("Radio", FAIL, f"can't reach {host}:{port} ({type(e).__name__})", fix)
    if kind == "serial":
        return await asyncio.to_thread(serial_radio_line, radio)
    if kind == "ble" and ble:
        return await ble_line(radio.get("address") or "")
    return Line("Radio", SKIP, f"{kind} radio not scanned (add --ble to scan for a BlueZ radio)")


def serial_radio_line(radio: dict) -> Line:
    """The saved port is there and openable. Not opened: that resets many ESP32 boards, and the server may hold it."""
    port = radio.get("serial_port", "")
    if not os.path.exists(port):
        exc: OSError = FileNotFoundError(port)
    elif not os.access(port, os.R_OK | os.W_OK):
        exc = PermissionError(port)
    else:
        return Line("Radio", OK, f"{port} is there and this user may open it")
    return Line("Radio", FAIL, f"{port} can't be used", links.explain("serial", radio, exc)[1])


async def ble_line(address: str) -> Line:
    try:
        from bleak import BleakScanner

        found = await BleakScanner.find_device_by_address(address, timeout=10) if address else None
    except Exception as e:  # no BlueZ, no adapter, adapter busy
        return Line("Radio", FAIL, f"Bluetooth scan failed: {e}", "see meshhound check-ble and docs/HARDWARE.md")
    if found:
        return Line("Radio", OK, f"Bluetooth radio {address} is advertising")
    return Line(
        "Radio",
        FAIL,
        f"Bluetooth radio {address or '(no address set)'} not seen",
        "is it on, and not connected to a phone?",
    )


def disk_line(data: str) -> Line:
    try:
        free = shutil.disk_usage(data).free
    except OSError as e:
        return Line("Disk", FAIL, f"can't look at {data}: {e.strerror}", "check --data / MESHHOUND_DATA")
    text = f"{free / 1024**3:.1f} GB free in {data}"
    if free < LOW_DISK:
        return Line("Disk", WARN, text, "free some space, or keep less history (Settings)")
    return Line("Disk", OK, text)


async def time_line() -> Line:
    out = await run_cmd("timedatectl", "show", "-p", "NTPSynchronized", "--value")
    if out is None:
        return Line("Time sync", SKIP, "timedatectl not available")
    if out == "yes":
        return Line("Time sync", OK, "the clock is synchronised")
    return Line("Time sync", WARN, "the clock isn't synchronised", "sudo timedatectl set-ntp true")


def versions_line() -> Line:
    rep = compat.check()
    py = f"Python {platform.python_version()}"
    if not rep.ok:
        return Line("Versions", FAIL, f"{py}; {rep.error()}", compat.INSTALL_HINT)
    if rep.warning:
        return Line("Versions", WARN, f"{py}, meshcore {rep.version}", compat.INSTALL_HINT)
    return Line("Versions", OK, f"{py}, meshcore {rep.version}")


async def web_line(data: str) -> Line:
    found = cli.local_url(data)
    url = found[0] if found else f"http://127.0.0.1:{os.environ.get('MESHHOUND_PORT', '8787')}"
    try:
        ok = await asyncio.to_thread(cli.http, url + "/healthz") == 200
    except OSError:
        ok = False
    if ok:
        return Line("Web", OK, f"{url} answers")
    return Line(
        "Web",
        FAIL,
        f"nothing answers at {url}",
        "start it: sudo systemctl start meshhound (logs: journalctl -u meshhound)",
    )


async def read_radio(data: str) -> tuple[dict, Line]:
    try:
        db = await cli.open_db(cli.check_data(data))
    except cli.CliError as e:
        return {}, Line("Database", FAIL, str(e))
    try:
        return dict(await db.get_setting("radio") or {}), Line("Database", OK, "readable")
    finally:
        await db.close()


async def run_checks(data: str, ble: bool = False) -> list[Line]:
    radio, db_line = await read_radio(data)
    lines = [db_line, ping_line(), await bluez_line(radio)]
    lines += await asyncio.to_thread(serial_lines)
    lines += [await radio_line(radio, ble), await asyncio.to_thread(disk_line, data), await time_line()]
    lines += [versions_line(), await web_line(data)]
    return lines


def main(data: str, as_json: bool = False, ble: bool = False) -> int:
    lines = asyncio.run(run_checks(data, ble))
    ok = not any(ln.status == FAIL for ln in lines)
    if as_json:
        print(json.dumps({"ok": ok, "checks": [asdict(ln) for ln in lines]}, indent=2, ensure_ascii=False))
    else:
        for ln in lines:
            print(f"{MARK[ln.status]} {ln.check}: {ln.detail}")
            if ln.fix and ln.status != OK:
                print(f"    fix: {ln.fix}")
    return 0 if ok else 1
