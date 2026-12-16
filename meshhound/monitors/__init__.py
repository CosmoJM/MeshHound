"""Monitor types. Each check is `async def check(cfg, timeout, ctx) -> Result`.

FIELDS describes each type's settings, so the web form and the Uptime Kuma importer stay generic.
"""

from __future__ import annotations

import asyncio
import functools
import re
import shutil
import socket
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from . import icmp


@dataclass
class Result:
    ok: bool
    ms: float | None = None
    msg: str = ""


@dataclass
class Field:
    name: str
    label: str
    kind: str = "text"  # text | int | bool | select | textarea | secret (stored encrypted, never shown again)
    default: Any = ""
    help: str = ""
    options: tuple = ()
    required: bool = False


class Ctx:
    """What checks may read from the running app (filled in by the scheduler)."""

    def __init__(
        self,
        last_push: Callable[[int], float | None] = lambda _id: None,
        radio_contacts: Callable[[], dict] = dict,
        monitor_id: int = 0,
        interval: int = 60,
        mesh_node: Callable[[str], dict | None] = lambda _pk: None,
        listening_since: float | None = None,
    ):
        self.last_push = last_push
        self.radio_contacts = radio_contacts
        self.monitor_id = monitor_id
        self.interval = interval
        self.mesh_node = mesh_node  # full public key -> {"last_heard": ..., "snr": ...} from MeshHound's own radio
        self.listening_since = listening_since  # when the radio link came up


def _ms(t0: float) -> float:
    return round((time.monotonic() - t0) * 1000, 1)


# --- ping ---------------------------------------------------------------------
_PING_TIME = re.compile(r"time[=<]([\d.]+)\s*ms")


async def check_ping(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """ICMP echo: unprivileged ICMP socket first (no subprocess, no root), then the ping command."""
    host = cfg["host"].strip().removeprefix("[").removesuffix("]")
    if not re.fullmatch(r"[A-Za-z0-9:][A-Za-z0-9.\-:%]*", host):
        return Result(False, None, "invalid host")
    try:
        family, addr = await icmp.resolve(host)
    except OSError:
        return Result(False, None, "can't resolve host")
    try:
        ms = await icmp.ping(family, addr, timeout)
    except icmp.NotAllowed:
        return await _ping_command(addr, family, timeout)
    except OSError as e:
        return Result(False, None, (e.strerror or type(e).__name__)[:120])
    return Result(True, ms, "reply") if ms is not None else Result(False, None, "no reply")


NO_PING = (
    "can't ping: ICMP not allowed for MeshHound and no ping command (see Troubleshooting); or use a TCP port monitor"
)


async def _ping_command(addr: str, family: int, timeout: float) -> Result:
    ping = shutil.which("ping")
    if not ping:
        return Result(False, None, NO_PING)
    wait = max(1, int(timeout))
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        ping,
        *(["-6"] if family == socket.AF_INET6 else []),
        "-c",
        "1",
        "-W",
        str(wait),
        "-n",
        "--",
        addr,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout + 2)
    except TimeoutError:
        proc.kill()
        return Result(False, None, "timeout")
    text = out.decode(errors="replace")
    if proc.returncode == 0:
        m = _PING_TIME.search(text)
        return Result(True, float(m.group(1)) if m else _ms(t0), "reply")
    if "permission" in text.lower() or "operation not permitted" in text.lower():
        return Result(False, None, NO_PING)
    last = text.strip().splitlines()[-1] if text.strip() else "no reply"
    return Result(False, None, "no reply" if "100% packet loss" in text or "0 received" in text else last[:120])


