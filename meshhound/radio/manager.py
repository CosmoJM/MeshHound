"""Owns the single MeshCore companion-radio connection: connect, reconnect with backoff, send, receive."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .. import plain
from ..i18n import N_
from . import compat, links
from .admin import RadioAdmin

log = logging.getLogger("meshhound.radio")
DEFAULT_CHANNELS = 8  # older firmware without a channel count in its device info
MAX_CHANNELS = 64  # sanity cap on what a device reports (MeshCore builds have 8 to 40)
# companion protocol version ("fw ver" in the device info): from 3 the radio reports its channel slots, board and
# firmware version, which MeshHound relies on; older firmware still connects but is warned about
OLDEST_KNOWN_GOOD_PROTOCOL = 3
PUBLIC_CHANNEL_KEY = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")  # MeshCore's well-known Public key


def open_channel(idx: int, name: str, secret: Any) -> bool:
    """Whether anyone can read this channel: slot 0, the Public key, or a hashtag channel (key made from its name)."""
    if idx == 0 or name.startswith("#"):
        return True
    if not isinstance(secret, bytes | bytearray) or len(secret) != 16:
        return False  # firmware didn't say: go by slot and name only
    derived = {hashlib.sha256(n.encode()).digest()[:16] for n in (name, "#" + name)}
    return bytes(secret) == PUBLIC_CHANNEL_KEY or bytes(secret) in derived


def advertised_position(lat: Any, lon: Any) -> bool:
    """Whether a node's advert carried a real position: numbers on the globe, and not 0,0 (MeshCore's "none")."""
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return False
    return -90 <= lat <= 90 and -180 <= lon <= 180 and (lat, lon) != (0, 0)


RADIO_TYPES = {  # translated where the pages show them
    "none": N_("No radio (mesh alerts disabled)"),
    "ble": N_("Bluetooth (BlueZ, most Linux boxes)"),
    "bumble": N_("Bluetooth direct over USB (old kernels, e.g. Cloud Key Gen1)"),
    "tcp": N_("Wi-Fi companion (TCP)"),
    "serial": N_("USB serial companion"),
}


# usb:<index>, usb:<vendor>:<product>, with an optional /<serial> or #<index>, or serial:<port>[,<baud>] for a UART HCI
TRANSPORT_RE = re.compile(
    r"^(?!.*\.\.)(usb:[0-9A-Za-z]{1,4}(:[0-9A-Fa-f]{4})?([/#][0-9A-Za-z]{1,32})?!?|serial:/dev/[\w./-]{1,48}(,\d{4,7})?)$"
)


def valid_bumble_transport(spec: str) -> bool:
    """A Bumble transport moniker MeshHound accepts: a USB adapter or an HCI serial port."""
    return bool(TRANSPORT_RE.fullmatch(spec or ""))


class RadioManager(RadioAdmin):
    BACKOFF = (5, 10, 20, 40, 80, 160, 300)  # seconds between tries; back to the start after a good connection
    COMMAND_TIMEOUT = 10.0  # the radio's answer to one command
    TCP_CONNECT_TIMEOUT = 30.0  # a Wi-Fi radio that is gone can leave a TCP connect hanging for minutes
    LINK_IDLE = 180.0  # after this long with nothing from the radio, ask it for its battery to see the link is alive
    PROBE_TIMEOUT = 10.0
    QUICK_DROP = 15.0  # a Bluetooth link lost this soon after connecting, twice in a row, hints at a stale pairing

    def __init__(
        self,
        on_message: Callable[[dict], Awaitable[None]] | None = None,
        on_status: Callable[[str, str], Awaitable[None]] | None = None,
        on_heard: Callable[[dict], Awaitable[None]] | None = None,
    ):
        self.cfg: dict = {"type": "none"}
        self.on_message = on_message
        self.on_status = on_status
        self.on_heard = on_heard
        self.mc = None
        self._cx = None  # reused across reconnects for bumble (keeps USB transport)
        self._task: asyncio.Task | None = None
        self._lost = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self.connected = False
        self.state = "off"
        self.last_error = ""
        self.since: float | None = None
        self.self_info: dict = {}
        self.battery_mv: int | None = None
        self.channels: list[dict] = []
        self.max_channels = DEFAULT_CHANNELS
        self.device_info: dict = {}
        self.clock: dict = {}  # what check_clock found on this connection
        self.stats: dict = {}  # the radio's own counters, read with the battery
        self.library: dict = {}  # installed meshcore version and any warning about it
        self.room_logins: dict[str, float] = {}  # room key prefix (12 hex) -> when we logged in on this link
        self.hint = ""  # what the last error means: permission, busy, missing, stale_bond (see links.classify)
        self._rx_adverts: dict[str, tuple[float, dict]] = {}  # key -> (when, RX-log advert) waiting to be confirmed
        self.attempt = 0  # failed tries since the last good connection
        self.retry_at: float | None = None
        self.address: str | None = None  # the Bluetooth radio's address once connected (for Remove pairing)
        self._last_seen = 0.0  # monotonic time of the last frame from the radio
        self._quick_drops = 0

    # --- lifecycle ---------------------------------------------------------
    async def configure(self, cfg: dict) -> None:
        await self.stop()
        self.cfg = dict(cfg or {"type": "none"})
        if self.cfg.get("type", "none") != "none":
            self._task = asyncio.create_task(self._run(), name="radio")

    STOP_WAIT = 20.0  # stop() waits this long for the connection task, then lets it go

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            done, _ = await asyncio.wait({self._task}, timeout=self.STOP_WAIT)
            if not done:
                log.warning("radio task didn't stop within %ss; leaving it", self.STOP_WAIT)
            self._task = None
        await self._teardown()
        if self._cx is not None and hasattr(self._cx, "close"):
            try:
                await self._cx.close()
            except Exception:
                pass
        self._cx = None
        self.state = "off"

    def _make_connection(self):
        from meshcore import BLEConnection, SerialConnection, TCPConnection

        c, t = self.cfg, self.cfg.get("type")
        if t == "tcp":
            return TCPConnection(c["host"], int(c.get("port") or 5000))
        if t == "serial":
            return SerialConnection(c["serial_port"], int(c.get("baud") or 115200))
        if t == "ble":
            return BLEConnection(address=c.get("address") or None, pin=c.get("pin") or None)
        if t == "bumble":
            if self._cx is None:
                from .bumble_cx import BumbleConnection

                transport = c.get("transport") or "usb:0"
                if not valid_bumble_transport(transport):
                    raise ValueError(f"not a Bluetooth adapter: {transport[:40]!r}")
                self._cx = BumbleConnection(
                    transport, address=c.get("address") or None, pin=c.get("pin") or None, keystore=self._keystore()
                )
            return self._cx
        raise ValueError(f"unknown radio type {t!r}")

    def _keystore(self) -> str:
        return os.path.join(self.cfg.get("data_dir", "."), "bumble-keys.json")

    async def _set_state(self, state: str, detail: str = "") -> None:
        changed = state != self.state
        self.state = state
        if detail:
            self.last_error = detail if state != "connected" else ""
        if changed and self.on_status:
            await self.on_status(state, detail)

    async def _run(self) -> None:
        rep = compat.check_and_log()
        self.library = {"version": rep.version, "warning": rep.warning}
        if not rep.ok:  # retrying can't help: the library has to be reinstalled
            await self._set_state("error", rep.error())
            return
        from meshcore import EventType, MeshCore

        kind = self.cfg.get("type")
        self.attempt = 0
        while True:
            await self._set_state("connecting")
            self._lost.clear()
            self.retry_at = None
            linked_at = None
            try:
                cx = self._make_connection()
                mc = MeshCore(cx, default_timeout=self.COMMAND_TIMEOUT)
                limit = self.TCP_CONNECT_TIMEOUT if kind == "tcp" else None
                async with asyncio.timeout(limit):  # not wait_for: on 3.11 it can swallow stop()'s cancel
                    res = await mc.connect()
                if res is None:
                    raise ConnectionError("radio did not answer")
                self.mc = mc
                linked_at = self._last_seen = time.monotonic()
                mc.subscribe(None, self._on_any)
                mc.subscribe(EventType.DISCONNECTED, self._on_disconnect)
                mc.subscribe(EventType.CHANNEL_MSG_RECV, self._on_rx)
                mc.subscribe(EventType.CONTACT_MSG_RECV, self._on_rx)
                for et in (
                    EventType.ADVERTISEMENT,
                    EventType.NEW_CONTACT,
                    EventType.PATH_UPDATE,
                    EventType.RX_LOG_DATA,
                ):
                    mc.subscribe(et, self._on_node_event)
                await mc.start_auto_message_fetching()
                self.self_info = dict(mc.self_info or {})
                await self.refresh()
                self.clock = await self.check_clock()
                addr = str(getattr(cx, "address", "") or "").upper()
                self.address = addr if links.MAC_RE.fullmatch(addr) else self.address
                self.connected, self.since, self.attempt = True, time.time(), 0
                self.hint = "stale_bond" if self._quick_drops >= 2 else ""  # until a link lasts
                await self._set_state("connected", f"{self.self_info.get('name', '?')}")
                await self._watch(mc)
                raise ConnectionError("link lost")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.connected = False
                await self._teardown()
                self.hint, why = await asyncio.to_thread(links.explain, kind, self.cfg, e)
                if kind in ("ble", "bumble") and not self.hint:
                    if linked_at is not None:
                        quick = time.monotonic() - linked_at < self.QUICK_DROP
                        self._quick_drops = self._quick_drops + 1 if quick else 0
                    if self._quick_drops >= 2:
                        why = "The radio drops the link right after connecting. " + links.STALE_BOND_TEXT
                        self.hint = "stale_bond"
                wait = self.BACKOFF[min(self.attempt, len(self.BACKOFF) - 1)]
                self.attempt += 1
                self.retry_at = time.time() + wait
                await self._set_state("waiting", why)
                log.warning("radio: %s; retry in %ss (attempt %s)", why, wait, self.attempt)
                await asyncio.sleep(wait)

    async def _watch(self, mc) -> None:
        """Return when the link is lost: the library noticed, or the radio stopped answering (a half-open TCP
        link after its Wi-Fi dropped sends nothing and reports nothing). Only a link that has been silent for
        LINK_IDLE is probed, with a battery read: local to the radio, nothing goes out over the mesh."""
        while not self._lost.is_set():
            idle = time.monotonic() - self._last_seen
            if idle < self.LINK_IDLE or self._send_lock.locked():
                try:
                    async with asyncio.timeout(max(self.LINK_IDLE - idle, 1.0)):
                        await self._lost.wait()
                except TimeoutError:
                    pass
                continue
            for _ in range(2):  # one lost frame isn't a lost link
                asked = time.monotonic()
                try:
                    async with asyncio.timeout(self.PROBE_TIMEOUT):
                        await mc.commands.get_bat()
                except Exception:
                    pass
                if self._last_seen >= asked:
                    break
            else:
                raise ConnectionError(f"the radio stopped answering (silent for {round(idle)} s)")

    async def _on_any(self, ev) -> None:
        self._last_seen = time.monotonic()

    async def _teardown(self) -> None:
        mc, self.mc = self.mc, None
        self.connected = False
        self.room_logins.clear()  # a room server keeps its own login list; a new link means logging in again
        if mc is not None:
            try:
                await asyncio.wait_for(mc.disconnect(), 15)
            except Exception:
                pass

    async def _on_disconnect(self, ev) -> None:
        self._lost.set()

    async def _on_rx(self, ev) -> None:
        p = dict(ev.payload or {})
        text = p.get("text", "")
        msg = {"ts": time.time(), "direction": "in", "snr": p.get("SNR"), "sent_ts": p.get("sender_timestamp")}
        if p.get("type") == "CHAN" or "channel_idx" in p:
            sender, sep, body = text.partition(": ")
            msg.update(
                kind="chan",
                channel_idx=p.get("channel_idx"),
                sender=sender if sep else "",
                text=body if sep else text,
                peer=None,
            )
        else:
            prefix = p.get("pubkey_prefix", "")
            c = self.contact_by_prefix(prefix)
            sender = (c or {}).get("adv_name", prefix)
            if p.get("txt_type") == 2 and p.get("signature"):
                # a room server passing on a post: the signature is the author's key prefix
                author = self.contact_by_prefix(p["signature"])
                sender = (author or {}).get("adv_name") or p["signature"]
                msg["room"] = True  # never run commands from it: anyone who can post there could send them
            msg.update(kind="dm", channel_idx=None, peer=prefix, sender=sender, text=text)
            if c:
                await self._heard(c["public_key"], kind="msg", snr=p.get("SNR"))
        if self.on_message:
            await self.on_message(msg)

    RX_CONFIRM = 5.0  # seconds an advert from the RX log waits for the firmware to confirm it

    async def _on_node_event(self, ev) -> None:
        """Adverts, path updates and new contacts: the node was just heard, whatever its own clock says.

        The RX log shows every packet before the firmware checks it, forged and replayed adverts included. So an
        advert seen there only counts once the firmware confirms it (its own advert or new-contact event, which
        comes only for a validly signed, newer advert); until then its signal and position just wait here."""
        p = dict(ev.payload or {})
        now = time.monotonic()
        if "payload_type" in p:  # RX log: every packet received; only adverts name their sender
            if p.get("payload_type") != 4 or not p.get("adv_key"):
                return
            self._rx_adverts = {k: v for k, v in self._rx_adverts.items() if now - v[0] < self.RX_CONFIRM}
            if len(self._rx_adverts) < 256:  # a flood of junk can't grow this
                self._rx_adverts[p["adv_key"].lower()] = (now, p)
            return
        if not p.get("public_key"):
            return
        key = p["public_key"].lower()
        kind = "path" if getattr(getattr(ev, "type", None), "name", "") == "PATH_UPDATE" else "advert"
        seen, rx = self._rx_adverts.pop(key, (0.0, None)) if kind == "advert" else (0.0, None)
        plen = p.get("out_path_len")
        info = {
            "kind": kind,
            "name": p.get("adv_name"),
            "type": p.get("type"),
            "path_len": plen if isinstance(plen, int) and plen >= 0 else None,
        }
        if rx is not None and now - seen < self.RX_CONFIRM:  # the confirmed advert's signal, hops and position
            info |= {
                "name": rx.get("adv_name") or info["name"],
                "type": rx.get("adv_type") if rx.get("adv_type") is not None else info["type"],
                "snr": rx.get("snr"),
                "rssi": rx.get("rssi"),
                "path_len": rx.get("path_len"),
                "lat": rx.get("adv_lat"),
                "lon": rx.get("adv_lon"),
            }
        await self._heard(p["public_key"], **info)

    async def _heard(self, pubkey: str, **info) -> None:
        if not self.on_heard:
            return
        c = (self.mc.contacts if self.mc else {}).get(pubkey) or {}
        info.setdefault("name", None)
        info["name"] = info["name"] or c.get("adv_name")
        info["type"] = info.get("type") if info.get("type") is not None else c.get("type")
        info.setdefault("kind", "answer")
        if info.get("lat") is None and info.get("lon") is None:  # what the node's last advert said, if anything
            info["lat"], info["lon"] = c.get("adv_lat"), c.get("adv_lon")
        if not advertised_position(info.get("lat"), info.get("lon")):
            info["lat"] = info["lon"] = None
        try:
            await self.on_heard({"public_key": pubkey.lower(), **info})
        except Exception:
            log.exception("recording a heard node")

    # --- info --------------------------------------------------------------
    async def refresh(self) -> None:
        """Re-read battery, contacts and channels from the radio."""
        mc = self.mc
        if mc is None:
            return
        try:
            r = await mc.commands.get_bat()
            if r and isinstance(r.payload, dict):
                self.battery_mv = r.payload.get("level")
            await mc.commands.get_contacts()
            await self._read_device_info(mc)
            self.stats = await self.read_stats()
            chans = []
            for i in range(self.max_channels):
                r = await mc.commands.get_channel(i)
                p = getattr(r, "payload", None) or {}
                if isinstance(p, dict) and p.get("channel_name"):
                    name = p["channel_name"]
                    chans.append({"idx": i, "name": name, "open": open_channel(i, name, p.get("channel_secret"))})
            self.channels = chans
        except Exception as e:  # keep the link; info is best-effort
            log.info("radio refresh failed: %s", e)

    async def _read_device_info(self, mc) -> None:
        """Ask the radio for its protocol version, board, firmware and channel slots (builds have 8 to 40).

        Fields depend on the protocol version: below 3 only the version itself, from 10 the path hash mode. Fields
        MeshHound doesn't know are ignored."""
        try:
            r = await mc.commands.send_device_query()
        except Exception as e:
            log.info("device query failed: %s", e)
            return
        p = getattr(r, "payload", None)
        if not isinstance(p, dict) or "fw ver" not in p:
            return
        info = {k: p.get(k) for k in ("model", "ver", "fw_build", "max_contacts", "max_channels", "path_hash_mode")}
        proto = p.get("fw ver")
        info["protocol"] = proto if isinstance(proto, int) else None
        info["warning"] = ""
        if info["protocol"] is not None and info["protocol"] < OLDEST_KNOWN_GOOD_PROTOCOL:
            info["warning"] = (
                f"This radio's firmware speaks companion protocol {proto}, older than MeshHound is known to work with "
                f"({OLDEST_KNOWN_GOOD_PROTOCOL} or later). Update the companion firmware with the MeshCore flasher."
            )
            if self.device_info.get("warning") != info["warning"]:
                log.warning("radio: %s", info["warning"])
        self.device_info = info
        n = p.get("max_channels")
        if isinstance(n, int) and 1 <= n <= MAX_CHANNELS:
            self.max_channels = n

    def contacts(self) -> dict:
        mc = self.mc
        return dict(mc.contacts) if mc is not None else {}

    def contact_by_prefix(self, prefix: str) -> dict | None:
        prefix = (prefix or "").lower()
        if not prefix:
            return None
        for pk, c in self.contacts().items():
            if pk.lower().startswith(prefix):
                return c
        return None

    def status(self) -> dict[str, Any]:
        phm = self.device_info.get("path_hash_mode")
        return {
            "type": self.cfg.get("type", "none"),
            "state": self.state,
            "connected": self.connected,
            "since": self.since,
            "error": self.last_error,
            "name": self.self_info.get("name"),
            "public_key": self.self_info.get("public_key"),
            "freq": self.self_info.get("radio_freq"),
            "bw": self.self_info.get("radio_bw"),
            "sf": self.self_info.get("radio_sf"),
            "tx_power": self.self_info.get("tx_power"),
            "max_tx_power": self.max_tx_power(),
            "lat": self.self_info.get("adv_lat"),
            "lon": self.self_info.get("adv_lon"),
            "auto_add": not self.self_info.get("manual_add_contacts"),
            "clock": self.clock,
            "stats": self.stats,
            "battery_mv": self.battery_mv,
            "channels": self.channels,
            "max_channels": self.max_channels,
            "model": self.device_info.get("model"),
            "firmware": self.device_info.get("ver"),
            "protocol": self.device_info.get("protocol"),
            "path_hash_bytes": phm + 1 if isinstance(phm, int) and 0 <= phm <= 2 else None,
            "firmware_warning": self.device_info.get("warning", ""),
            "library_version": self.library.get("version"),
            "library_warning": self.library.get("warning", ""),
            "contacts": len(self.contacts()),
            "hint": self.hint,
            "attempt": self.attempt,
            "retry_in": max(0, round(self.retry_at - time.time())) if self.retry_at and not self.connected else None,
        }

    async def remove_pairing(self) -> tuple[bool, str]:
        """Forget the Bluetooth radio's pairing (BlueZ bond or Bumble's saved keys), then reconnect, which pairs again."""
        t = self.cfg.get("type")
        if t not in ("ble", "bumble"):
            return False, "Only a Bluetooth radio has a pairing to remove."
        addr = (self.cfg.get("address") or self.address or "").upper()
        if t == "ble" and not links.MAC_RE.fullmatch(addr):
            return False, "Enter the radio's Bluetooth address (AA:BB:CC:DD:EE:FF) in the form below first."
        cfg = dict(self.cfg)
        await self.stop()
        try:
            if t == "ble":
                ok, why = await links.remove_bluez_bond(addr)
            else:
                ok, why = await asyncio.to_thread(links.remove_bumble_keys, self._keystore(), addr)
        finally:
            self._quick_drops = 0
            await self.configure(cfg)
        return ok, why

    # --- sending -----------------------------------------------------------
    async def send_channel(self, idx: int, text: str) -> tuple[bool, str]:
        from meshcore import EventType

        mc = self.mc
        if mc is None:
            return False, "the radio isn't connected"
        async with self._send_lock:
            try:
                r = await mc.commands.send_chan_msg(int(idx), text)
            except Exception as e:
                return False, plain.explain(e)
        if r is None or r.type == EventType.ERROR:
            return False, "the radio refused to send it (is the channel set up on the radio?)"
        return True, "sent"

    async def send_dm(self, pubkey: str, text: str, attempts: int = 3) -> tuple[bool, str]:
        """Direct message with the library's retry + flood fallback. Returns (ok, 'acked'|'error').

        ``attempts`` is how many sends to make while waiting for an ack (1-5); the third and later flood."""
        mc = self.mc
        if mc is None:
            return False, "the radio isn't connected"
        contact = self.contact_by_prefix(pubkey)
        if contact is None:
            return False, "that contact isn't saved on the radio"
        n = max(1, min(5, int(attempts)))
        async with self._send_lock:
            try:
                r = await mc.commands.send_msg_with_retry(
                    contact, text, max_attempts=n, max_flood_attempts=max(1, n - 2)
                )
            except Exception as e:
                return False, plain.explain(e)
        return (True, "acked") if r is not None else (False, "no reply: the message may not have arrived")

    async def login(self, pubkey: str, password: str) -> tuple[bool, str]:
        """Log in to a room server (so it passes on posts, and up to 32 missed ones) or a repeater (so it answers
        status requests). Never logs the password."""
        from meshcore import EventType

        mc = self.mc
        if mc is None:
            return False, "the radio isn't connected"
        contact = self.contact_by_prefix(pubkey)
        if contact is None:
            return False, "that node isn't saved on the radio"
        key = contact["public_key"]
        async with self._send_lock:
            try:
                # the public send_login only adds a "use send_login_sync" nag to the log on every call
                send = getattr(mc.commands, "_send_login_raw", None) or mc.commands.send_login
                r = await send(key, password)
            except Exception as e:
                return False, plain.explain(e)
            if r is None or r.type == EventType.ERROR:
                return False, "radio refused the login"
            wait = min(max(r.payload.get("suggested_timeout", 0) / 800, 5.0), 30.0)
            want = {"pubkey_prefix": key[:12]}
            waits = [
                asyncio.ensure_future(mc.dispatcher.wait_for_event(et, want, timeout=wait))
                for et in (EventType.LOGIN_SUCCESS, EventType.LOGIN_FAILED)
            ]
            try:
                done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                ev = next((t.result() for t in done if t.result() is not None), None)
                if ev is None:  # the first to finish timed out; give the other the rest of the wait
                    ev = await waits[1 - waits.index(next(iter(done)))]
            finally:
                for t in waits:
                    t.cancel()
        if ev is None:
            return False, "no answer from the node"
        if ev.type == EventType.LOGIN_FAILED:
            return False, "wrong password"
        self.room_logins[key[:12]] = time.time()
        return True, "logged in"

    async def request_status(self, pubkey: str) -> tuple[dict | None, str]:
        """Ask a repeater or room server for its status (battery, noise floor, airtime, queue, uptime...).

        Returns (fields, "ok"), or (None, why). The node answers only when this radio is logged in to it, unless it
        has no password. One request and one answer of airtime each time."""
        return await self._node_request(pubkey, "req_status_sync")

    async def request_telemetry(self, pubkey: str) -> tuple[list | None, str]:
        """Ask a node for its CayenneLPP telemetry. Returns ([{channel, type, value}...], "ok"), or (None, why)."""
        return await self._node_request(pubkey, "req_telemetry_sync")

    async def _node_request(self, pubkey: str, method: str):
        mc = self.mc
        if mc is None:
            return None, "the radio isn't connected"
        contact = self.contact_by_prefix(pubkey)
        if contact is None:
            return None, "that node isn't saved on the radio"
        async with self._send_lock:
            try:
                # the node's own suggested wait, at least 5 s; capped so a far node can't hold the radio for long
                r = await asyncio.wait_for(getattr(mc.commands, method)(contact, timeout=0, min_timeout=5), 30)
            except TimeoutError:
                return None, "no answer"
            except Exception as e:
                return None, plain.explain(e)
        if r is None:
            return None, "no answer"
        await self._heard(contact["public_key"])
        return r, "ok"

    async def request_neighbours(self, pubkey: str) -> tuple[dict | None, str]:
        """Ask a repeater which nodes it hears directly: one request and one answer (as many as the
        repeater fits in it). Returns ({"total": n, "neighbours": [{prefix, secs_ago, snr}]}, "ok"), or (None, why)."""
        r, why = await self._node_request(pubkey, "req_neighbours_sync")
        if not isinstance(r, dict):
            return None, why if r is None else "no answer"
        out = [
            {"prefix": str(n.get("pubkey") or "").lower(), "secs_ago": n.get("secs_ago"), "snr": n.get("snr")}
            for n in r.get("neighbours") or []
            if n.get("pubkey")
        ]
        return {"total": r.get("neighbours_count", len(out)), "neighbours": out}, "ok"

    async def send_advert(self, flood: bool = False) -> bool:
        mc = self.mc
        if mc is None:
            return False
        async with self._send_lock:
            r = await mc.commands.send_advert(flood=flood)
        return r is not None

    async def set_channel(self, idx: int, name: str, secret: bytes) -> tuple[bool, str]:
        from meshcore import EventType

        mc = self.mc
        if mc is None:
            return False, "the radio isn't connected"
        async with self._send_lock:
            r = await mc.commands.set_channel(int(idx), name, secret)
        if r is None or r.type == EventType.ERROR:
            return False, "the radio refused to save the channel (is that channel slot free?)"
        await self.refresh()
        return True, "ok"
