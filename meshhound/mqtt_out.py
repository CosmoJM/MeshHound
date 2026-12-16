"""Publish monitor and radio states to an MQTT broker, with Home Assistant MQTT discovery (T-311).

One long-lived connection, kept by its own task, using the small MQTT 3.1.1 client in monitors/iot.py. Checks
and alerts never wait for it: a change only updates `retained` and `_dirty` (topic -> payload), and the
connection task sends what is dirty when it can. Everything is published retained at QoS 1, so a broker or Home
Assistant that restarts still has the latest state. On every (re)connect all topics are published again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import ssl
import time
from typing import TYPE_CHECKING, Any

from . import __version__
from .monitors.iot import CONNACK_CODES, _read_packet, connect_packet, parse_publish, publish_packet, subscribe_packet
from .monitors.net import Refused, _close, _failed
from .monitors.web import _tls
from .vault import VaultError

if TYPE_CHECKING:
    from .core import Hub

log = logging.getLogger("meshhound.mqtt")

KEEPALIVE = 60  # seconds; a PINGREQ goes out after half of this without other traffic
TIMEOUT = 10.0  # connect, CONNACK and each write
ATTR_EVERY = 60.0  # attributes of one monitor at most this often, unless its state changed
BACKOFF = (2, 5, 10, 30, 60, 120)  # seconds between tries after a failure; the last one repeats


def iso(ts: float | None) -> str | None:
    return dt.datetime.fromtimestamp(ts, dt.UTC).isoformat(timespec="seconds") if ts else None


def battery_pct(mv: Any) -> int | None:
    """Rough charge of a single Li-ion cell: 3.0 V empty, 4.2 V full."""
    return max(0, min(100, round((mv - 3000) / 12))) if isinstance(mv, int | float) and mv > 0 else None


def _topic_base(text: str, default: str, what: str) -> str:
    text = (text or "").strip().strip("/") or default
    if any(c in text for c in "+#\0") or len(text) > 100:
        raise ValueError(f"{what}: use letters, digits and /, without + or #")
    return text


def clean_settings(f: dict, old: dict, vault) -> dict:
    """The MQTT settings from the Settings form. A blank password keeps the saved one."""
    tls = bool(f.get("tls"))
    try:
        port = int(f.get("port") or (8883 if tls else 1883))
    except ValueError:
        port = 0
    if not 0 < port < 65536:
        raise ValueError("Port: use 1 to 65535")
    host = (f.get("host") or "").strip().removeprefix("[").removesuffix("]")
    if f.get("enabled") and not host:
        raise ValueError("Broker: enter the broker's host name or IP address")
    password = old.get("password", "")
    if f.get("password"):
        password = vault.seal(str(f["password"]))
    elif f.get("clear_password"):
        password = ""
    return {
        "enabled": bool(f.get("enabled")),
        "host": host[:253],
        "port": port,
        "tls": tls,
        "insecure": bool(f.get("insecure")),
        "username": (f.get("username") or "").strip()[:100],
        "password": password,
        "base": _topic_base(f.get("base", ""), "meshhound", "Base topic"),
        "client_id": (f.get("client_id") or "").strip()[:64],
        "discovery": bool(f.get("discovery")),
        "prefix": _topic_base(f.get("prefix", ""), "homeassistant", "Discovery prefix"),
    }


async def open_session(cfg: dict, client_id: str, will: tuple[str, bytes] | None = None):
    """Connect and log in: (reader, writer) once the broker accepted. Raises OSError, ssl.SSLError, Refused..."""
    host = cfg["host"]
    tls = _tls(not cfg.get("insecure")) if cfg.get("tls") else None
    r, w = await asyncio.wait_for(
        asyncio.open_connection(host, int(cfg["port"]), ssl=tls, server_hostname=host if tls else None), TIMEOUT
    )
    try:
        w.write(connect_packet(client_id, cfg.get("username") or "", cfg.get("password") or "", KEEPALIVE, will))
        await asyncio.wait_for(w.drain(), TIMEOUT)
        first, body = await asyncio.wait_for(_read_packet(r), TIMEOUT)
        if first >> 4 != 2 or len(body) < 2:
            raise Refused("not an MQTT broker (no CONNACK)")
        if body[1]:
            raise Refused(CONNACK_CODES.get(body[1], f"connection refused by broker (code {body[1]})"))
    except BaseException:
        await _close(w)
        raise
    return r, w


def why(e: BaseException) -> str:
    if isinstance(e, asyncio.IncompleteReadError | ConnectionResetError):
        return "broker closed the connection"
    return _failed(e).msg or type(e).__name__


async def try_connect(cfg: dict) -> str:
    """Try to connect and log in with these settings (password already opened): '' if it worked, else why not."""
    try:
        _, w = await open_session(cfg, cfg.get("client_id") or "meshhound-test")
    except (OSError, ssl.SSLError, Refused, TimeoutError, asyncio.IncompleteReadError) as e:
        return why(e)
    w.write(b"\xe0\x00")  # DISCONNECT
    await _close(w)
    return ""


class Publisher:
    def __init__(self, hub: Hub):
        self.hub = hub
        self.cfg: dict = {}  # the settings in use, password opened; empty while off
        self.state, self.error, self.since = "off", "", None
        self.attempt, self.retry_at = 0, None
        self.retained: dict[str, bytes] = {}  # what the broker should hold
        self._dirty: dict[str, bytes] = {}  # still to send; b"" clears a retained topic
        self._attr_at: dict[int, float] = {}
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._w: asyncio.StreamWriter | None = None
        self._pid = 0
        self._logged = ""

    # --- settings and lifecycle ---------------------------------------------------------------------
    async def configure(self) -> None:
        """(Re)start from the saved settings."""
        await self.stop()
        s = await self.hub.db.settings()
        cfg = dict(s.get("mqtt") or {})
        if not cfg.get("enabled") or not cfg.get("host"):
            return
        try:
            cfg["password"] = self.hub.db.vault.open(cfg.get("password") or "")
        except VaultError:
            self.state, self.error = "error", "saved password can't be read; enter it again"
            return
        self.node = f"meshhound_{s.get('instance_id') or 'x'}"
        self.device = {
            "identifiers": [self.node],
            "name": s.get("instance_name") or "MeshHound",
            "model": "MeshHound",
            "manufacturer": "MeshHound",
            "sw_version": __version__,
        }
        cfg["client_id"] = cfg.get("client_id") or self.node.replace("_", "-")
        self.cfg, self.state = cfg, "connecting"
        self._task = asyncio.create_task(self._run(), name="mqtt")

    async def stop(self) -> None:
        if self._task:
            if self._w and self.state == "connected":  # say goodbye: the will is only sent on a lost connection
                try:
                    self._w.write(self._publish(f"{self.cfg['base']}/status", b"offline") + b"\xe0\x00")
                    await asyncio.wait_for(self._w.drain(), 2)
                except Exception:  # the connection is going away anyway
                    pass
            # On Python 3.11, asyncio.wait_for can swallow a cancel that arrives just as what it waits for finishes,
            # so cancel until the task is really done.
            while not self._task.done():
                self._task.cancel()
                await asyncio.wait({self._task}, timeout=1)
            await asyncio.gather(self._task, return_exceptions=True)
        self._task, self.cfg = None, {}
        self.retained.clear()
        self._dirty.clear()
        self.state, self.error, self.retry_at = "off", "", None

    def status(self) -> dict:
        return {"state": self.state, "error": self.error, "since": self.since, "retry_at": self.retry_at}

    async def _set_state(self, state: str, error: str = "") -> None:
        self.state, self.error = state, error
        text = f"connected to {self.cfg['host']}:{self.cfg['port']}" if state == "connected" else error
        if text != self._logged:  # one event per change, not one per retry
            self._logged = text
            await self.hub.db.log("mqtt", text, "info" if state == "connected" else "warn")

    # --- what is published --------------------------------------------------------------------------
    def _set(self, topic: str, payload: Any) -> bool:
        """Mark a retained topic to be sent if its payload changed; None clears it. True if it changed."""
        if payload is None:
            self.retained.pop(topic, None)
            self._dirty[topic] = b""
        else:
            raw = (payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))).encode()
            if self.retained.get(topic) == raw:
                return False
            self.retained[topic] = self._dirty[topic] = raw
        self._wake.set()
        return True

    def _discovery(self, component: str, obj: str, cfg: dict | None) -> None:
        topic = f"{self.cfg['prefix']}/{component}/{self.node}/{obj}/config"
        if cfg is None:
            self._set(topic, None)
        if cfg is None or not self.cfg.get("discovery"):
            return
        base = self.cfg["base"]
        self._set(
            topic,
            cfg
            | {
                "unique_id": f"{self.node}_{obj}",
                "availability_topic": f"{base}/status",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": self.device,
            },
        )

    def monitor_result(self, m: dict, status: str, since: float | None, checked: float | None, ms, msg) -> None:
        """A check was recorded (called from Hub.record; never waits)."""
        if not self.cfg:
            return
        window = self.hub.maintenance_for(m)
        state = "paused" if m.get("paused") else "maintenance" if window and window != "muted" else status
        topic = f"{self.cfg['base']}/monitor/{m['id']}"
        changed = self._set(f"{topic}/state", state or "pending")
        now = time.monotonic()
        if changed or now - self._attr_at.get(m["id"], -ATTR_EVERY) >= ATTR_EVERY:
            self._attr_at[m["id"]] = now
            attrs = {"name": m["name"], "type": m["type"], "last_check": iso(checked), "ms": ms, "message": msg}
            self._set(f"{topic}/attributes", attrs | {"since": iso(since)})

    async def monitor_changed(self, mid: int) -> None:
        """A monitor was added, edited, paused, resumed or deleted."""
        if not self.cfg:
            return
        m = await self.hub.db.one(
            "SELECT m.*, s.status, s.since, s.last_check, s.last_ms, s.last_msg FROM monitors m "
            "LEFT JOIN monitor_state s ON s.monitor_id=m.id WHERE m.id=?",
            (mid,),
        )
        topic = f"{self.cfg['base']}/monitor/{mid}"
        if m is None:  # deleted: take its retained topics and its Home Assistant entity away
            self._set(f"{topic}/state", None)
            self._set(f"{topic}/attributes", None)
            self._discovery("binary_sensor", str(mid), None)
            self._attr_at.pop(mid, None)
            return
        self._attr_at.pop(mid, None)
        self.monitor_result(m, m["status"] or "pending", m["since"], m["last_check"], m["last_ms"], m["last_msg"])
        self._discovery(
            "binary_sensor",
            str(mid),
            {
                "name": m["name"],
                "device_class": "connectivity",
                "state_topic": f"{topic}/state",
                "value_template": "{{ {'up': 'ON', 'down': 'OFF'}.get(value, 'None') }}",
                "json_attributes_topic": f"{topic}/attributes",
            },
        )

    def radio_changed(self) -> None:
        if not self.cfg:
            return
        r = self.hub.radio.status()
        heard = max((n.get("last_heard") or 0 for n in self.hub.nodes.values()), default=0)
        base = f"{self.cfg['base']}/radio"
        self._set(f"{base}/state", r.get("state") or "off")
        keys = ("type", "name", "model", "firmware", "protocol", "error")
        attrs = {k: r.get(k) for k in keys} | {"battery": battery_pct(r.get("battery_mv"))}
        self._set(f"{base}/attributes", attrs | {"battery_mv": r.get("battery_mv"), "last_heard": iso(heard)})

    def _radio_discovery(self) -> None:
        base = f"{self.cfg['base']}/radio"
        common = {"json_attributes_topic": f"{base}/attributes"}
        self._discovery(
            "binary_sensor",
            "radio",
            common
            | {
                "name": "Radio",
                "device_class": "connectivity",
                "state_topic": f"{base}/state",
                "value_template": "{{ 'ON' if value == 'connected' else 'OFF' }}",
            },
        )
        attrs = {"state_topic": f"{base}/attributes", "entity_category": "diagnostic"}
        self._discovery(
            "sensor",
            "radio_battery",
            attrs
            | {"name": "Radio battery", "device_class": "battery", "unit_of_measurement": "%"}
            | {"state_class": "measurement", "value_template": "{{ value_json.battery }}"},
        )
        self._discovery(
            "sensor",
            "radio_last_heard",
            attrs
            | {"name": "Mesh last heard", "device_class": "timestamp"}
            | {"value_template": "{{ value_json.last_heard }}"},
        )

    async def _sync_all(self) -> None:
        """Mark every topic to be sent again (after a connect); clears still waiting are kept."""
        self._dirty = {t: v for t, v in self._dirty.items() if not v}
        self.retained.clear()
        self._attr_at.clear()
        for row in await self.hub.db.all("SELECT id FROM monitors ORDER BY id"):
            await self.monitor_changed(row["id"])
        self.radio_changed()
        self._radio_discovery()

    def _resend_discovery(self) -> None:
        for topic, raw in self.retained.items():
            if topic.startswith(self.cfg["prefix"] + "/") and topic.endswith("/config"):
                self._dirty[topic] = raw
        self._wake.set()

    # --- the connection -----------------------------------------------------------------------------
    def _publish(self, topic: str, payload: bytes) -> bytes:
        self._pid = self._pid % 65535 + 1
        return publish_packet(topic, payload, retain=True, packet_id=self._pid)

    async def _run(self) -> None:
        while True:
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await self._set_state("error", why(e))
            finally:
                if self._w:
                    await _close(self._w)
                    self._w = None
            wait = BACKOFF[min(self.attempt, len(BACKOFF) - 1)]
            self.attempt += 1
            self.retry_at = time.time() + wait
            await asyncio.sleep(wait)

    async def _session(self) -> None:
        cfg, base = self.cfg, self.cfg["base"]
        r, self._w = await open_session(cfg, cfg["client_id"], will=(f"{base}/status", b"offline"))
        w = self._w
        self.attempt, self.retry_at, self.since = 0, None, time.time()
        await self._set_state("connected")
        if cfg.get("discovery"):  # Home Assistant's birth message: send discovery again when it (re)starts
            w.write(subscribe_packet(f"{cfg['prefix']}/status"))
        await self._sync_all()
        self._set(f"{base}/status", "online")
        heard = sent = radio_at = time.monotonic()

        async def read() -> None:
            nonlocal heard
            try:
                while True:
                    first, body = await _read_packet(r)
                    heard = time.monotonic()
                    if first >> 4 == 3 and parse_publish(first, body)[1].strip() == b"online":
                        self._resend_discovery()
            finally:
                self._wake.set()

        reader = asyncio.create_task(read(), name="mqtt-read")
        try:
            while True:
                self._wake.clear()  # before reading _dirty, so a change made meanwhile wakes the next wait
                if reader.done():
                    reader.result()
                    raise Refused("broker closed the connection")
                now = time.monotonic()
                if now - radio_at >= ATTR_EVERY:  # battery and last heard change without a status event
                    radio_at = now
                    self.radio_changed()
                if self._dirty:
                    batch, self._dirty = self._dirty, {}
                    w.write(b"".join(self._publish(t, p) for t, p in batch.items()))
                    sent = now
                elif now - sent >= KEEPALIVE / 2:
                    w.write(b"\xc0\x00")  # PINGREQ
                    sent = now
                async with asyncio.timeout(TIMEOUT):  # unlike wait_for on 3.11, never swallows a cancel
                    await w.drain()
                if now - heard > KEEPALIVE * 1.5:
                    raise Refused("broker stopped answering")
                try:
                    async with asyncio.timeout(5):
                        await self._wake.wait()
                except TimeoutError:
                    pass
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
