"""Spike: connect to a MeshCore BLE companion via Bumble, print self info, contacts, channels.
Usage: python ck_hello.py [usb:0CF3:3004]   (PIN read from ~/.config/meshhound/ble-pin)"""
import asyncio, logging, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from meshhound.radio.bumble_cx import BumbleConnection
from meshcore import MeshCore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
for noisy in ("bumble", "meshcore"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


async def main():
    pin = open(os.path.expanduser("~/.config/meshhound/ble-pin")).read().strip()
    cx = BumbleConnection(sys.argv[1] if len(sys.argv) > 1 else "usb:0CF3:3004", pin=pin)
    mc = MeshCore(cx, default_timeout=10)
    try:
        info = await mc.connect()
        if info is None:
            print("FAILED: no response from radio")
            return
        print("CONNECTED to", cx.name, cx.address)
        si = mc.self_info or {}
        print("self:", {k: si.get(k) for k in ("name", "public_key", "radio_freq", "radio_bw", "radio_sf", "tx_power") if k in si})
        r = await mc.commands.get_bat()
        print("battery:", r.payload if r else r)
        r = await mc.commands.get_contacts()
        contacts = r.payload if r and isinstance(r.payload, dict) else {}
        print("contacts:", len(contacts))
        for c in list(contacts.values())[:15]:
            print("  ", c.get("adv_name"), "type", c.get("type"))
        for i in range(4):
            r = await mc.commands.get_channel(i)
            p = getattr(r, "payload", None) or {}
            if p.get("channel_name"):
                print(f"channel {i}:", p.get("channel_name"))
    finally:
        await mc.disconnect()
        await cx.close()

asyncio.run(main())
