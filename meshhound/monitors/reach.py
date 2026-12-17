"""Reaching hosts: IPv4 only, IPv6 only or either; a chosen DNS server; and the internet check's captive-portal test."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time

import httpx

from .. import plain
from . import Field, Result, _ms, parse_anchor

FAMILIES = ("Any", "IPv4 only", "IPv6 only")
_AF = {"IPv4 only": socket.AF_INET, "IPv6 only": socket.AF_INET6}

FAMILY_FIELD = Field(
    "family",
    "Address family",
    "select",
    "Any",
    options=FAMILIES,
    help="Any uses whatever the host resolves to. IPv4 or IPv6 only use that kind of address, and the monitor is "
    "down when the host has none.",
)


def family(cfg: dict) -> int:
    """socket.AF_INET, AF_INET6, or AF_UNSPEC (0) for Any and for monitors saved before the option existed."""
    return _AF.get(cfg.get("family") or "", socket.AF_UNSPEC)


def literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address when host is an IP literal (an IPv6 zone like %eth0 is allowed), else None."""
    try:
        return ipaddress.ip_address(host.partition("%")[0])
    except ValueError:
        return None


def mismatch(host: str, fam: int) -> str | None:
    """A plain reason when host is an IP literal of the other family; None otherwise. Needs no lookup."""
    ip = literal(host)
    if fam and ip and ip.version != (6 if fam == socket.AF_INET6 else 4):
        return f"{host} isn't an {_name(fam)} address"
    return None


async def why_no_address(host: str, fam: int) -> str | None:
    """After a lookup in one family failed: a plain reason when the host has addresses, just not of that family.
    None when it doesn't resolve at all (the caller's usual message fits then). Only runs after a failure."""
    if not fam:
        return None
    if literal(host):
        return mismatch(host, fam)
    try:
        await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return None
    return f"{host} has no {_name(fam)} address"


def _name(fam: int) -> str:
    return "IPv6" if fam == socket.AF_INET6 else "IPv4"


# --- DNS server ------------------------------------------------------------------------
BAD_SERVER = "DNS server: use an IP address, optionally with :port (IPv6 in brackets, like [2606:4700:4700::1111]:53)"


def dns_servers(text: str) -> list[tuple[str, int]]:
    """'192.168.1.1', '192.168.1.1:5353', '[fd00::53]:53' or a bare IPv6 address, comma separated -> (ip, port)."""
    out = []
    for item in (text or "").split(","):
        if not item.strip():
            continue
        try:
            host, port = parse_anchor(item)
        except ValueError:
            raise ValueError(BAD_SERVER) from None
        if not literal(host):
            raise ValueError(BAD_SERVER)
        out.append((host, port))
    return out


def validate_dns(cfg: dict) -> None:
    dns_servers(cfg.get("server") or "")


# --- captive portals ----------------------------------------------------------------------
PORTAL_MODES = ("off", "also", "instead")
PORTAL_URL = "http://connectivitycheck.gstatic.com/generate_204"


def validate_internet(cfg: dict) -> None:
    url = (cfg.get("portal_url") or "").strip()
    if (cfg.get("portal_check") or "off") != "off" and not url.startswith(("http://", "https://")):
        raise ValueError("HTTP 204 URL: use an http:// or https:// address")


async def check_portal(url: str, timeout: float) -> Result:
    """Up only on HTTP 204. A captive portal or a proxy answers with a login page (200) or a redirect instead.
    Redirects aren't followed: the first answer is the one that tells."""
    from .web import _tls  # web.py imports this module

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(
            verify=_tls(True), timeout=timeout, follow_redirects=False, headers={"User-Agent": "MeshHound"}
        ) as c:
            r = await c.get(url)
    except httpx.TimeoutException:
        return Result(False, None, "HTTP 204 check: timeout")
    except httpx.HTTPError as e:
        return Result(False, None, f"HTTP 204 check: {plain.explain(e)}"[:120])
    if r.status_code != 204:
        return Result(
            False, _ms(t0), f"A captive portal or proxy answered instead of the internet (HTTP {r.status_code})"
        )
    return Result(True, _ms(t0), "HTTP 204 check passed")
