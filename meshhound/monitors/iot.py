"""Checks for home-automation and network gear: an MQTT topic and an SNMP value.

Both protocols are spoken directly, with the standard library only, instead of through paho-mqtt, aiomqtt or pysnmp.
MeshHound has to fit on a 512 MB Pi Zero 2 W and in a small install, and these checks need very little of each
protocol: MQTT 3.1.1 CONNECT, SUBSCRIBE, read one PUBLISH, DISCONNECT; and one SNMP v1/v2c GetRequest over UDP.
pysnmp alone is several megabytes and pulls in more packages. A client written here costs a few hundred lines,
nothing to install and nothing to build on armv7.

The mqtt monitor only ever reads. The packet helpers here are shared with mqtt_out.py, which publishes monitor
states for Home Assistant. SNMPv3 (users, authentication, encryption) isn't supported.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import ssl
import time
from typing import Any

from . import Ctx, Result, _ms
from .net import Refused, _children, _close, _failed, _host, _tlv, validate_port
from .web import _MISSING, _tls, as_text, compare, lookup, parse_path

# --- MQTT topic -------------------------------------------------------------------------------
MAX_PACKET = 256 * 1024  # a status message is small; don't read megabytes into memory on a Pi
CONNACK_CODES = {
    1: "connection refused by broker (unsupported protocol version)",
    2: "connection refused by broker (client ID rejected)",
    3: "connection refused by broker (server unavailable)",
    4: "connection refused by broker (bad username or password)",
    5: "connection refused by broker (not authorized)",
}


def _mqtt_str(text: str) -> bytes:
    raw = text.encode()
    return len(raw).to_bytes(2, "big") + raw


def _packet(kind: int, body: bytes) -> bytes:
    """Fixed header (packet type and flags, then the variable-length "remaining length") and the body."""
    n, size = len(body), bytearray()
    while True:
        n, digit = divmod(n, 128)
        size.append(digit | (0x80 if n else 0))
        if not n:
            return bytes([kind]) + bytes(size) + body


async def _read_packet(r: asyncio.StreamReader) -> tuple[int, bytes]:
    """(first byte, body) of the next packet from the broker."""
    first = (await r.readexactly(1))[0]
    size, shift = 0, 0
    for _ in range(4):
        b = (await r.readexactly(1))[0]
        size += (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
    else:
        raise Refused("broker sent a malformed packet")
    if size > MAX_PACKET:
        raise Refused(f"message larger than {MAX_PACKET // 1024} KB")
    return first, await r.readexactly(size)


def connect_packet(
    client_id: str, username: str, password: str, keepalive: int = 60, will: tuple[str, bytes] | None = None
) -> bytes:
    """CONNECT with a clean session. `will` (topic, payload) is published retained by the broker, QoS 1, if the
    connection is lost without a DISCONNECT."""
    flags = 0x02  # clean session: nothing is kept on the broker after this check
    payload = _mqtt_str(client_id)
    if will:
        flags |= 0x04 | 0x08 | 0x20  # will flag, will QoS 1, will retain
        payload += _mqtt_str(will[0]) + len(will[1]).to_bytes(2, "big") + will[1]
    if username or password:  # MQTT 3.1.1 allows a password only with a user name
        flags |= 0x80
        payload += _mqtt_str(username)
    if password:
        flags |= 0x40
        payload += _mqtt_str(password)
    return _packet(0x10, _mqtt_str("MQTT") + bytes([4, flags]) + keepalive.to_bytes(2, "big") + payload)


def subscribe_packet(topic: str, packet_id: int = 1) -> bytes:
    return _packet(0x82, packet_id.to_bytes(2, "big") + _mqtt_str(topic) + b"\x00")  # QoS 0


def publish_packet(topic: str, payload: bytes, retain: bool = False, packet_id: int = 0) -> bytes:
    """PUBLISH at QoS 0, or QoS 1 when a packet ID is given."""
    head = 0x30 | (0x02 if packet_id else 0) | int(retain)
    return _packet(head, _mqtt_str(topic) + (packet_id.to_bytes(2, "big") if packet_id else b"") + payload)


def parse_publish(first: int, body: bytes) -> tuple[str, bytes]:
    """(topic, payload) of a PUBLISH packet."""
    n = int.from_bytes(body[:2], "big")
    topic = body[2 : 2 + n].decode(errors="replace")
    start = 2 + n + (2 if (first >> 1) & 3 else 0)  # QoS 1 and 2 carry a packet ID
    return topic, body[start:]


def validate_topic(topic: str) -> None:
    levels = topic.split("/")
    if not topic or "\0" in topic or len(topic.encode()) > 65535:
        raise ValueError("Topic: use a topic like home/ups/status; + and # are wildcards")
    for i, level in enumerate(levels):
        if ("#" in level and (level != "#" or i != len(levels) - 1)) or ("+" in level and level != "+"):
            raise ValueError("Topic: + must fill a whole level, and # must be the whole last level")


def validate_mqtt(cfg: dict) -> None:
    validate_port(cfg)
    cfg["topic"] = (cfg.get("topic") or "").strip()
    validate_topic(cfg["topic"])
    if cfg.get("json_path"):
        parse_path(cfg["json_path"])


async def _first_message(
    r: asyncio.StreamReader, w: asyncio.StreamWriter, cfg: dict, stage: list[str]
) -> tuple[str, bytes]:
    w.write(connect_packet(f"meshhound-{secrets.token_hex(2)}", cfg.get("username") or "", cfg.get("password") or ""))
    await w.drain()
    first, body = await _read_packet(r)
    if first >> 4 != 2 or len(body) < 2:
        raise Refused("not an MQTT broker (no CONNACK)")
    if body[1]:
        raise Refused(CONNACK_CODES.get(body[1], f"connection refused by broker (code {body[1]})"))
    w.write(subscribe_packet(cfg["topic"]))
    await w.drain()
    stage[0] = "subscribed"
    while True:  # the broker may send SUBACK, retained messages, PINGRESP ... in any order; skip what isn't wanted
        first, body = await _read_packet(r)
        if first >> 4 == 9 and len(body) >= 3 and body[2] == 0x80:
            raise Refused(f"broker refused the subscription to {cfg['topic']}"[:120])
        if first >> 4 == 3:
            return parse_publish(first, body)


async def check_mqtt(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """Subscribe to a topic and judge the first message (a retained one counts)."""
    host, topic = _host(cfg), (cfg.get("topic") or "").strip()
    use_tls = bool(cfg.get("tls"))
    port = int(cfg.get("port") or (8883 if use_tls else 1883))
    tls = _tls(not cfg.get("ignore_tls")) if use_tls else None
    stage = ["connecting"]
    t0 = time.monotonic()
    w = None
    try:
        async with asyncio.timeout(timeout):
            r, w = await asyncio.open_connection(host, port, ssl=tls, server_hostname=host if tls else None)
            got, payload = await _first_message(r, w, cfg, stage)
        ms = _ms(t0)
    except TimeoutError:
        if stage[0] == "subscribed":
            return Result(False, None, f"no message on {topic} within {timeout:g} s"[:120])
        return Result(False, None, "timeout")
    except asyncio.IncompleteReadError:
        return Result(False, None, "broker closed the connection")
    except (OSError, ssl.SSLError, Refused) as e:
        return _failed(e)
    finally:
        if w is not None:
            if stage[0] == "subscribed":
                try:
                    w.write(b"\xe0\x00")  # DISCONNECT, sent as the connection closes
                except Exception:  # the connection is going away anyway
                    pass
            await _close(w)
    text = payload.decode(errors="replace")
    value: Any = text
    shown = got
    if path := (cfg.get("json_path") or "").strip():
        try:
            value = lookup(json.loads(text), parse_path(path))
        except (ValueError, RecursionError):
            return Result(False, ms, f"message on {got} isn't JSON"[:120])
        if value is _MISSING:
            return Result(False, ms, f"{path} not found in the message on {got}"[:120])
        shown = f"{got} {path}"
    shown = f"{shown} = {as_text(value)[:60]}"
    op, expected = cfg.get("operator") or "==", (cfg.get("expected") or "").strip()
    if not expected or compare(value, op, expected):
        return Result(True, ms, shown[:150])
    return Result(False, ms, f"{shown}, expected {'' if op == '==' else op + ' '}{expected}"[:150])


# --- SNMP GET ---------------------------------------------------------------------------------
SNMP_VERSIONS = ("v2c", "v1")
_OID = re.compile(r"\.?([0-2])\.(\d{1,9})((?:\.\d{1,10})*)")
# application tags of RFC 2578 and the v2c exceptions of RFC 3416
IP_ADDRESS, COUNTER32, GAUGE32, TIMETICKS, OPAQUE, COUNTER64 = 0x40, 0x41, 0x42, 0x43, 0x44, 0x46
EXCEPTIONS = {0x80: "no such object", 0x81: "no such instance", 0x82: "end of MIB view"}
ERRORS = {1: "answer too big", 2: "no such name", 3: "bad value", 4: "read-only", 5: "general error"}


class Missing(Exception):
    """The agent answered, but has no value at that OID."""


def validate_oid(text: str) -> str:
    text = (text or "").strip()
    m = _OID.fullmatch(text)
    if not m or (m.group(1) != "2" and int(m.group(2)) >= 40) or any(int(a) >= 2**32 for a in text.split(".")[1:]):
        raise ValueError("OID: use dotted numbers, like 1.3.6.1.2.1.1.3.0")
    return text.lstrip(".")


def validate_snmp(cfg: dict) -> None:
    validate_port(cfg)
    cfg["oid"] = validate_oid(cfg.get("oid") or "")
    if len((cfg.get("community") or "").encode()) > 255:
        raise ValueError("Community: use 255 characters or fewer")


def _ber(tag: int, body: bytes) -> bytes:
    n = len(body)
    size = (
        bytes([n])
        if n < 128
        else bytes([0x80 | ((n.bit_length() + 7) // 8)]) + n.to_bytes((n.bit_length() + 7) // 8, "big")
    )
    return bytes([tag]) + size + body


def ber_int(v: int, tag: int = 0x02) -> bytes:
    return _ber(tag, v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big", signed=True))


def ber_oid(oid: str) -> bytes:
    arcs = [int(a) for a in oid.split(".")]
    out = bytearray()
    for arc in [40 * arcs[0] + arcs[1], *arcs[2:]]:
        chunk = [arc & 0x7F]
        while arc := arc >> 7:
            chunk.append(0x80 | (arc & 0x7F))
        out += bytes(reversed(chunk))
    return _ber(0x06, bytes(out))


def get_request(oid: str, community: str, version: str, request_id: int) -> bytes:
    """An SNMP GetRequest for one OID."""
    binds = _ber(0x30, _ber(0x30, ber_oid(oid) + b"\x05\x00"))
    body = ber_int(request_id) + ber_int(0) + ber_int(0) + binds
    return _ber(0x30, ber_int(0 if version == "v1" else 1) + _ber(0x04, community.encode()) + _ber(0xA0, body))


def _oid_text(raw: bytes) -> str:
    arcs, n = [], 0
    for b in raw:
        n = (n << 7) | (b & 0x7F)
        if not b & 0x80:
            arcs.append(n)
            n = 0
    if not arcs:
        return ""
    first = arcs[0]
    return ".".join(str(a) for a in [min(first // 40, 2), first - 40 * min(first // 40, 2), *arcs[1:]])


def _octets(raw: bytes) -> str:
    """Text when it reads as text (some agents end it with a NUL), else hex bytes like a MAC address."""
    try:
        text = raw.rstrip(b"\0").decode()
    except UnicodeDecodeError:
        text = None
    if text is not None and all(c.isprintable() or c in "\t\r\n" for c in text):
        return text.rstrip("\r\n")
    return ":".join(f"{b:02x}" for b in raw)


def decode_value(tag: int, raw: bytes) -> Any:
    """A varbind's value as Python: int, text, a dotted OID or IP, or None. Raises Missing for the v2c exceptions."""
    if tag in EXCEPTIONS:
        raise Missing(EXCEPTIONS[tag])
    if tag == 0x02:
        return int.from_bytes(raw, "big", signed=True)
    if tag in (COUNTER32, GAUGE32, TIMETICKS, COUNTER64):
        return int.from_bytes(raw, "big")
    if tag == 0x04 or tag == OPAQUE:
        return _octets(raw)
    if tag == 0x06:
        return _oid_text(raw)
    if tag == IP_ADDRESS:
        return ".".join(str(b) for b in raw)
    if tag == 0x05:
        return None
    raise ValueError(f"unknown value type 0x{tag:02x}")


