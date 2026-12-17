"""A fake MeshCore companion radio for tests.

`FakeCompanion` is an asyncio TCP server that speaks enough of the MeshCore companion protocol for
`meshcore_py`'s `TCPConnection` (and so for MeshHound's `RadioManager` with `{"type": "tcp"}`):

* app start (self info), device query, battery, device time;
* contacts list, reset path;
* channel get/set, with a configurable number of slots;
* channel messages (answered OK) and direct messages (MSG_SENT, then an ACK unless acks are switched off);
* inbound channel messages and DMs (MESSAGES_WAITING push, then SYNC_NEXT_MESSAGE);
* advert pushes, self adverts;
* logins to room servers and repeaters, and status and telemetry requests to repeaters (``Contact.status``,
  ``Contact.telemetry``; a node with a password answers only after a good login);
* dropping the link on demand, switching the radio off and on (connections refused while off), and going silent
  (``silent = True``: links stay open but nothing is answered, like a Wi-Fi radio that dropped off the network);
* firmware differences: the companion protocol version in the device info (``protocol``: below 3 it sends only the
  version, from 10 the path hash mode), 2- and 3-byte path hashes (``Contact.path_hash_size``), and the same ACK
  pushed more than once (``ack_copies``).

Frames on the wire: app → radio is ``<`` + 2-byte little-endian length + payload, radio → app is ``>`` + length +
payload. Anything the fake doesn't know is answered with ``ERROR(ERR_CODE_UNSUPPORTED_CMD)`` so the client never
hangs waiting for a reply.

Use it from tests::

    fake = FakeCompanion()
    port = await fake.start()
    ...  # point RadioManager at {"type": "tcp", "host": "127.0.0.1", "port": port}
    await fake.inject_channel_msg(1, "Hello", sender="Alice")
    fake.set_ack(False)
    await fake.drop()
    await fake.stop()

Or run it standalone for manual UI work: ``python tests/fakeradio.py --port 5000``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import logging
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar

log = logging.getLogger("fakeradio")

# command codes (app → radio)
CMD_APP_START = 1
CMD_SEND_TXT_MSG = 2
CMD_SEND_CHANNEL_TXT_MSG = 3
CMD_GET_CONTACTS = 4
CMD_GET_DEVICE_TIME = 5
CMD_SET_DEVICE_TIME = 6
CMD_SEND_SELF_ADVERT = 7
CMD_SET_ADVERT_NAME = 8
CMD_SYNC_NEXT_MESSAGE = 10
CMD_SET_RADIO_TX_POWER = 12
CMD_RESET_PATH = 13
CMD_SET_ADVERT_LATLON = 14
CMD_REMOVE_CONTACT = 15
CMD_GET_BATT_AND_STORAGE = 20
CMD_DEVICE_QUERY = 22
CMD_SEND_LOGIN = 26
CMD_GET_CHANNEL = 31
CMD_SET_CHANNEL = 32
CMD_SEND_BINARY_REQ = 50
CMD_ADD_UPDATE_CONTACT = 9
CMD_SEND_TRACE_PATH = 36
CMD_SET_OTHER_PARAMS = 38
CMD_PATH_DISCOVERY = 52
CMD_GET_STATS = 56

REQ_STATUS, REQ_TELEMETRY, REQ_NEIGHBOURS = 0x01, 0x03, 0x06

# response and push codes (radio → app)
RESP_OK = 0
RESP_ERROR = 1
RESP_CONTACT_START = 2
RESP_CONTACT = 3
RESP_CONTACT_END = 4
RESP_SELF_INFO = 5
RESP_MSG_SENT = 6
RESP_CURRENT_TIME = 9
RESP_NO_MORE_MSGS = 10
RESP_BATTERY = 12
RESP_DEVICE_INFO = 13
RESP_CONTACT_MSG_V3 = 16
RESP_CHANNEL_MSG_V3 = 17
RESP_CHANNEL_INFO = 18
RESP_STATS = 24
PUSH_TRACE_DATA = 0x89
PUSH_PATH_DISCOVERY = 0x8D
PUSH_ADVERT = 0x80
PUSH_NEW_ADVERT = 0x8A  # a new node heard (manual-add mode): the full contact frame
PUSH_ACK = 0x82
PUSH_MSG_WAITING = 0x83
PUSH_LOGIN_SUCCESS = 0x85
PUSH_LOGIN_FAILED = 0x86
PUSH_LOG_DATA = 0x88  # every packet the radio received: SNR, RSSI and the raw packet
PUSH_BINARY_RESPONSE = 0x8C

ERR_UNSUPPORTED = 1
ERR_NOT_FOUND = 2

ADV_CHAT, ADV_REPEATER, ADV_ROOM, ADV_SENSOR = 1, 2, 3, 4


def fake_key(seed: str) -> str:
    """A stable, obviously fake 32-byte public key (hex) derived from a label."""
    return hashlib.sha256(f"meshhound-fake:{seed}".encode()).hexdigest()


@dataclass
class Contact:
    public_key: str
    name: str
    type: int = ADV_CHAT
    out_path_len: int = 0  # hops; -1 = flood (no known path)
    path_hash_size: int = 1  # bytes per hop in the path (2 and 3 with path hash mode on firmware v1.14+)
    last_advert: int = 0
    lat: float = 0.0
    lon: float = 0.0
    password: str = "hello"  # room servers and repeaters: the password a login needs ("" = none)
    status: dict = field(default_factory=dict)  # repeaters: fields of the status answer (see status_bytes)
    telemetry: bytes = b""  # CayenneLPP readings the node answers a telemetry request with
    answers: bool = True  # False: requests go unanswered, as when the node is out of range
    neighbours: list = field(default_factory=list)  # repeaters: (public key, seconds ago, SNR) it reports hearing


STATUS_FIELDS = (  # name, size, signed: the repeater status answer, as meshcore_py's parse_status reads it
    ("bat", 2, False),
    ("tx_queue_len", 2, False),
    ("noise_floor", 2, True),
    ("last_rssi", 2, True),
    ("nb_recv", 4, False),
    ("nb_sent", 4, False),
    ("airtime", 4, False),
    ("uptime", 4, False),
    ("sent_flood", 4, False),
    ("sent_direct", 4, False),
    ("recv_flood", 4, False),
    ("recv_direct", 4, False),
    ("full_evts", 2, False),
    ("last_snr", 2, True),  # in quarter dB
    ("direct_dups", 2, False),
    ("flood_dups", 2, False),
    ("rx_airtime", 4, False),
)
DEFAULT_STATUS = {
    "bat": 4050,
    "tx_queue_len": 0,
    "noise_floor": -112,
    "last_rssi": -88,
    "airtime": 600,
    "uptime": 86400,
}


def status_bytes(values: dict) -> bytes:
    """A 52-byte repeater status answer. Unset fields are 0; ``last_snr`` is given in dB."""
    v = {**DEFAULT_STATUS, **values}
    v["last_snr"] = round(v.get("last_snr", 0) * 4)
    return b"".join(int(v.get(n, 0)).to_bytes(size, "little", signed=signed) for n, size, signed in STATUS_FIELDS)


def lpp_voltage(channel: int, volts: float) -> bytes:
    """One CayenneLPP voltage reading (type 116, 0.01 V)."""
    return bytes([channel, 116]) + round(volts * 100).to_bytes(2, "big")


@dataclass
class Sent:
    """Something the app asked the radio to transmit."""

    kind: str  # "chan" or "dm"
    target: int | str  # channel index or 6-byte pubkey prefix (hex)
    text: str
    attempt: int = 0
    ts: float = field(default_factory=time.time)


class FakeCompanion:
    def __init__(
        self,
        name: str = "Fake Companion",
        max_channels: int = 8,
        battery_mv: int = 4012,
        ack_delay: float = 0.02,
        suggested_timeout_ms: int = 300,
        protocol: int = 10,
        firmware: str = "v1.10.0",
        path_hash_mode: int = 0,
        ack_copies: int = 1,
    ):
        self.name = name
        self.public_key = fake_key(name)
        self.max_channels = max_channels
        self.battery_mv = battery_mv
        self.ack = True
        self.ack_delay = ack_delay
        self.protocol = protocol
        self.firmware = firmware
        self.path_hash_mode = path_hash_mode
        self.ack_copies = ack_copies  # ACK pushes per acknowledged DM (multi-acks can bring the same one twice)
        self.suggested_timeout_ms = suggested_timeout_ms
        self.tx_power, self.max_tx_power = 20, 22  # dBm: what it sends at, and the most it allows
        self.lat = self.lon = 0.0  # its own advertised position (0, 0: none)
        self.manual_add = False  # True: new nodes wait for the app to add them
        self.clock_offset = 0  # seconds its clock is off from this computer's
        self.time_set: list[int] = []  # every time the app set the clock to
        self.traces: list[bytes] = []  # the path of every trace sent
        self.path_answers = True  # False: path discoveries and traces get no answer, as when out of range
        self.stats = {"uptime": 7200, "tx_air": 42, "rx_air": 310, "recv": 1200, "sent": 40}
        self.refuse_commands: set[int] = set()  # command codes answered with ERROR
        self.silent = False  # receive commands but answer none (a half-open link)
        self.contacts: dict[str, Contact] = {}
        self.channels: list[tuple[str, bytes]] = [("", bytes(16))] * max_channels
        self.channels[0] = ("Public", bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72"))
        self.sent: list[Sent] = []
        self.logins: list[tuple[str, str]] = []  # (room key prefix, password) for every login request
        self.logged_in: set[str] = set()  # full keys of nodes that accepted a login (they keep it, as real ones do)
        self.requests: list[tuple[str, int]] = []  # (key prefix, request type) for every status/telemetry request
        self.commands: list[int] = []  # every command code received, in order
        self.connections = 0  # number of accepted connections so far
        self._inbox: list[bytes] = []  # frames waiting for SYNC_NEXT_MESSAGE
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.base_events.Server | None = None
        self._ack_seq = 0x1000
        self.last_ack_code = b""  # ACK code of the last acknowledged DM, for repeat_ack()
        self._tasks: set[asyncio.Task] = set()
        self._changed = asyncio.Event()
        self.host = "127.0.0.1"
        self.port = 0

    # --- lifecycle ---------------------------------------------------------
    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        self._server = await asyncio.start_server(self._client, host, port, reuse_address=True)
        self.host = host
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        await self.power_off()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def connected(self) -> bool:
        return bool(self._writers)

    # --- control API -------------------------------------------------------
    def add_contact(self, name: str, type: int = ADV_CHAT, **kw) -> Contact:
        c = Contact(public_key=kw.pop("public_key", None) or fake_key(name), name=name, type=type, **kw)
        self.contacts[c.public_key] = c
        return c

    def set_channel(self, idx: int, name: str, secret: bytes | None = None) -> None:
        """A channel in slot `idx`. Without `secret` it gets a private key; "#name" gets its hashtag key."""
        if secret is None:
            seed = name if name.startswith("#") else f"meshhound-fake-channel:{idx}:{name}"
            secret = hashlib.sha256(seed.encode()).digest()[:16]
        self.channels[idx] = (name, secret)

    def set_ack(self, on: bool) -> None:
        """Answer direct messages with an ACK (default) or let them go unacknowledged."""
        self.ack = on

    async def power_off(self) -> None:
        """Radio off: drop every connection and stop listening, so reconnects are refused."""
        server, self._server = self._server, None
        if server is not None:
            server.close()  # stop accepting first, then close the open links (wait_closed waits for them)
        await self.drop()
        if server is not None:
            await server.wait_closed()

    async def power_on(self) -> None:
        """Radio back on, on the same port."""
        if self._server is None:
            await self.start(self.host, self.port)

    async def drop(self) -> None:
        """Close every client connection, like a radio reboot or a lost Wi-Fi link."""
        for w in list(self._writers):
            w.close()
            with contextlib.suppress(Exception):
                await w.wait_closed()
        self._writers.clear()

    async def inject_channel_msg(self, idx: int, text: str, sender: str = "Someone", snr: float = 6.5) -> None:
        """A channel message arrives over the air (queued, then MESSAGES_WAITING is pushed)."""
        body = f"{sender}: {text}" if sender else text
        frame = (
            bytes([RESP_CHANNEL_MSG_V3])
            + struct.pack("<b", round(snr * 4))
            + b"\0\0"
            + bytes([idx, 0xFF, 0])
            + struct.pack("<I", int(time.time()))
            + body.encode()
        )
        await self._queue_inbound(frame)

    async def inject_room_msg(self, room_key: str, author_key: str, text: str, snr: float = 5.5) -> None:
        """A room server passes on a post by `author_key` (a signed text message, txt_type 2)."""
        frame = (
            bytes([RESP_CONTACT_MSG_V3])
            + struct.pack("<b", round(snr * 4))
            + b"\0\0"
            + bytes.fromhex(room_key[:12])
            + bytes([0xFF, 2])
            + struct.pack("<I", int(time.time()))
            + bytes.fromhex(author_key[:8])
            + text.encode()
        )
        await self._queue_inbound(frame)

    async def inject_dm(self, sender_key: str, text: str, snr: float = 7.25, sent: float | None = None) -> None:
        """A direct message from `sender_key` (full key or at least a 6-byte prefix, hex) arrives. `sent`: the
        sender's timestamp (now by default; an old one is what a replayed packet carries)."""
        frame = (
            bytes([RESP_CONTACT_MSG_V3])
            + struct.pack("<b", round(snr * 4))
            + b"\0\0"
            + bytes.fromhex(sender_key[:12])
            + bytes([0xFF, 0])
            + struct.pack("<I", int(time.time() if sent is None else sent))
            + text.encode()
        )
        await self._queue_inbound(frame)

    async def push_new_contact(self, public_key: str) -> None:
        """Push 'new node heard' with the contact's full frame (path length and path included)."""
        await self._push(bytes([PUSH_NEW_ADVERT]) + self._contact_body(self.contacts[public_key]))

    async def repeat_ack(self) -> None:
        """Push the last DM's ACK once more, as a late extra ACK (multi-acks) would arrive."""
        await self._push(bytes([PUSH_ACK]) + self.last_ack_code + struct.pack("<I", 420))

    async def push_rx_advert(
        self,
        public_key: str,
        snr: float = 5.25,
        rssi: int = -96,
        hops: int = 1,
        position: bool = True,
        valid: bool = True,
    ) -> None:
        """Push the raw-packet log of a flood advert heard from a contact: SNR, RSSI, hops, and its position when it
        has one (and `position`), as MeshCore's RX log shows every packet the radio receives. Then, as the firmware
        does for a validly signed, newer advert, the 'advert heard' push; a forged or replayed one (`valid=False`)
        gets only the RX log."""
        c = self.contacts[public_key]
        c.last_advert = int(time.time())
        has_pos = position and (c.lat or c.lon)
        flags = c.type | 0x80 | (0x10 if has_pos else 0)
        body = bytes.fromhex(public_key) + struct.pack("<I", c.last_advert) + bytes(64) + bytes([flags])
        if has_pos:
            body += struct.pack("<ii", round(c.lat * 1e6), round(c.lon * 1e6))
        body += c.name.encode()
        packet = bytes([0x11, hops]) + bytes(range(1, hops + 1)) + body  # flood route, advert, one-byte hop hashes
        await self._push(bytes([PUSH_LOG_DATA]) + struct.pack("<bb", round(snr * 4), rssi) + packet)
        if valid:
            await self._push(bytes([PUSH_ADVERT]) + bytes.fromhex(public_key))

    async def push_advert(self, public_key: str) -> None:
        """Push 'advert heard' for a known contact (updates its last advert time)."""
        c = self.contacts.get(public_key)
        if c is not None:
            c.last_advert = int(time.time())
        await self._push(bytes([PUSH_ADVERT]) + bytes.fromhex(public_key))

    async def wait_for(self, pred: Callable[[], bool], timeout: float = 5.0) -> None:
        """Wait until `pred()` is true; it is re-checked whenever the fake receives a command."""
        deadline = asyncio.get_running_loop().time() + timeout
        while not pred():
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                raise TimeoutError("fake radio: condition not met in time")
            self._changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), min(left, 0.1))

    def sent_to_channel(self, idx: int) -> list[str]:
        return [s.text for s in self.sent if s.kind == "chan" and s.target == idx]

    def sent_dms(self, key_prefix: str = "") -> list[Sent]:
        return [s for s in self.sent if s.kind == "dm" and str(s.target).startswith(key_prefix[:12].lower())]

    # --- protocol ----------------------------------------------------------
    async def _queue_inbound(self, frame: bytes) -> None:
        self._inbox.append(frame)
        await self._push(bytes([PUSH_MSG_WAITING]))

    async def _push(self, payload: bytes) -> None:
        for w in list(self._writers):
            self._write(w, payload)
        for w in list(self._writers):
            with contextlib.suppress(Exception):
                await w.drain()

    @staticmethod
    def _write(w: asyncio.StreamWriter, payload: bytes) -> None:
        if not w.is_closing():
            w.write(b">" + struct.pack("<H", len(payload)) + payload)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.add(writer)
        self._changed.set()
        try:
            while True:
                start = await reader.readexactly(1)
                if start != b"<":
                    continue  # resync on junk, as the firmware does
                (size,) = struct.unpack("<H", await reader.readexactly(2))
                payload = await reader.readexactly(size)
                await self._handle(writer, payload)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
            self._changed.set()

    async def _handle(self, w: asyncio.StreamWriter, p: bytes) -> None:
        cmd = p[0]
        self.commands.append(cmd)
        self._changed.set()
        if self.silent:
            return
        if cmd in self.refuse_commands:
            self._write(w, bytes([RESP_ERROR, ERR_UNSUPPORTED]))
            return
        handler = self._HANDLERS.get(cmd)
        if handler is None:
            log.debug("fake radio: unsupported command %s", cmd)
            self._write(w, bytes([RESP_ERROR, ERR_UNSUPPORTED]))
            return
        handler(self, w, p[1:])

    def _ok(self, w, _args: bytes = b"") -> None:
        self._write(w, bytes([RESP_OK]))

    def _self_info(self, w, _args: bytes) -> None:
        payload = (
            bytes([RESP_SELF_INFO, ADV_CHAT, self.tx_power, self.max_tx_power])
            + bytes.fromhex(self.public_key)
            + struct.pack("<ii", round(self.lat * 1e6), round(self.lon * 1e6))
            + bytes([0, 0, 0, int(self.manual_add)])  # multi_acks, adv_loc_policy, telemetry modes, manual add
            + struct.pack("<II", 910525, 62500)  # US preset: 910.525 MHz, 62.5 kHz
            + bytes([7, 5])  # SF7, CR5
            + self.name.encode()
        )
        self._write(w, payload)

    def _device_info(self, w, _args: bytes) -> None:
        payload = bytes([RESP_DEVICE_INFO, self.protocol])
        if self.protocol >= 3:
            payload += (
                bytes([50, self.max_channels])
                + struct.pack("<I", 123456)
                + b"01 Jan 2026".ljust(12, b"\0")
                + b"Fake Board".ljust(40, b"\0")
                + self.firmware.encode().ljust(20, b"\0")
            )
        if self.protocol >= 9:
            payload += bytes([0])  # repeat mode off
        if self.protocol >= 10:
            payload += bytes([self.path_hash_mode])
        self._write(w, payload)

    def _battery(self, w, _args: bytes) -> None:
        self._write(w, bytes([RESP_BATTERY]) + struct.pack("<HII", self.battery_mv, 128, 1024))

    def _time(self, w, _args: bytes) -> None:
        self._write(w, bytes([RESP_CURRENT_TIME]) + struct.pack("<I", int(time.time()) + self.clock_offset))

    def _set_time(self, w, args: bytes) -> None:
        t = struct.unpack("<I", args[:4])[0]
        self.time_set.append(t)
        self.clock_offset = t - int(time.time())
        self._ok(w)

    def _set_name(self, w, args: bytes) -> None:
        self.name = args.decode("utf-8", "replace")
        self._ok(w)

    def _set_tx_power(self, w, args: bytes) -> None:
        dbm = struct.unpack("<i", args[:4])[0]
        if not 1 <= dbm <= self.max_tx_power:
            self._write(w, bytes([RESP_ERROR, ERR_UNSUPPORTED]))
            return
        self.tx_power = dbm
        self._ok(w)

    def _set_latlon(self, w, args: bytes) -> None:
        lat, lon = struct.unpack("<ii", args[:8])
        self.lat, self.lon = lat / 1e6, lon / 1e6
        self._ok(w)

    def _set_other(self, w, args: bytes) -> None:
        self.manual_add = bool(args[0])
        self._ok(w)

    def _add_contact(self, w, args: bytes) -> None:
        # pubkey(32) type flags path_len path(64) name(32) last_advert lat lon
        key, kind = args[:32].hex(), args[32]
        name = args[99:131].rstrip(b"\0").decode("utf-8", "replace")
        plen = args[34]
        hops = -1 if plen == 0xFF else plen & 0x3F
        self.contacts[key] = Contact(key, name, type=kind, out_path_len=hops)
        self._ok(w)

    def _sent(self, w) -> bytes:
        self._ack_seq += 1
        tag = struct.pack("<I", self._ack_seq)
        self._write(w, bytes([RESP_MSG_SENT, 1]) + tag + struct.pack("<I", self.suggested_timeout_ms))
        return tag

    def _path_discovery(self, w, args: bytes) -> None:
        contact = self.contacts.get(args[1:33].hex())
        if contact is None:
            self._write(w, bytes([RESP_ERROR, ERR_NOT_FOUND]))
            return
        self._sent(w)
        if not (self.path_answers and contact.answers):
            return
        contact.out_path_len = max(contact.out_path_len, 2)
        path = bytes([contact.out_path_len]) + bytes(range(1, contact.out_path_len + 1))
        frame = bytes([PUSH_PATH_DISCOVERY, 0]) + bytes.fromhex(contact.public_key[:12]) + path + path
        self._later(self.ack_delay, self._push(frame))

    def _trace(self, w, args: bytes) -> None:
        # tag(4) auth(4) flags(1) path
        tag, auth, flags, path = args[:4], args[4:8], args[8], args[9:]
        self.traces.append(path)
        self._sent(w)
        if not self.path_answers:
            return
        hops = len(path) // (1 << (flags & 3))
        snrs = bytes(round(snr * 4) & 0xFF for snr in [*([6.25, 4.5, 3.0] * hops)[:hops], 7.0])  # then this radio's
        frame = bytes([PUSH_TRACE_DATA, 0, len(path), flags]) + tag + auth + path + snrs
        self._later(self.ack_delay, self._push(frame))

    def _stats(self, w, args: bytes) -> None:
        st = self.stats
        if args[0] == 0:
            body = struct.pack("<HIHB", self.battery_mv, st["uptime"], 0, 0)
        elif args[0] == 1:
            body = struct.pack("<hbbII", -115, -90, 26, st["tx_air"], st["rx_air"])
        else:
            body = struct.pack("<IIIIIII", st["recv"], st["sent"], 12, st["sent"] - 12, 900, st["recv"] - 900, 3)
        self._write(w, bytes([RESP_STATS, args[0]]) + body)

    def _contacts(self, w, _args: bytes) -> None:
        self._write(w, bytes([RESP_CONTACT_START]) + struct.pack("<I", len(self.contacts)))
        for c in self.contacts.values():
            self._write(w, bytes([RESP_CONTACT]) + self._contact_body(c))
        self._write(w, bytes([RESP_CONTACT_END]) + struct.pack("<I", int(time.time())))

    @staticmethod
    def _contact_body(c: Contact) -> bytes:
        if c.out_path_len < 0:
            plen, path = 0xFF, b""
        else:  # the top two bits carry the bytes per hop minus one, the low six the hop count
            plen = ((c.path_hash_size - 1) << 6) | c.out_path_len
            path = bytes(range(1, c.out_path_len * c.path_hash_size + 1))
        return (
            bytes.fromhex(c.public_key)
            + bytes([c.type, 0, plen])
            + path.ljust(64, b"\0")
            + c.name.encode()[:32].ljust(32, b"\0")
            + struct.pack("<Iii", c.last_advert, round(c.lat * 1e6), round(c.lon * 1e6))
            + struct.pack("<I", int(time.time()))
        )

    def _reset_path(self, w, args: bytes) -> None:
        c = self.contacts.get(args[:32].hex())
        if c is not None:
            c.out_path_len = -1
        self._ok(w)

    def _remove_contact(self, w, args: bytes) -> None:
        if self.contacts.pop(args[:32].hex(), None) is None:
            self._write(w, bytes([RESP_ERROR, ERR_NOT_FOUND]))
        else:
            self._ok(w)

    def _get_channel(self, w, args: bytes) -> None:
        idx = args[0]
        if idx >= self.max_channels:
            self._write(w, bytes([RESP_ERROR, ERR_NOT_FOUND]))
            return
        name, secret = self.channels[idx]
        self._write(w, bytes([RESP_CHANNEL_INFO, idx]) + name.encode()[:32].ljust(32, b"\0") + secret)

    def _set_channel(self, w, args: bytes) -> None:
        idx = args[0]
        if idx >= self.max_channels or len(args) < 49:
            self._write(w, bytes([RESP_ERROR, ERR_NOT_FOUND if idx >= self.max_channels else 6]))
            return
        name = args[1:33].split(b"\0", 1)[0].decode("utf-8", "ignore")
        self.channels[idx] = (name, bytes(args[33:49]))
        self._ok(w)

    def _send_channel(self, w, args: bytes) -> None:
        # txt_type(1) channel(1) timestamp(4) text
        self.sent.append(Sent("chan", args[1], args[6:].decode("utf-8", "replace")))
        self._ok(w)

    def _send_dm(self, w, args: bytes) -> None:
        # txt_type(1) attempt(1) timestamp(4) pubkey_prefix(6) text
        attempt, prefix, text = args[1], args[6:12].hex(), args[12:].decode("utf-8", "replace")
        self.sent.append(Sent("dm", prefix, text, attempt))
        contact = next((c for k, c in self.contacts.items() if k.startswith(prefix)), None)
        if contact is None:
            self._write(w, bytes([RESP_ERROR, ERR_NOT_FOUND]))
            return
        self._ack_seq += 1
        code = struct.pack("<I", self._ack_seq)
        flood = 1 if contact.out_path_len < 0 else 0
        self._write(w, bytes([RESP_MSG_SENT, flood]) + code + struct.pack("<I", self.suggested_timeout_ms))
        if self.ack:
            self.last_ack_code = code
            for n in range(self.ack_copies):
                self._later(self.ack_delay * (n + 1), self._push(bytes([PUSH_ACK]) + code + struct.pack("<I", 420)))

    def _login(self, w, args: bytes) -> None:
        # pubkey(32) password
        key, pwd = args[:32].hex(), args[32:].decode("utf-8", "replace")
        self.logins.append((key[:12], pwd))
        contact = self.contacts.get(key)
        if contact is None:
            self._write(w, bytes([RESP_ERROR, ERR_NOT_FOUND]))
            return
        self._write(w, bytes([RESP_MSG_SENT, 0]) + b"\0\0\0\0" + struct.pack("<I", self.suggested_timeout_ms))
        ok = contact.type in (ADV_ROOM, ADV_REPEATER) and pwd == contact.password
        if ok:
            self.logged_in.add(key)
        frame = bytes([PUSH_LOGIN_SUCCESS if ok else PUSH_LOGIN_FAILED, 0]) + bytes.fromhex(key[:12])
        self._later(self.ack_delay, self._push(frame))

    def _binary_req(self, w, args: bytes) -> None:
        # pubkey(32) request type(1) data
        key, req = args[:32].hex(), args[32]
        self.requests.append((key[:12], req))
        contact = self.contacts.get(key)
        if contact is None:
            self._write(w, bytes([RESP_ERROR, ERR_NOT_FOUND]))
            return
        self._ack_seq += 1
        tag = struct.pack("<I", self._ack_seq)
        self._write(w, bytes([RESP_MSG_SENT, 0]) + tag + struct.pack("<I", self.suggested_timeout_ms))
        allowed = not contact.password or key in self.logged_in
        if not contact.answers or not allowed or contact.type not in (ADV_REPEATER, ADV_ROOM, ADV_SENSOR):
            return  # real nodes stay silent; the app times out
        if req == REQ_STATUS:
            body = status_bytes(contact.status)
        elif req == REQ_TELEMETRY:
            body = contact.telemetry
        elif req == REQ_NEIGHBOURS:
            # data: version, count, offset (2), order (1), prefix length (1), random (4)
            count, offset, plen = args[34], int.from_bytes(args[35:37], "little"), args[38]
            page = contact.neighbours[offset : offset + min(count, 15)]
            body = struct.pack("<hh", len(contact.neighbours), len(page))
            body += b"".join(bytes.fromhex(k)[:plen] + struct.pack("<ib", ago, round(snr * 4)) for k, ago, snr in page)
        else:
            return
        self._later(self.ack_delay, self._push(bytes([PUSH_BINARY_RESPONSE, 0]) + tag + body))

    def _sync_next(self, w, _args: bytes) -> None:
        if self._inbox:
            self._write(w, self._inbox.pop(0))
        else:
            self._write(w, bytes([RESP_NO_MORE_MSGS]))

    def _later(self, delay: float, coro) -> None:
        async def run():
            await asyncio.sleep(delay)
            await coro

        t = asyncio.get_running_loop().create_task(run())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    _HANDLERS: ClassVar[dict[int, Callable]] = {
        CMD_APP_START: _self_info,
        CMD_DEVICE_QUERY: _device_info,
        CMD_GET_BATT_AND_STORAGE: _battery,
        CMD_GET_DEVICE_TIME: _time,
        CMD_SET_DEVICE_TIME: _set_time,
        CMD_ADD_UPDATE_CONTACT: _add_contact,
        CMD_SET_OTHER_PARAMS: _set_other,
        CMD_PATH_DISCOVERY: _path_discovery,
        CMD_SEND_TRACE_PATH: _trace,
        CMD_GET_STATS: _stats,
        CMD_GET_CONTACTS: _contacts,
        CMD_RESET_PATH: _reset_path,
        CMD_REMOVE_CONTACT: _remove_contact,
        CMD_GET_CHANNEL: _get_channel,
        CMD_SET_CHANNEL: _set_channel,
        CMD_SEND_CHANNEL_TXT_MSG: _send_channel,
        CMD_SEND_TXT_MSG: _send_dm,
        CMD_SEND_LOGIN: _login,
        CMD_SEND_BINARY_REQ: _binary_req,
        CMD_SYNC_NEXT_MESSAGE: _sync_next,
        CMD_SEND_SELF_ADVERT: _ok,
        CMD_SET_ADVERT_NAME: _set_name,
        CMD_SET_RADIO_TX_POWER: _set_tx_power,
        CMD_SET_ADVERT_LATLON: _set_latlon,
    }


async def _serve(host: str, port: int) -> None:
    fake = FakeCompanion()
    fake.add_contact("Example Phone")
    fake.add_contact("Example Repeater", type=ADV_REPEATER, last_advert=int(time.time()))
    await fake.start(host, port)
    print(f"fake MeshCore companion on {host}:{fake.port} (Ctrl-C to stop)")
    try:
        await asyncio.Event().wait()  # until Ctrl-C
    finally:
        await fake.stop()


def main() -> None:
    ap = argparse.ArgumentParser(description="Fake MeshCore companion radio (TCP) for local testing")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5000)
    a = ap.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve(a.host, a.port))


if __name__ == "__main__":
    main()
