"""MeshCore companion connection over Google Bumble (USB HCI transport).

For boxes whose kernel/BlueZ can't do BLE central (e.g. UniFi Cloud Key Gen1, kernel 3.10).
Implements the interface meshcore.MeshCore expects from a connection:
connect() -> info|None, disconnect(), send(data), set_reader(r), set_disconnect_callback(cb), is_usable.

Bumble takes the USB adapter away from the kernel (btusb) while the transport is open. Every failure while setting up
the adapter closes it again, so a half-open adapter is never kept, and close() always lets go of it.
"""

import asyncio
import contextlib
import logging
import os

from bumble import hci
from bumble.device import Device, Peer
from bumble.keys import JsonKeyStore
from bumble.pairing import PairingConfig, PairingDelegate
from bumble.transport import open_transport

from . import adapters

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
    CLOSE_TIMEOUT = 5.0  # for each step of letting go of the radio and the adapter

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
        folder = os.path.dirname(self.keystore)
        if folder:
            os.makedirs(folder, mode=0o700, exist_ok=True)  # the bond keys are secrets
        usb = await asyncio.to_thread(adapters.lookup, self.transport_spec)  # reads /sys only
        if usb is not None:
            known = usb.known
            log.info(
                "Bluetooth adapter %s: %s", usb.id, f"{known.chip}, {known.status_text}" if known else "not listed"
            )
            if adapters.missing_firmware(known):
                log.warning("Bluetooth adapter may not start: %s", adapters.firmware_message(known))
        try:
            self._transport = await open_transport(self.transport_spec)
        except Exception as e:
            raise ConnectionError(adapters.open_error(self.transport_spec, usb, e)) from e
        try:
            log.info("opened Bluetooth adapter %s", self.transport_spec)
            device = Device.with_hci("meshhound", "F0:F1:F2:F3:F4:F5", self._transport.source, self._transport.sink)
            device.keystore = JsonKeyStore("meshhound", self.keystore)
            pin = self.pin
            device.pairing_config_factory = lambda c: PairingConfig(
                sc=True, mitm=True, bonding=True, delegate=_PinDelegate(pin) if pin else None
            )
            await device.power_on()
            self.device = device
        except BaseException as e:
            await self._release_adapter()  # never keep a half-open adapter
            hint = adapters.setup_error(usb, e) if isinstance(e, Exception) else None
            if hint:
                log.warning("Bluetooth adapter didn't start: %r", e)
                raise ConnectionError(hint) from e
            raise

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
        try:
            await self.device.start_scanning(filter_duplicates=True)
            return await asyncio.wait_for(found, self.SCAN_TIMEOUT)
        except TimeoutError:
            return None
        finally:
            self.device.remove_listener("advertisement", on_adv)
            with contextlib.suppress(Exception):  # a scan left running would keep the radio busy
                await asyncio.wait_for(self.device.stop_scanning(), self.CLOSE_TIMEOUT)

    async def connect(self):
        async with self._lock:
            try:
                return await self._connect()
            except Exception as e:
                # start the next try from a freshly opened adapter: it may have been unplugged or reset,
                # and the kernel gets it back while MeshHound waits
                log.warning("Bluetooth connect failed, releasing the adapter: %r", e)
                await self._release_adapter()
                raise

    async def _connect(self):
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
                raise RuntimeError(
                    "this Bluetooth device isn't running MeshCore companion firmware (no MeshCore data service)"
                )
            await svc[0].discover_characteristics()
            rx = svc[0].get_characteristics_by_uuid(NUS_RX)
            tx = svc[0].get_characteristics_by_uuid(NUS_TX)
            if not rx or not tx:
                raise RuntimeError(
                    "this Bluetooth device isn't running MeshCore companion firmware (its data service is incomplete)"
                )
            await tx[0].discover_descriptors()
            await tx[0].subscribe(self._on_notify)
            if lost.is_set():
                raise ConnectionError("the radio dropped the connection while it was being set up")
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
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.disconnect(), self.CLOSE_TIMEOUT)

    async def _release_adapter(self):
        transport, self._transport, self.device = self._transport, None, None
        if transport is not None:
            try:
                await asyncio.wait_for(transport.close(), self.CLOSE_TIMEOUT)
                log.info("released Bluetooth adapter %s", self.transport_spec)
            except Exception as e:
                log.warning("could not release Bluetooth adapter %s: %r", self.transport_spec, e)

    async def close(self):
        """Hang up and give the USB adapter back to the kernel. Safe to call more than once, and on any path."""
        try:
            await self.disconnect()
        finally:
            await self._release_adapter()
