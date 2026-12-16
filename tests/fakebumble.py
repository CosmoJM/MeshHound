"""A fake Bluetooth adapter and a fake BLE companion radio for the Bumble connection (no hardware).

Bumble ships a software controller and an in-memory radio link. ``FakeBumble`` puts a peripheral on that link that
advertises like a MeshCore companion and offers the Nordic UART service. Writes to its RX characteristic are passed,
framed, to a ``FakeCompanion`` over TCP, and the companion's answers come back as TX notifications. So the whole stack
(MeshCore library, ``BumbleConnection``, Bumble's host, pairing and GATT) runs as it would with a real radio.

``open_transport`` stands in for ``bumble.transport.open_transport``: each call gives a fresh adapter on the same link,
and ``transports`` keeps them all, so tests can check that each one was closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct

from bumble import gatt
from bumble.controller import Controller
from bumble.core import AdvertisingData
from bumble.device import Device
from bumble.host import Host
from bumble.link import LocalLink
from bumble.transport.common import AsyncPipeSink

from meshhound.radio import bumble_cx

RADIO_ADDRESS = "C0:00:00:00:00:01"


class FakeTransport:
    """What open_transport returns: an HCI source and sink wired to a software controller."""

    def __init__(self, spec: str, link: LocalLink, close_error: Exception | None = None):
        self.spec = spec
        self.controller = Controller(f"adapter-{spec}", link=link)
        self.source = self.controller
        self.sink = AsyncPipeSink(self.controller)
        self.closed = False
        self._close_error = close_error

    async def close(self) -> None:
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


class FakeBumble:
    def __init__(self, companion=None, name: str = "MeshCore-Fake"):
        self.companion = companion
        self.name = name
        self.link = LocalLink()
        self.transports: list[FakeTransport] = []
        self.open_error: Exception | None = None  # raised by the next open_transport calls
        self.close_error: Exception | None = None  # raised by close() of adapters opened from now on
        self.writes: list[bytes] = []
        self.radio: Device | None = None
        self._tx: gatt.Characteristic | None = None
        self._pipe: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._pump: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()

    # --- the fake radio ----------------------------------------------------
    async def start(self, advertise: bool = True) -> None:
        ctl = Controller("radio", link=self.link, public_address=RADIO_ADDRESS)
        self.radio = Device(address=RADIO_ADDRESS, host=Host(ctl, AsyncPipeSink(ctl)))
        props = gatt.Characteristic.Properties
        rx = gatt.Characteristic(
            bumble_cx.NUS_RX,
            props.WRITE | props.WRITE_WITHOUT_RESPONSE,
            gatt.Characteristic.WRITEABLE,
            gatt.CharacteristicValue(write=self._on_write),
        )
        self._tx = gatt.Characteristic(bumble_cx.NUS_TX, props.NOTIFY, gatt.Characteristic.READABLE, b"")
        self.radio.add_service(gatt.Service(bumble_cx.NUS, [rx, self._tx]))
        self.radio.advertising_data = bytes(
            AdvertisingData([(AdvertisingData.COMPLETE_LOCAL_NAME, self.name.encode())])
        )
        self.radio.on("connection", self._on_connection)
        await self.radio.power_on()
        if advertise:
            await self.advertise()

    async def advertise(self) -> None:
        await self.radio.start_advertising(advertising_interval_min=20)

    async def drop(self) -> None:
        """The radio hangs up (as when it reboots) and advertises again."""
        for conn in list(self.radio.connections.values()):
            with contextlib.suppress(Exception):
                await conn.disconnect()
        await self._close_pipe()

    async def stop(self) -> None:
        await self._close_pipe()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.radio is not None:
            with contextlib.suppress(Exception):
                await self.radio.stop_advertising()

    # --- open_transport stand-in ------------------------------------------
    async def open_transport(self, spec: str) -> FakeTransport:
        if self.open_error is not None:
            raise self.open_error
        t = FakeTransport(spec, self.link, self.close_error)
        self.transports.append(t)
        return t

    @property
    def open_adapters(self) -> list[FakeTransport]:
        return [t for t in self.transports if not t.closed]

    # --- bridge to the fake companion -------------------------------------
    def _spawn(self, coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _on_connection(self, conn) -> None:
        conn.on("disconnection", lambda *_: self._spawn(self._after_disconnect()))

    async def _after_disconnect(self) -> None:
        await self._close_pipe()
        with contextlib.suppress(Exception):
            await self.advertise()

    def _on_write(self, _conn, value) -> None:
        frame = bytes(value)
        self.writes.append(frame)
        self._spawn(self._forward(frame))

    async def _forward(self, frame: bytes) -> None:
        if self.companion is None:
            return
        if self._pipe is None:
            self._pipe = await asyncio.open_connection(self.companion.host, self.companion.port)
            self._pump = asyncio.get_running_loop().create_task(self._pump_answers(self._pipe[0]))
        w = self._pipe[1]
        w.write(b"<" + struct.pack("<H", len(frame)) + frame)
        await w.drain()

    async def _pump_answers(self, r: asyncio.StreamReader) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                if await r.readexactly(1) != b">":
                    continue
                (size,) = struct.unpack("<H", await r.readexactly(2))
                payload = await r.readexactly(size)
                await self.radio.notify_subscribers(self._tx, payload)

    async def _close_pipe(self) -> None:
        pipe, self._pipe = self._pipe, None
        pump, self._pump = self._pump, None
        if pump is not None:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump
        if pipe is not None:
            pipe[1].close()
            with contextlib.suppress(Exception):
                await pipe[1].wait_closed()
