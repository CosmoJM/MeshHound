"""Spike soak: stay connected via Bumble, auto-reconnect, log every received message, link drop and
an hourly health ping (battery query). Never sends anything onto the mesh.
Usage: python ck_soak.py [hours]   -> log lines to stdout (run under systemd-run / nohup)."""
import asyncio, logging, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from meshhound.radio.bumble_cx import BumbleConnection
from meshcore import MeshCore, EventType

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
for noisy in ("bumble", "meshcore"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("soak")
stats = {"msgs": 0, "drops": 0, "reconnects": 0, "pings_ok": 0, "pings_bad": 0}


async def main(hours):
    pin = open(os.path.expanduser("~/.config/meshhound/ble-pin")).read().strip()
    cx = BumbleConnection("usb:0CF3:3004", pin=pin)
    mc = MeshCore(cx, default_timeout=10, auto_reconnect=True, max_reconnect_attempts=1000)

    async def on_msg(ev):
        stats["msgs"] += 1
        p = ev.payload or {}
        log.info("RX %s ch=%s snr=%s len=%s", ev.type.name, p.get("channel_idx"), p.get("SNR"), len(p.get("text", "")))

    async def on_disc(ev):
        stats["drops"] += 1
        log.warning("DISCONNECTED %s", ev.payload)

    async def on_conn(ev):
        stats["reconnects"] += 1
        log.info("CONNECTED %s", ev.payload)

    mc.subscribe(EventType.CHANNEL_MSG_RECV, on_msg)
    mc.subscribe(EventType.CONTACT_MSG_RECV, on_msg)
    mc.subscribe(EventType.DISCONNECTED, on_disc)
    mc.subscribe(EventType.CONNECTED, on_conn)
    while await mc.connect() is None:
        log.warning("initial connect failed; retry in 30 s")
        await asyncio.sleep(30)
    log.info("up: %s %s", cx.name, cx.address)
    await mc.start_auto_message_fetching()
    end = time.time() + hours * 3600
    while time.time() < end:
        await asyncio.sleep(600)
        r = await mc.commands.get_bat()
        ok = r is not None and r.type != EventType.ERROR
        stats["pings_ok" if ok else "pings_bad"] += 1
        log.info("PING %s %s stats=%s", "ok" if ok else "FAIL", getattr(r, "payload", None), stats)
    log.info("DONE stats=%s", stats)
    await mc.disconnect()
    await cx.close()

asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 24))
