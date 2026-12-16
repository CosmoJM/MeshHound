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
        node_status: Callable[..., Awaitable[tuple]] | None = None,
        last_stats: dict | None = None,
    ):
        self.last_push = last_push
        self.radio_contacts = radio_contacts
        self.monitor_id = monitor_id
        self.interval = interval
        self.mesh_node = mesh_node  # full public key -> {"last_heard": ..., "snr": ...} from MeshHound's own radio
        self.listening_since = listening_since  # when the radio link came up
        # (full public key, password, with_telemetry) -> (status, telemetry, why): asks a repeater over the mesh
        self.node_status = node_status
        self.last_stats = last_stats  # the previous health reading of this monitor's node, if any
        self.stats: dict | None = None  # set by a check that read a node's health, for the history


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
def find_node(cfg: dict, ctx: Ctx) -> str | Result:
    """The full public key of the configured node (name or key prefix), or a failed Result saying why not."""
    key = (cfg.get("node") or "").strip().lower()
    contacts = ctx.radio_contacts()
    if not contacts or ctx.listening_since is None:
        return Result(False, None, "radio not connected")
    pk = next(
        (p for p, c in contacts.items() if p.lower().startswith(key) or (c.get("adv_name") or "").lower() == key),
        None,
    )
    return pk.lower() if pk else Result(False, None, "node not in radio's contacts")


def human_uptime(secs: int) -> str:
    if secs >= 86400:
        return f"{secs // 86400} d"
    if secs >= 3600:
        return f"{secs // 3600} h"
    return f"{secs // 60} min"


def airtime_pct(st: dict, last: dict | None) -> float | None:
    """Share of time the node spent transmitting since the last reading (since it started, on the first reading or
    after a restart). meshcore_py reports both airtime and uptime in seconds."""
    up, air = st.get("uptime"), st.get("airtime")
    if not isinstance(up, int) or not isinstance(air, int) or up <= 0:
        return None
    if last and last.get("uptime") is not None and last.get("airtime") is not None and up > last["uptime"]:
        d_up, d_air = up - last["uptime"], air - last["airtime"]
        if d_air >= 0:
            return round(100 * d_air / d_up, 1)
    return round(100 * air / up, 1)


async def check_mesh_repeater(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """Ask a repeater or room server for its status over the mesh and compare it with the limits.

    Costs one request and one answer of airtime (plus a login after the node restarts), which is why this type
    checks every 15 minutes by default and never more often than every 5.
    """
    pk = find_node(cfg, ctx)
    if isinstance(pk, Result):
        return pk
    if ctx.node_status is None:
        return Result(False, None, "radio not connected")
    t0 = time.perf_counter()
    st, telemetry, why = await ctx.node_status(pk, cfg.get("password") or "", bool(cfg.get("read_telemetry")))
    ms = _ms(t0)
    if st is None:
        heard = (ctx.mesh_node(pk) or {}).get("last_heard")
        ago = f"; last heard {int((time.time() - heard) / 60)} min ago" if heard else ""
        return Result(False, None, f"{why}{ago}")
    stats = {
        "battery_mv": st.get("bat"),
        "noise_floor": st.get("noise_floor"),
        "tx_queue": st.get("tx_queue_len"),
        "uptime": st.get("uptime"),
        "airtime": st.get("airtime"),
        "airtime_pct": airtime_pct(st, ctx.last_stats),
        "last_snr": st.get("last_snr"),
        "last_rssi": st.get("last_rssi"),
        "telemetry": telemetry,
    }
    ctx.stats = stats
    problems = []
    low = cfg.get("min_battery_mv")
    if low and stats["battery_mv"] is not None and stats["battery_mv"] < low:
        problems.append(f"battery {stats['battery_mv'] / 1000:.2f} V")
    noisy = cfg.get("max_noise_floor")
    if noisy is not None and stats["noise_floor"] is not None and stats["noise_floor"] > noisy:
        problems.append(f"noise floor {stats['noise_floor']} dBm")
    busy = cfg.get("max_airtime_pct")
    if busy and stats["airtime_pct"] is not None and stats["airtime_pct"] > busy:
        problems.append(f"airtime {stats['airtime_pct']}%")
    queue = cfg.get("max_tx_queue")
    if queue and stats["tx_queue"] is not None and stats["tx_queue"] > queue:
        problems.append(f"{stats['tx_queue']} packets waiting to send")
    window = cfg.get("reboot_minutes")
    if window and stats["uptime"] is not None and stats["uptime"] < window * 60:
        problems.append(f"restarted {human_uptime(stats['uptime'])} ago")
    if problems:
        return Result(False, ms, ", ".join(problems))
    parts = []
    if stats["battery_mv"]:
        parts.append(f"{stats['battery_mv'] / 1000:.2f} V")
    if stats["noise_floor"] is not None:
        parts.append(f"noise {stats['noise_floor']} dBm")
    if stats["airtime_pct"] is not None:
        parts.append(f"airtime {stats['airtime_pct']}%")
    if stats["uptime"] is not None:
        parts.append(f"up {human_uptime(stats['uptime'])}")
    return Result(True, ms, ", ".join(parts) or "answered")


async def check_mesh_node(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """Down when MeshHound hasn't heard the node for `max_minutes` of listening.

    "Heard" is MeshHound's own clock: when its radio received an advert, a path update or a message from the node.
    The advert's own timestamp comes from the node's clock, which can be wrong or zero. Time when the radio link was
    down doesn't count, since nothing could be heard then.
    """
    pk = find_node(cfg, ctx)
    if isinstance(pk, Result):
        return pk
    now = time.time()
    heard = (ctx.mesh_node(pk) or {}).get("last_heard")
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
    "mesh_repeater": {
        "label": "MeshCore repeater health",
        "check": check_mesh_repeater,
        # each check is a request and an answer over the air: slow by default, never fast, and a failed check
        # isn't retried sooner than this either
        "default_interval": 900,
        "min_interval": 300,
        "default_timeout": 60,
        "min_timeout": 30,  # a login and a status request can each take several seconds over a few hops
        "fields": [
            Field("node", "Repeater or room server (name or public-key prefix)", required=True),
            Field(
                "password",
                "Password (blank if it has none)",
                "secret",
                help="The repeater's admin or guest password. Stored encrypted; see the guide for how to find it.",
            ),
            Field("min_battery_mv", "Down below this battery voltage (mV, 0 = off)", "int", 3500),
            Field(
                "max_noise_floor",
                "Down if the noise floor is above (dBm, blank = off)",
                "int",
                "",
                help="Usually around -110 to -120 dBm. Higher means interference near the repeater.",
            ),
            Field("max_airtime_pct", "Down if it transmits more than this share of the time (%, 0 = off)", "int", 0),
            Field("max_tx_queue", "Down if more packets than this are waiting to send (0 = off)", "int", 0),
            Field(
                "reboot_minutes",
                "Down for this long after it restarts (minutes, 0 = off)",
                "int",
                60,
                help="Keep it longer than (retries + 1) × the check interval, or a restart won't reach an alert.",
            ),
            Field("read_telemetry", "Also read its telemetry (sensors) for the history", "bool", False),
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
