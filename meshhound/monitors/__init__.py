"""Monitor types. Each check is `async def check(cfg, timeout, ctx) -> Result`.

FIELDS describes each type's settings, so the web form and the Uptime Kuma importer stay generic.
"""

from __future__ import annotations

import asyncio
import errno
import re
import shutil
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .. import plain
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
    want = family(cfg)
    try:
        fam, addr = await icmp.resolve(host, want)
    except OSError:
        return Result(False, None, await why_no_address(host, want) or "can't resolve host")
    r = await _ping(cfg, fam, addr, timeout)
    if not r.ok and r.msg == "no reply" and (port := await _open_port(addr, min(1.0, timeout))):
        return Result(
            False,
            None,
            f"no reply to ping, but TCP port {port} answers: ICMP looks blocked. Use a TCP monitor on port {port}.",
        )
    return r


async def _ping(cfg: dict, family: int, addr: str, timeout: float) -> Result:
    packets = max(1, min(10, int(cfg.get("packets") or 1)))
    if packets > 1:
        return await _ping_many(cfg, family, addr, timeout, packets)
    try:
        ms = await icmp.ping(family, addr, timeout)
    except icmp.NotAllowed:
        r = await _ping_command(addr, family, timeout)
        return _judge(cfg, 1, 1, r.ms) if r.ok else r
    except OSError as e:
        return _os_failed(e)
    return _judge(cfg, 1, 1, ms) if ms is not None else Result(False, None, "no reply")


ICMP_BLOCKED = "Ping isn't allowed on this system (ICMP blocked). Use a TCP monitor on a port the host listens on."
PROBE_PORTS = (443, 80, 22)  # tried when a ping gets no reply, at most once an hour for each address
_probed: dict[str, tuple[float, int | None]] = {}


def _os_failed(e: OSError) -> Result:
    if e.errno in (errno.EPERM, errno.EACCES):  # sending refused: a firewall's OUTPUT rule or a sandbox
        return Result(False, None, ICMP_BLOCKED)
    return Result(False, None, plain.explain(e, 120))


async def _open_port(addr: str, timeout: float) -> int | None:
    """A common TCP port that accepts a connection on a host that didn't answer ping, which means ICMP is blocked
    on the way, not that the host is down. Cached for an hour, so a host that is really down isn't probed every
    check."""
    now = time.monotonic()
    if (seen := _probed.get(addr)) and now - seen[0] < 3600:
        return seen[1]

    async def one(port: int) -> int | None:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(addr, port), timeout)
        except (OSError, TimeoutError):
            return None
        w.close()
        return port

    found = next((p for p in await asyncio.gather(*(one(p) for p in PROBE_PORTS)) if p), None)
    if len(_probed) > 1000:
        _probed.clear()
    _probed[addr] = (now, found)
    return found


def _ping_limits(cfg: dict) -> None:
    if not 1 <= (1 if cfg.get("packets") is None else cfg["packets"]) <= 10:
        raise ValueError("Packets per check: use 1 to 10")
    if not 0 <= (100 if cfg.get("max_loss") is None else cfg["max_loss"]) <= 100:
        raise ValueError("Packet loss: use 0 to 100 %")
    if (cfg.get("max_avg_ms") or 0) < 0:
        raise ValueError("Average reply time: use 0 or more")


def _judge(cfg: dict, sent: int, got: int, avg: float | None) -> Result:
    """Up or down from how many replies came back and their average time, against the monitor's limits."""
    if not got or avg is None:
        return Result(False, None, "no reply")
    avg = round(avg, 2)
    loss = round(100 * (sent - got) / sent)
    most = 100 if cfg.get("max_loss") is None else cfg["max_loss"]
    if loss > most:
        return Result(False, avg, f"{loss}% packet loss ({got}/{sent} replies)")
    slowest = cfg.get("max_avg_ms") or 0
    if slowest and avg > slowest:
        return Result(False, avg, f"slow: {avg:g} ms average (limit {slowest} ms)")
    return Result(True, avg, "reply" if sent == 1 else f"{got}/{sent} replies, {avg:g} ms average")