def parse_response(data: bytes) -> tuple[int, int, str, int, Any]:
    """(request id, error status, OID, value tag, value) of an SNMP response. Raises ValueError if it can't be read."""
    try:
        tag, start, end = _tlv(data, 0)
        version, community, pdu = _children(data, start, end)[:3]
        if tag != 0x30 or version[0] != 0x02 or community[0] != 0x04 or pdu[0] != 0xA2:
            raise ValueError("not an SNMP response")
        rid, status, _index, binds = _children(data, pdu[1], pdu[2])[:4]
        bind = _children(data, binds[1], binds[2])[0]
        oid, value = _children(data, bind[1], bind[2])[:2]
    except (IndexError, ValueError) as e:
        raise ValueError(f"unreadable answer ({e})") from None
    number = int.from_bytes(data[rid[1] : rid[2]], "big", signed=True)
    error = int.from_bytes(data[status[1] : status[2]], "big")
    return number, error, _oid_text(data[oid[1] : oid[2]]), value[0], data[value[1] : value[2]]


class _Answer(asyncio.DatagramProtocol):
    def __init__(self, request_id: int):
        self.request_id = request_id
        self.answer: asyncio.Future = asyncio.get_running_loop().create_future()
        self.unreadable = ""

    def datagram_received(self, data: bytes, addr) -> None:
        try:
            parsed = parse_response(data)
        except ValueError as e:
            self.unreadable = str(e)
            return
        if parsed[0] == self.request_id and not self.answer.done():  # anything else is a stray or late answer
            self.answer.set_result(parsed)

    def error_received(self, exc: Exception) -> None:  # e.g. ICMP port unreachable
        if not self.answer.done():
            self.answer.set_exception(exc)


