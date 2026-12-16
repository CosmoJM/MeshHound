import asyncio, sys
from bumble.device import Device
from bumble.transport import open_transport

async def main():
    async with await open_transport(sys.argv[1]) as (src, sink):
        dev = Device.with_hci("meshhound-spike", "F0:F1:F2:F3:F4:F5", src, sink)
        seen = {}
        dev.on("advertisement", lambda a: seen.__setitem__(str(a.address), (a.rssi, a.data.get(0x09) or a.data.get(0x08) or "")))
        await dev.power_on()
        await dev.start_scanning(filter_duplicates=True)
        await asyncio.sleep(15)
        await dev.stop_scanning()
        print("BLE devices seen:", len(seen))
        for addr, (rssi, name) in sorted(seen.items(), key=lambda x: -x[1][0])[:12]:
            print(f"  {addr:22} rssi {rssi:4}  {name}")

asyncio.run(main())