async def _ping_many(cfg: dict, family: int, addr: str, timeout: float, packets: int) -> Result:
    """Several echo requests a little apart (not a burst routers may rate-limit), all within the timeout."""
    gap = min(1.0, timeout / (2 * packets))

    async def one(i: int) -> float | None:
        await asyncio.sleep(i * gap)
        return await icmp.ping(family, addr, timeout - i * gap)

    tasks = [asyncio.create_task(one(i)) for i in range(packets)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        if any(isinstance(t.exception(), icmp.NotAllowed) for t in done):  # stop the rest and use the command
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return await _ping_command(addr, family, timeout, packets, cfg)
        res = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for t in tasks:
            t.cancel()
    rtts = [r for r in res if isinstance(r, float)]
    if not rtts and (err := next((r for r in res if isinstance(r, OSError)), None)):
        return _os_failed(err)
    if not rtts and (err := next((r for r in res if isinstance(r, BaseException)), None)):
        raise err
    return _judge(cfg, packets, len(rtts), sum(rtts) / len(rtts) if rtts else None)


NO_PING = (
    "Ping isn't allowed on this system (ICMP blocked) and there's no ping command (see Troubleshooting). "
    "Use a TCP port monitor on a port the host listens on."
)


_PING_SUMMARY = re.compile(r"(\d+) packets transmitted, (\d+) (?:packets )?received")
_PING_AVG = re.compile(r"= [\d.]+/([\d.]+)/")


async def _ping_command(addr: str, family: int, timeout: float, packets: int = 1, cfg: dict | None = None) -> Result:
    ping = shutil.which("ping")
    if not ping:
        return Result(False, None, NO_PING)
    wait = max(1, int(timeout))
    # several packets: 0.2 s apart at least (the shortest gap ping allows without root), ending by the timeout
    many = ["-i", f"{max(0.2, min(1.0, timeout / (2 * packets))):.1f}", "-w", str(wait)] if packets > 1 else []
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        ping,
        *(["-6"] if family == socket.AF_INET6 else []),
        "-c",
        str(packets),
        *many,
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
    if packets > 1 and (m := _PING_SUMMARY.search(text)):
        avg = _PING_AVG.search(text)
        return _judge(cfg or {}, int(m.group(1)) or packets, int(m.group(2)), float(avg.group(1)) if avg else None)
    if proc.returncode == 0:
        m = _PING_TIME.search(text)
        return Result(True, float(m.group(1)) if m else _ms(t0), "reply")
    if "permission" in text.lower() or "operation not permitted" in text.lower():
        return Result(False, None, ICMP_BLOCKED)
    last = text.strip().splitlines()[-1] if text.strip() else "no reply"
    return Result(False, None, "no reply" if "100% packet loss" in text or "0 received" in text else last[:120])


# --- tcp ------------------------------------------------------------------------
async def check_tcp(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    host = cfg["host"].strip().removeprefix("[").removesuffix("]")
    want = family(cfg)
    if why := mismatch(host, want):
        return Result(False, None, why)
    t0 = time.monotonic()
    try:
        _, w = await asyncio.wait_for(
            asyncio.open_connection(host, int(cfg["port"]), **({"family": want} if want else {})), timeout
        )
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return Result(True, _ms(t0), "port open")
    except TimeoutError:
        return Result(False, None, "timeout")
    except socket.gaierror as e:
        return Result(False, None, await why_no_address(host, want) or (e.strerror or "can't resolve host")[:120])
    except OSError as e:
        return Result(False, None, plain.explain(e, 120))


# --- dns ------------------------------------------------------------------------
DNS_REASONS = {
    "NXDOMAIN": "that name doesn't exist (NXDOMAIN)",
    "NoAnswer": "the name exists but has no record of that type",
    "NoNameservers": "no DNS server could answer (they failed or refused)",
    "YXDOMAIN": "the name is too long",
    "LifetimeTimeout": "no answer: the DNS server didn't respond in time",
}


async def check_dns(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """Look a record up with the system resolver, or ask the given servers directly (UDP, TCP when the answer is
    truncated)."""
    import dns.asyncresolver
    import dns.exception
    import dns.nameserver
    import dns.resolver

    try:
        servers = dns_servers(cfg.get("server") or "")
    except ValueError as e:
        return Result(False, None, str(e))
    res = dns.asyncresolver.Resolver(configure=not servers)
    if servers:
        res.nameservers = [dns.nameserver.Do53Nameserver(ip, port) for ip, port in servers]
    res.lifetime = timeout
    t0 = time.monotonic()
    try:
        ans = await res.resolve(cfg["hostname"].strip(), cfg.get("record") or "A")
    except dns.resolver.LifetimeTimeout:
        return Result(False, None, f"no answer from {cfg['server'].strip()[:80]}" if servers else "timeout")
    except dns.exception.DNSException as e:
        return Result(False, None, DNS_REASONS.get(type(e).__name__, "the DNS lookup failed"))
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
    mode = cfg.get("portal_check") or "off"  # monitors saved before the option existed: off
    url = (cfg.get("portal_url") or PORTAL_URL).strip()
    if mode == "instead":
        return await check_portal(url, timeout)
    try:
        anchors = [parse_anchor(a) for a in (cfg.get("anchors") or DEFAULT_ANCHORS).split(",") if a.strip()]
    except ValueError as e:
        return Result(False, None, str(e))
    need = max(1, int(cfg.get("min_ok") or 1))
    jobs = [check_tcp({"host": h, "port": p}, timeout, ctx) for h, p in anchors]
    results = await asyncio.gather(*jobs, *([check_portal(url, timeout)] if mode == "also" else []))
    web = results.pop() if mode == "also" else None
    good = [r for r in results if r.ok]
    if len(good) < need:
        return Result(False, None, f"only {len(good)}/{len(anchors)} anchors reachable")
    if web and not web.ok:
        return web
    tail = "; HTTP 204 check passed" if web else ""
    return Result(True, min(r.ms for r in good), f"{len(good)}/{len(anchors)} anchors reachable{tail}")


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
HEX_RE = re.compile(r"[0-9a-f]{8,64}")
KEY_FOR_PASSWORD = 12  # hex characters of the public key a password may be sent to, at the least


def find_node(cfg: dict, ctx: Ctx, for_password: bool = False) -> str | Result:
    """The full public key of the configured node, or a failed Result saying why not.

    A key prefix (8+ hex characters) matches keys only. A name must belong to exactly one contact: names are free
    text, so anyone can take one. A password is only ever sent to a node set by key (`for_password`)."""
    key = (cfg.get("node") or "").strip().lower()
    contacts = ctx.radio_contacts()
    if not contacts or ctx.listening_since is None:
        return Result(False, None, "the radio isn't connected")
    if HEX_RE.fullmatch(key):
        hits = [p for p in contacts if p.lower().startswith(key)]
    else:
        if for_password:
            return Result(
                False,
                None,
                "to send its password safely, set this monitor to the node's public key (at least the first "
                f"{KEY_FOR_PASSWORD} characters, shown on the Nodes page), not its name",
            )
        hits = [p for p, c in contacts.items() if (c.get("adv_name") or "").strip().lower() == key]
    if for_password and len(key) < KEY_FOR_PASSWORD:
        return Result(False, None, f"enter at least the first {KEY_FOR_PASSWORD} characters of the node's public key")
    if len(hits) > 1:
        return Result(False, None, f"{len(hits)} nodes match '{key}': enter more of the node's public key")
    return hits[0].lower() if hits else Result(False, None, "that node isn't saved on the radio")


# Minutes without hearing a node before it counts as down, when the monitor leaves it blank. Repeaters and room
# servers flood an advert only every 12 hours by default, so they get 13 hours; companions advertise more often.
SILENCE_MINUTES = 180
SILENCE_MINUTES_INFRA = 780
INFRA_TYPES = (2, 3)  # MeshCore contact types: 2 repeater, 3 room server


def default_silence(contact: dict) -> int:
    return SILENCE_MINUTES_INFRA if contact.get("type") in INFRA_TYPES else SILENCE_MINUTES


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
    pk = find_node(cfg, ctx, for_password=bool(cfg.get("password")))
    if isinstance(pk, Result):
        return pk
    if ctx.node_status is None:
        return Result(False, None, "the radio isn't connected")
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
    limit = int(cfg.get("max_minutes") or default_silence(ctx.radio_contacts().get(pk) or {}))
    quiet = (now - max(heard or 0, ctx.listening_since)) / 60  # minutes of listening without hearing it
    ago = f"last heard {int((now - heard) / 60)} min ago" if heard else "not heard yet"
    if quiet > limit:
        return Result(
            False, None, ago if heard and heard >= ctx.listening_since else f"{ago}; listening {int(quiet)} min"
        )
    if heard and heard >= ctx.listening_since:
        return Result(True, None, f"heard {int((now - heard) / 60)} min ago")
    return Result(True, None, f"{ago}; radio connected {int(quiet)} min ago, waiting for an advert")


from .iot import SNMP_VERSIONS, check_mqtt, check_snmp, validate_mqtt, validate_snmp  # noqa: E402
from .net import (  # noqa: E402  (these build on Result, Field and Ctx above)
    MAIL_PROTOCOLS,
    check_domain,
    check_mail,
    check_tls_cert,
    validate_domain,
    validate_port,
)
from .reach import (  # noqa: E402
    FAMILY_FIELD,
    PORTAL_MODES,
    PORTAL_URL,
    check_portal,
    dns_servers,
    family,
    mismatch,
    validate_dns,
    validate_internet,
    why_no_address,
)
from .services import (  # noqa: E402
    DOCKER_SOCKET,
    HA_URL,
    check_docker,
    check_homeassistant,
    check_nut,
    validate_docker,
    validate_homeassistant,
    validate_nut,
)
from .web import (  # noqa: E402
    OPERATORS,
    REQUEST_FIELDS,
    check_http,
    check_json_query,
    validate_json_query,
    validate_request,
)

TYPES: dict[str, dict] = {
    "ping": {
        "label": "Ping (ICMP)",
        "check": check_ping,
        "validate": _ping_limits,
        "fields": [
            Field("host", "Host or IP", required=True, help="IPv4 or IPv6, for example 192.168.1.1 or ::1."),
            FAMILY_FIELD,
            Field("packets", "Packets per check (1 to 10)", "int", 1),
            Field("max_loss", "Down if more packets than this are lost (%, 100 = off)", "int", 100),
            Field("max_avg_ms", "Down if the average reply takes longer than (ms, 0 = off)", "int", 0),
        ],
    },
    "tcp": {
        "label": "TCP port",
        "check": check_tcp,
        "fields": [
            Field("host", "Host or IP", required=True),
            Field("port", "Port", "int", 443, required=True),
            FAMILY_FIELD,
        ],
    },
    "http": {
        "label": "Website / HTTP(S)",
        "check": check_http,
        "validate": validate_request,
        "fields": [
            Field("url", "URL", required=True, default="https://"),
            REQUEST_FIELDS[0],
            Field("status_codes", "Accepted status codes", default="200-399"),
            Field("keyword", "Keyword (optional)", help="Page must contain this text"),
            Field("keyword_invert", "Alert if keyword IS found", "bool", False),
            Field("ignore_tls", "Ignore TLS/certificate errors", "bool", False),
            Field("tls_expiry_days", "Alert when certificate expires within (days, 0 = off)", "int", 14),
            FAMILY_FIELD,
            *REQUEST_FIELDS[1:],
        ],
    },
    "json_query": {
        "label": "HTTP(S) JSON query",
        "check": check_json_query,
        "validate": validate_json_query,
        "fields": [
            Field("url", "URL", required=True, default="https://"),
            Field(
                "json_path",
                "JSON path",
                required=True,
                help="Keys and [index], for example data.items[0].status or $.data.status.",
            ),
            Field("operator", "Condition", "select", "==", options=OPERATORS),
            Field("expected", "Expected value", help="Numbers compare as numbers; contains also matches a list item."),
            REQUEST_FIELDS[0],
            Field("status_codes", "Accepted status codes", default="200-399"),
            Field("ignore_tls", "Ignore TLS/certificate errors", "bool", False),
            FAMILY_FIELD,
            *REQUEST_FIELDS[1:],
        ],
    },
    "tls_cert": {
        "label": "TLS certificate expiry",
        "check": check_tls_cert,
        "validate": validate_port,
        "fields": [
            Field("host", "Host or IP", required=True),
            Field("port", "Port", "int", 443, required=True),
            Field(
                "server_name",
                "Server name (SNI, optional)",
                help="Blank = the host. Set it when you connect by IP but the certificate is for a name, like nas.local.",
            ),
            Field("warn_days", "Down when it expires within (days)", "int", 14),
            Field(
                "ignore_trust",
                "Ignore trust errors (self-signed)",
                "bool",
                False,
                help="Still read the expiry date when the certificate isn't trusted or is for another name.",
            ),
            Field(
                "starttls",
                "STARTTLS",
                "select",
                "none",
                options=("none", *MAIL_PROTOCOLS),
                help="For mail ports that start in plain text: smtp on 25 or 587, imap on 143, pop3 on 110.",
            ),
            FAMILY_FIELD,
        ],
    },
    "mail": {
        "label": "Mail server (SMTP/IMAP/POP3)",
        "check": check_mail,
        "validate": validate_port,
        "fields": [
            Field("host", "Host or IP", required=True),
            Field("protocol", "Protocol", "select", "smtp", options=MAIL_PROTOCOLS),
            Field(
                "port",
                "Port (blank = the usual one)",
                "int",
                "",
                help="smtp 25, imap 143, pop3 110; with implicit TLS 465, 993, 995. Mail submission is usually 587.",
            ),
            Field(
                "tls",
                "TLS",
                "select",
                "none",
                options=("none", "implicit", "starttls"),
                help="implicit: TLS from the start (465, 993, 995). starttls: a plain greeting, then TLS.",
            ),
            Field("ignore_tls", "Ignore TLS/certificate errors", "bool", False),
            Field("expect", "Greeting must contain (optional)", help="For example the server's name or ESMTP."),
        ],
    },
    "domain": {
        "label": "Domain expiry (RDAP)",
        "check": check_domain,
        "validate": validate_domain,
        "default_interval": 86400,  # registration dates change rarely, and the public RDAP service limits lookups
        "min_interval": 3600,
        "default_timeout": 20,
        "fields": [
            Field("domain", "Domain", required=True, help="The registered name, for example example.com."),
            Field("warn_days", "Down when it expires within (days)", "int", 30),
        ],
    },
    "docker": {
        "label": "Docker container",
        "check": check_docker,
        "validate": validate_docker,
        "fields": [
            Field("container", "Container name or ID", required=True),
            Field(
                "docker_host",
                "Docker socket or URL",
                default=DOCKER_SOCKET,
                help="The socket mounted into MeshHound, or a TCP address like http://192.168.1.20:2375 (a socket "
                "proxy). See the guide before you mount the socket.",
            ),
            Field("require_healthy", "Down unless its health check says healthy", "bool", True),
        ],
    },
    "homeassistant": {
        "label": "Home Assistant entity",
        "check": check_homeassistant,
        "validate": validate_homeassistant,
        "fields": [
            Field("url", "Home Assistant URL", required=True, default=HA_URL),
            Field(
                "token",
                "Long-lived access token",
                "secret",
                required=True,
                help="Make one on your Home Assistant profile page, under Security. Stored encrypted.",
            ),
            Field("entity_id", "Entity ID", required=True, help="For example sensor.ups_load or binary_sensor.door."),
            Field("operator", "Condition", "select", "==", options=OPERATORS),
            Field(
                "expected",
                "Expected state (blank = any state but unavailable)",
                help="For example on, home, or a number. Numbers compare as numbers.",
            ),
            Field("ignore_tls", "Ignore TLS/certificate errors", "bool", False),
        ],
    },
    "nut": {
        "label": "UPS (Network UPS Tools)",
        "check": check_nut,
        "validate": validate_nut,
        "fields": [
            Field("host", "NUT server (upsd) host or IP", required=True),
            Field("port", "Port", "int", 3493, required=True),
            Field("ups", "UPS name", default="ups", help="As in upsc ups@host; upsc -l lists them."),
            Field("username", "Username (optional)", help="Only if your upsd doesn't allow anonymous reads."),
            Field("password", "Password (optional)", "secret", help="Stored encrypted."),
            Field("min_runtime", "Down when battery runtime is below (minutes, 0 = off)", "int", 5),
            Field("on_battery", "Down when it runs on battery", "bool", True),
        ],
    },
    "mqtt": {
        "label": "MQTT topic",
        "check": check_mqtt,
        "validate": validate_mqtt,
        "fields": [
            Field("host", "Broker host or IP", required=True),
            Field("port", "Port (blank = 1883, or 8883 with TLS)", "int", ""),
            Field(
                "topic",
                "Topic",
                required=True,
                help="For example home/ups/status. + matches one level and # the rest. A retained message counts.",
            ),
            Field("json_path", "JSON path (optional)", help="Read a value out of a JSON message, like data.state."),
            Field("operator", "Condition", "select", "==", options=OPERATORS),
            Field(
                "expected",
                "Expected value (blank = any message is up)",
                help="Numbers compare as numbers; contains matches part of the message.",
            ),
            Field("username", "Username (optional)"),
            Field("password", "Password (optional)", "secret", help="Stored encrypted."),
            Field("tls", "Use TLS", "bool", False),
            Field("ignore_tls", "Ignore TLS/certificate errors", "bool", False),
        ],
    },
    "snmp": {
        "label": "SNMP value (v1/v2c)",
        "check": check_snmp,
        "validate": validate_snmp,
        "fields": [
            Field("host", "Host or IP", required=True),
            Field("port", "Port", "int", 161, required=True),
            Field("version", "SNMP version", "select", "v2c", options=SNMP_VERSIONS, help="SNMPv3 isn't supported."),
            Field("community", "Community string", "secret", help="Blank = public. Stored encrypted."),
            Field(
                "oid",
                "OID",
                required=True,
                default="1.3.6.1.2.1.1.3.0",
                help="Dotted numbers, for example 1.3.6.1.2.1.1.3.0 (the device's uptime).",
            ),
            Field("operator", "Condition", "select", "==", options=OPERATORS),
            Field("expected", "Expected value (blank = any answer is up)", help="Numbers compare as numbers."),
        ],
    },
    "dns": {
        "label": "DNS record",
        "check": check_dns,
        "validate": validate_dns,
        "fields": [
            Field("hostname", "Hostname to look up", required=True),
            Field("record", "Record type", "select", "A", options=("A", "AAAA", "CNAME", "MX", "TXT", "NS")),
            Field(
                "server",
                "DNS server (optional)",
                help="Ask this server directly, for example 192.168.1.1, 192.168.1.1:5353 or [fd00::53]:53. "
                "Blank = the system resolver.",
            ),
            Field("expect", "Expected value (optional)"),
        ],
    },
    "internet": {
        "label": "Internet reachable",
        "check": check_internet,
        "validate": validate_internet,
        "fields": [
            Field(
                "anchors",
                "Anchors (host:port, comma separated)",
                default=DEFAULT_ANCHORS,
                help="IPv6 addresses go in brackets, for example [2606:4700:4700::1111]:53.",
            ),
            Field("min_ok", "How many must answer", "int", 1),
            Field(
                "portal_check",
                "HTTP 204 check (captive portals)",
                "select",
                "off",
                options=PORTAL_MODES,
                help="also: the anchors and the URL below must both pass. instead: only the URL. A hotel or guest "
                "network's login page answers in its place, which anchors alone can't tell.",
            ),
            Field(
                "portal_url",
                "HTTP 204 URL",
                default=PORTAL_URL,
                help="Must answer 204 No Content. It gets a request from your network every check; you can run your own "
                "instead, like http://192.168.1.10/generate_204.",
            ),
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
            Field(
                "max_minutes",
                "Down if not heard for (minutes)",
                "int",
                "",
                help="Blank = 780 (13 hours) for repeaters and room servers, which advertise every 12 hours, "
                "and 180 for other nodes.",
            ),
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
    if check := TYPES[mtype].get("validate"):
        check(out)
    return out
