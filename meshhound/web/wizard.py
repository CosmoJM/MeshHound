"""Setup wizard (T-214): the steps after the admin account, and the helpers its pages need."""

from __future__ import annotations

import asyncio
import glob
import socket
import struct

STEPS = ("radio", "channel", "target", "monitors", "done")
TITLES = {
    "radio": "Connect your radio",
    "channel": "Private alert channel",
    "target": "Where should alerts go?",
    "monitors": "Suggested monitors",
    "done": "All set",
}
FINISHED = ("done", "skipped")  # setup_step values that hide the "Finish setup" banner
PATHS = {f"/setup/{s}" for s in STEPS}
SERIAL_GLOBS = ("/dev/serial/by-id/*", "/dev/ttyUSB*", "/dev/ttyACM*")


def safe_next(value: object, default: str) -> str:
    """A form's "next" only ever leads back into the wizard, so it can't be used as an open redirect."""
    return value if isinstance(value, str) and value in PATHS else default


def next_step(step: str) -> str:
    return STEPS[min(STEPS.index(step) + 1, len(STEPS) - 1)]


def later(current: str, step: str) -> str:
    """The setup_step to store after `step`: progress only moves forward, and a finished wizard stays finished."""
    if current in FINISHED or current not in STEPS:
        return current
    nxt = next_step(step)
    return nxt if STEPS.index(nxt) > STEPS.index(current) else current


def parse_default_gateway(route_table: str) -> str | None:
    """The IPv4 default gateway from Linux's /proc/net/route (hex, little-endian), lowest metric first."""
    best: tuple[int, str] | None = None
    for line in route_table.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 8 or cols[1] != "00000000" or cols[7] != "00000000":
            continue
        try:
            flags, gw, metric = int(cols[3], 16), int(cols[2], 16), int(cols[6])
        except ValueError:
            continue
        if flags & 0x3 != 0x3 or gw == 0:  # RTF_UP and RTF_GATEWAY
            continue
        ip = socket.inet_ntoa(struct.pack("<I", gw))
        if best is None or metric < best[0]:
            best = (metric, ip)
    return best[1] if best else None


def _read(path: str) -> str:
    with open(path, encoding="ascii", errors="replace") as fh:
        return fh.read()


async def default_gateway(path: str = "/proc/net/route") -> str | None:
    try:
        return parse_default_gateway(await asyncio.to_thread(_read, path))
    except OSError:  # not Linux, or no /proc in this container
        return None


async def serial_ports() -> list[str]:
    """USB serial devices that look like a radio, for the port field's suggestions."""

    def scan() -> list[str]:
        return [p for g in SERIAL_GLOBS for p in sorted(glob.glob(g))]

    return await asyncio.to_thread(scan)


def suggestions(gateway: str | None, web_port: int) -> list[dict]:
    """The monitors offered on the monitors step. "This MeshHound" is a TCP check on its own web port: a push
    monitor would be down until something else checks in, and there is no separate self-check type."""
    return [
        {
            "key": "internet",
            "name": "Internet reachable",
            "type": "internet",
            "cfg": {},
            "about": "a few big DNS servers",
        },
        {
            "key": "gateway",
            "name": "Router/gateway",
            "type": "ping",
            "cfg": {"host": gateway or ""},
            "about": f"ping {gateway}" if gateway else "",
        },
        {
            "key": "self",
            "name": "This MeshHound",
            "type": "tcp",
            "cfg": {"host": "127.0.0.1", "port": web_port},
            "about": f"its web port, 127.0.0.1:{web_port}",
        },
    ]
