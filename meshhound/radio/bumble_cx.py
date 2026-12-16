"""MeshCore companion connection over Google Bumble (USB HCI transport).

For boxes whose kernel/BlueZ can't do BLE central (e.g. UniFi Cloud Key Gen1, kernel 3.10).
Implements the interface meshcore.MeshCore expects from a connection:
connect() -> info|None, disconnect(), send(data), set_reader(r), set_disconnect_callback(cb), is_usable.

Bumble takes the USB adapter away from the kernel (btusb) while the transport is open.
"""

import asyncio
import logging
import os

from bumble import hci
from bumble.device import Device, Peer
from bumble.keys import JsonKeyStore
from bumble.pairing import PairingConfig, PairingDelegate
from bumble.transport import open_transport

log = logging.getLogger("meshhound.bumble")

NUS = "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
NUS_RX = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"  # we write
NUS_TX = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"  # radio notifies


class _PinDelegate(PairingDelegate):
    def __init__(self, pin):
        super().__init__(io_capability=PairingDelegate.KEYBOARD_INPUT_ONLY)
        self._pin = pin

    async def get_number(self):
        return int(self._pin)

    async def get_string(self, max_length):
        return str(self._pin)

    async def confirm(self, auto=False):
        return True

    async def compare_numbers(self, number, digits):
        return True


class BumbleConnection:
    SCAN_TIMEOUT = 20.0
    WRITE_TIMEOUT = 10.0

    def __init__(
        self,
        transport="usb:0",
        address=None,
        name_prefix="MeshCore",
        pin=None,
        keystore="~/.local/share/meshhound/bumble-keys.json",
    ):
        self.transport_spec = transport
        self.address = address
        self.name_prefix = name_prefix
        self.pin = pin
        self.keystore = os.path.expanduser(keystore)
        self.reader = None
        self._disconnect_cb = None
        self._transport = None
        self.device = None
        self.conn = None
        self.rx = None
        self._lock = asyncio.Lock()

    # --- interface -------------------------------------------------------
    def set_reader(self, reader):
        self.reader = reader

    def set_disconnect_callback(self, cb):
        self._disconnect_cb = cb

    @property
    def is_usable(self):
        return self.conn is not None and self.rx is not None

    async def _ensure_device(self):
        if self.device is not None:
            return
        self._transport = await open_transport(self.transport_spec)
        os.makedirs(os.path.dirname(self.keystore), exist_ok=True)
        self.device = Device.with_hci("meshhound", "F0:F1:F2:F3:F4:F5", self._transport.source, self._transport.sink)
        self.device.keystore = JsonKeyStore("meshhound", self.keystore)
        pin = self.pin
        self.device.pairing_config_factory = lambda c: PairingConfig(
            sc=True, mitm=True, bonding=True, delegate=_PinDelegate(pin) if pin else None
        )
        await self.device.power_on()

    async def _find(self):
        found = asyncio.get_running_loop().create_future()

        def on_adv(a):
            name = a.data.get(0x09) or a.data.get(0x08) or ""
            if isinstance(name, bytes):
                name = name.decode(errors="replace")
            hit = (
                (str(a.address).split("/")[0].upper() == self.address.upper())
                if self.address
                else name.startswith(self.name_prefix)
            )
            if hit and not found.done():
                found.set_result((a.address, name, a.rssi))

        self.device.on("advertisement", on_adv)
        await self.device.start_scanning(filter_duplicates=True)
        try:
            return await asyncio.wait_for(found, self.SCAN_TIMEOUT)
        except TimeoutError:
            return None
        finally:
            self.device.remove_listener("advertisement", on_adv)
            await self.device.stop_scanning()

    async def connect(self):
        async with self._lock:
            await self._ensure_device()
            hit = await self._find()
            if hit is None:
                log.warning("no MeshCore radio advertising")
                return None
            addr, name, rssi = hit
            log.info("found %s %s rssi %s", addr, name, rssi)
            if self.conn is not None:  # never leave an old link open
                old, self.conn, self.rx = self.conn, None, None
                try:
                    await old.disconnect()
                except Exception:
                    pass
            conn = await self.device.connect(addr, transport=hci.PhysicalTransport.LE, timeout=15)
            lost = asyncio.Event()

            def on_disc(reason):
                lost.set()
                self._dropped(conn, reason)

            conn.on("disconnection", on_disc)
            try:
                if not conn.is_encrypted:
                    try:
                        await conn.encrypt()  # works if already bonded
                    except Exception:
                        await conn.pair()
                        if not conn.is_encrypted:
                            await conn.encrypt()
                peer = Peer(conn)
                try:
                    await peer.request_mtu(247)
                except Exception as e:
                    log.info("MTU request failed: %s", e)
                await peer.discover_services([NUS])
                svc = peer.get_services_by_uuid(NUS)
                if not svc:
                    raise RuntimeError("radio has no Nordic UART service")
                await svc[0].discover_characteristics()
                rx = svc[0].get_characteristics_by_uuid(NUS_RX)
                tx = svc[0].get_characteristics_by_uuid(NUS_TX)
                if not rx or not tx:
                    raise RuntimeError("UART characteristics missing")
                await tx[0].discover_descriptors()
                await tx[0].subscribe(self._on_notify)
                if lost.is_set():
                    raise ConnectionError("radio dropped the link during setup")
            except BaseException:
                try:
                    await conn.disconnect()
                except Exception:
                    pass
                raise
            self.conn, self.rx, self.address = conn, rx[0], str(addr).split("/")[0]
            self.name = name
            return self.address

    def _on_notify(self, value):
        if self.reader is not None:
            asyncio.get_running_loop().create_task(self.reader.handle_rx(bytearray(value)))

    def _dropped(self, conn, reason):
        if conn is not self.conn:
            return
        log.warning("radio link dropped (reason %s)", reason)
        self.conn = self.rx = None
        if self._disconnect_cb:
            asyncio.get_running_loop().create_task(self._disconnect_cb(f"ble_disconnected:{reason}"))

    async def send(self, data):
        rx = self.rx
        if rx is None:
            if self._disconnect_cb:
                await self._disconnect_cb("ble_transport_lost")
            return False
        try:
            await asyncio.wait_for(rx.write_value(bytes(data), with_response=True), self.WRITE_TIMEOUT)
            return True
        except Exception as e:
            log.warning("write failed: %r", e)
            if self._disconnect_cb:
                await self._disconnect_cb(f"ble_write_failed:{e!r}")
            return False

    async def disconnect(self):
        conn, self.conn, self.rx = self.conn, None, None
        if conn is not None:
            try:
                await conn.disconnect()
            except Exception:
                pass

    async def close(self):
        """Release the USB adapter back to the kernel."""
        await self.disconnect()
        if self._transport is not None:
            await self._transport.close()
            self._transport = self.device = None
