"""Setup wizard (T-214): the steps after the admin account, and the helpers its pages need."""

from __future__ import annotations

import asyncio
import socket
import struct

from ..i18n import N_, _
from ..radio import links

STEPS = ("radio", "channel", "target", "monitors", "done")
TITLES = {  # translated where they're shown
    "radio": N_("Connect your radio"),
    "channel": N_("Private alert channel"),
    "target": N_("Where should alerts go?"),
    "monitors": N_("Suggested monitors"),
    "done": N_("All set"),
}
FINISHED = ("done", "skipped")  # setup_step values that hide the "Finish setup" banner
PATHS = {f"/setup/{s}" for s in STEPS}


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


async def serial_ports() -> list[dict]:
    """USB serial devices that look like a radio, for the port field's suggestions: ``{path, device, label}``."""
    return await links.serial_ports()


def suggestions(gateway: str | None, web_port: int) -> list[dict]:
    """The monitors offered on the monitors step. "This MeshHound" is a TCP check on its own web port: a push
    monitor would be down until something else checks in, and there is no separate self-check type. The names are in
    the page's language, and a ticked one is added under that name."""
    return [
        {
            "key": "internet",
            "name": _("Internet reachable"),
            "type": "internet",
            "cfg": {},
            "about": _("a few big DNS servers"),
        },
        {
            "key": "gateway",
            "name": _("Router/gateway"),
            "type": "ping",
            "cfg": {"host": gateway or ""},
            "about": _("ping %(host)s", host=gateway) if gateway else "",
        },
        {
            "key": "self",
            "name": _("This MeshHound"),
            "type": "tcp",
            "cfg": {"host": "127.0.0.1", "port": web_port},
            "about": _("its web port, 127.0.0.1:%(port)s", port=web_port),
        },
    ]