# --- tcp ------------------------------------------------------------------------
async def check_tcp(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    t0 = time.monotonic()
    try:
        host = cfg["host"].strip().removeprefix("[").removesuffix("]")
        _, w = await asyncio.wait_for(asyncio.open_connection(host, int(cfg["port"])), timeout)
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return Result(True, _ms(t0), "port open")
    except TimeoutError:
        return Result(False, None, "timeout")
    except OSError as e:
        return Result(False, None, (e.strerror or type(e).__name__)[:120])


# --- http -----------------------------------------------------------------------
def _status_ok(code: int, spec: str) -> bool:
    for part in (spec or "200-399").split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            if int(lo) <= code <= int(hi):
                return True
        elif part and int(part) == code:
            return True
    return False


@functools.cache
def _tls(verify: bool) -> ssl.SSLContext:
    """One TLS context for all HTTP checks, with or without certificate checks.

    A new HTTP client otherwise builds its own context and loads the CA bundle into it (about 1.4 MB of native
    memory each), so with many checks due at once the process grows by hundreds of megabytes. Contexts are safe to
    share: per-connection state lives in the connection, not the context.
    """
    return httpx.create_ssl_context(verify=verify)


async def check_http(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    url = cfg["url"].strip()
    verify = not cfg.get("ignore_tls")
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(
            verify=_tls(verify), timeout=timeout, follow_redirects=True, headers={"User-Agent": "MeshHound"}
        ) as c:
            r = await c.request(cfg.get("method") or "GET", url)
    except httpx.TimeoutException:
        return Result(False, None, "timeout")
    except httpx.HTTPError as e:
        msg = str(e) or type(e).__name__
        return Result(False, None, msg[:120])
    ms = _ms(t0)
    if not _status_ok(r.status_code, cfg.get("status_codes", "")):
        return Result(False, ms, f"HTTP {r.status_code}")
    kw = (cfg.get("keyword") or "").strip()
    if kw:
        found = kw in r.text
        if found == bool(cfg.get("keyword_invert")):
            return Result(False, ms, f"keyword {'found' if found else 'missing'}")
    days = int(cfg.get("tls_expiry_days") or 0)
    if days and url.startswith("https://") and verify:
        left = await _tls_days_left(url, timeout)
        if left is not None and left < days:
            return Result(False, ms, f"TLS cert expires in {left} days")
    return Result(True, ms, f"HTTP {r.status_code}")


async def _tls_days_left(url: str, timeout: float) -> int | None:
    host = httpx.URL(url).host
    port = httpx.URL(url).port or 443
    try:
        _, w = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=_tls(True), server_hostname=host), timeout
        )
        cert = w.get_extra_info("peercert")
        w.close()
        exp = ssl.cert_time_to_seconds(cert["notAfter"])
        return int((exp - time.time()) // 86400)
    except Exception:
        return None


# --- dns ------------------------------------------------------------------------
async def check_dns(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    import dns.asyncresolver
    import dns.exception

    res = dns.asyncresolver.Resolver(configure=not cfg.get("server"))
    if cfg.get("server"):
        res.nameservers = [s.strip() for s in cfg["server"].split(",") if s.strip()]
    res.lifetime = timeout
    t0 = time.monotonic()
    try:
        ans = await res.resolve(cfg["hostname"].strip(), cfg.get("record") or "A")
    except dns.exception.DNSException as e:
        return Result(False, None, (type(e).__name__)[:120])
    values = sorted(a.to_text() for a in ans)
    expect = (cfg.get("expect") or "").strip()
    if expect and expect not in values:
        return Result(False, _ms(t0), f"got {', '.join(values)[:80]}")
    return Result(True, _ms(t0), ", ".join(values)[:120])


# --- internet -------------------------------------------------------------------
DEFAULT_ANCHORS = "1.1.1.1:53, 8.8.8.8:53, 9.9.9.9:53"


def parse_anchor(a: str) -> tuple[str, int]:
    """'1.1.1.1:53', 'dns.example.com', '[2606:4700:4700::1111]:53' or a bare IPv6 address; port 53 by default."""
    a = a.strip()
    if a.startswith("["):
        host, _, rest = a[1:].partition("]")
        port = rest.removeprefix(":") or "53"
    elif a.count(":") > 1:  # bare IPv6 address, no port
        host, port = a, "53"
    else:
        host, _, port = a.partition(":")
        port = port or "53"
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"bad anchor '{a}': use host:port, or [IPv6]:port")
    return host, int(port)


async def check_internet(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    try:
        anchors = [parse_anchor(a) for a in (cfg.get("anchors") or DEFAULT_ANCHORS).split(",") if a.strip()]
    except ValueError as e:
        return Result(False, None, str(e))
    need = max(1, int(cfg.get("min_ok") or 1))
    results = await asyncio.gather(*(check_tcp({"host": h, "port": p}, timeout, ctx) for h, p in anchors))
    good = [r for r in results if r.ok]
    if len(good) >= need:
        return Result(True, min(r.ms for r in good), f"{len(good)}/{len(anchors)} anchors reachable")
    return Result(False, None, f"only {len(good)}/{len(anchors)} anchors reachable")


# --- push / heartbeat -----------------------------------------------------------
async def check_push(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    last = ctx.last_push(ctx.monitor_id)
    grace = int(cfg.get("grace") or ctx.interval)
    if last is None:
        return Result(False, None, "no check-in yet")
    age = time.time() - last
    if age <= grace:
        return Result(True, None, f"checked in {int(age)} s ago")
    return Result(False, None, f"no check-in for {int(age // 60)} min")


# --- MeshCore node last heard ---------------------------------------------------
async def check_mesh_node(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """Down when MeshHound hasn't heard the node for `max_minutes` of listening.

    "Heard" is MeshHound's own clock: when its radio received an advert, a path update or a message from the node.
    The advert's own timestamp comes from the node's clock, which can be wrong or zero. Time when the radio link was
    down doesn't count, since nothing could be heard then.
    """
    key = (cfg.get("node") or "").strip().lower()
    contacts = ctx.radio_contacts()
    if not contacts or ctx.listening_since is None:
        return Result(False, None, "radio not connected")
    pk = next(
        (p for p, c in contacts.items() if p.lower().startswith(key) or (c.get("adv_name") or "").lower() == key),
        None,
    )
    if pk is None:
        return Result(False, None, "node not in radio's contacts")
    now = time.time()
    heard = (ctx.mesh_node(pk.lower()) or {}).get("last_heard")
    limit = int(cfg.get("max_minutes") or 180)
    quiet = (now - max(heard or 0, ctx.listening_since)) / 60  # minutes of listening without hearing it
    ago = f"last heard {int((now - heard) / 60)} min ago" if heard else "not heard yet"
    if quiet > limit:
        return Result(
            False, None, ago if heard and heard >= ctx.listening_since else f"{ago}; listening {int(quiet)} min"
        )
    if heard and heard >= ctx.listening_since:
        return Result(True, None, f"heard {int((now - heard) / 60)} min ago")
    return Result(True, None, f"{ago}; radio connected {int(quiet)} min ago, waiting for an advert")


TYPES: dict[str, dict] = {
    "ping": {
        "label": "Ping (ICMP)",
        "check": check_ping,
        "fields": [Field("host", "Host or IP", required=True, help="IPv4 or IPv6, for example 192.168.1.1 or ::1.")],
    },
    "tcp": {
        "label": "TCP port",
        "check": check_tcp,
        "fields": [Field("host", "Host or IP", required=True), Field("port", "Port", "int", 443, required=True)],
    },
    "http": {
        "label": "Website / HTTP(S)",
        "check": check_http,
        "fields": [
            Field("url", "URL", required=True, default="https://"),
            Field("method", "Method", "select", "GET", options=("GET", "HEAD")),
            Field("status_codes", "Accepted status codes", default="200-399"),
            Field("keyword", "Keyword (optional)", help="Page must contain this text"),
            Field("keyword_invert", "Alert if keyword IS found", "bool", False),
            Field("ignore_tls", "Ignore TLS/certificate errors", "bool", False),
            Field("tls_expiry_days", "Alert when certificate expires within (days, 0 = off)", "int", 14),
        ],
    },
    "dns": {
        "label": "DNS record",
        "check": check_dns,
        "fields": [
            Field("hostname", "Hostname to look up", required=True),
            Field("record", "Record type", "select", "A", options=("A", "AAAA", "CNAME", "MX", "TXT", "NS")),
            Field("server", "DNS server (optional)", help="e.g. 1.1.1.1; blank = system resolver"),
            Field("expect", "Expected value (optional)"),
        ],
    },
    "internet": {
        "label": "Internet reachable",
        "check": check_internet,
        "fields": [
            Field(
                "anchors",
                "Anchors (host:port, comma separated)",
                default=DEFAULT_ANCHORS,
                help="IPv6 addresses go in brackets, for example [2606:4700:4700::1111]:53.",
            ),
            Field("min_ok", "How many must answer", "int", 1),
        ],
    },
    "push": {
        "label": "Push / heartbeat",
        "check": check_push,
        "fields": [Field("grace", "Down if no check-in for (seconds, blank = interval)", "int", "")],
    },
    "mesh_node": {
        "label": "MeshCore node last heard",
        "check": check_mesh_node,
        "fields": [
            Field("node", "Node name or public-key prefix", required=True),
            Field("max_minutes", "Down if not heard for (minutes)", "int", 180),
        ],
    },
}

CHECKS: dict[str, Callable[[dict, float, Ctx], Awaitable[Result]]] = {k: v["check"] for k, v in TYPES.items()}


def secret_fields(mtype: str) -> list[str]:
    """Names of a type's settings that are stored encrypted and never shown again (passwords, tokens)."""
    return [f.name for f in TYPES.get(mtype, {}).get("fields", ()) if f.kind == "secret"]


def clean_config(mtype: str, form: dict) -> dict:
    """Coerce form values to the field kinds; raise ValueError for missing required fields."""
    out = {}
    for f in TYPES[mtype]["fields"]:
        raw = form.get(f.name, "")
        if f.kind == "secret":
            # kept exactly as typed (spaces may matter); the web layer seals it and checks "required"
            out[f.name] = "" if raw is None else str(raw)
            continue
        if f.kind == "bool":
            out[f.name] = raw in (True, "1", "on", "true", "yes")
            continue
        raw = str(raw).strip() if raw is not None else ""
        if f.required and not raw:
            raise ValueError(f"{f.label} is required")
        if f.kind == "int":
            if raw == "":
                out[f.name] = f.default if f.default != "" else None
            else:
                try:
                    out[f.name] = int(raw)
                except ValueError:
                    raise ValueError(f"{f.label} must be a whole number") from None
        elif f.kind == "select" and raw and f.options and raw not in f.options:
            raise ValueError(f"{f.label}: pick one of {', '.join(f.options)}")
        else:
            out[f.name] = raw or (f.default if not f.required else raw)
    return out