def uptime_text(ticks: int) -> str:
    secs = ticks // 100
    d, h, m = secs // 86400, secs % 86400 // 3600, secs % 3600 // 60
    return " ".join(p for p in (f"{d} d" if d else "", f"{h} h" if d or h else "", f"{m} min") if p)


async def check_snmp(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """One GetRequest over UDP, sent again once halfway through the timeout in case a datagram was lost."""
    try:
        oid = validate_oid(cfg.get("oid") or "")
    except ValueError as e:
        return Result(False, None, str(e))
    request_id = 1 + secrets.randbelow(2**31 - 2)
    packet = get_request(oid, cfg.get("community") or "public", cfg.get("version") or "v2c", request_id)
    loop = asyncio.get_running_loop()
    t0 = time.monotonic()
    transport = None
    try:
        async with asyncio.timeout(timeout):
            transport, proto = await loop.create_datagram_endpoint(
                lambda: _Answer(request_id), remote_addr=(_host(cfg), int(cfg.get("port") or 161))
            )
            transport.sendto(packet)
            done, _ = await asyncio.wait([proto.answer], timeout=timeout / 2)
            if not done:
                transport.sendto(packet)
            _rid, error, got_oid, tag, raw = await proto.answer
    except TimeoutError:
        why = proto.unreadable if transport else ""
        return Result(False, None, f"no answer: {why}"[:120] if why else "no answer (check the community string)")
    except OSError as e:
        return _failed(e)
    finally:
        if transport:
            transport.close()
    ms = _ms(t0)
    if error:
        return Result(False, ms, f"{oid}: {ERRORS.get(error, f'error {error}')}"[:120])
    try:
        value = decode_value(tag, raw)
    except Missing as e:
        return Result(False, ms, f"{got_oid or oid}: {e}"[:120])
    except ValueError as e:
        return Result(False, ms, str(e))
    shown = f"{got_oid or oid} = {as_text(value)[:60]}"
    if tag == TIMETICKS:
        shown += f" (up {uptime_text(value)})"
    op, expected = cfg.get("operator") or "==", (cfg.get("expected") or "").strip()
    if not expected or compare(value, op, expected):
        return Result(True, ms, shown[:150])
    return Result(False, ms, f"{shown}, expected {'' if op == '==' else op + ' '}{expected}"[:150])
