# Hardware notes

MeshHound runs on anything that runs Linux with about 150 MB of free RAM. Measured: about 60 MB RAM in use and about
240 MB of disk including its own Python.

| Box | Notes |
|---|---|
| Raspberry Pi (Zero 2 W, 3, 4, 5) | Installer; Bluetooth via BlueZ works out of the box. |
| Old PC / mini-PC / VM | Installer or Docker. In a VM, Bluetooth needs USB passthrough; a USB or Wi-Fi radio is easier. |
| NAS (TrueNAS, unRAID, Synology) | Docker; use a Wi-Fi (TCP) or USB radio. |
| **UniFi Cloud Key Gen1** | See below: a fun e-waste rescue. |

## Showcase: UniFi Cloud Key Gen1 (UC-CK)
The first Cloud Key has a quad-core ARM (MediaTek MT7623), 2 GB RAM, 16 GB eMMC, PoE in and **built-in Bluetooth 4.0**
(Qualcomm Atheros AR3012). Ubiquiti stopped supporting it, so many end up in drawers. It draws about 3 W from PoE,
which makes it a good always-on watchdog next to your switch.

**1. Get it onto Debian 11.** The stock firmware is Debian 8. The community project
[msutara/uck-gen1](https://github.com/msutara/uck-gen1) upgrades it to Debian 11 in place. Read its README first: it
takes about an hour, and a factory reset (hold the reset button) brings the stock firmware back.
- Debian 12 isn't possible on this device, and Debian 11 no longer gets security updates, so keep the Cloud Key on your
  LAN only.
- The kernel stays at Ubiquiti's 3.10.

**2. Install MeshHound with Bumble support.**
```bash
curl -fsSL https://raw.githubusercontent.com/CosmoJM/meshhound/main/install.sh | sudo bash -s -- --bumble
```
The stock BlueZ can't use the adapter on kernel 3.10 (`bluetoothd: Failed to create GATT database`). With
`--bumble`, MeshHound uses [Google Bumble](https://github.com/google/bumble), a Bluetooth stack written in Python,
and talks to the AR3012 directly over USB. The installer adds a udev rule so the `meshhound` user can open the adapter.
While MeshHound runs, the adapter is detached from the kernel.

**3. Connect the radio.** In MeshHound go to **Radio**, choose *Bluetooth direct over USB*, set the transport to
`usb:0CF3:3004`, and enter the radio's PIN. Keep the radio within a few metres; the Cloud Key has a small internal
antenna.

Tested with a Seeed WIO Tracker L1 running BLE companion firmware: pairing, contacts, channels and reconnects.

**Choosing the adapter.** The transport field tells Bumble which adapter to take:

| Transport | Means |
|---|---|
| `usb:0` | the first USB Bluetooth adapter (the default) |
| `usb:0CF3:3004` | the adapter with this vendor and product ID (see `lsusb`) |
| `usb:0CF3:3004#1` | the second adapter with that ID |
| `usb:0CF3:3004/00E04C239987` | the adapter with that ID and serial number |
| `usb:0CF3:3004!` | use the first USB interface even if it doesn't say it's Bluetooth |
| `serial:/dev/ttyUSB0,1000000` | an HCI adapter on a serial port, at this speed |

MeshHound holds the adapter from when it connects until you pick another radio type or stop MeshHound, so the
system's own Bluetooth can't use it meanwhile. If a connection fails, MeshHound lets go of the adapter and opens it
again on the next try, which also recovers from a replugged dongle. Pairing keys are kept in `bumble-keys.json` in
the data folder (in a folder only MeshHound can read, if it has to make one).

**If the system's Bluetooth doesn't come back.** A normal stop hands the adapter back to the kernel. If MeshHound is
killed instead (power loss, out of memory), the kernel may not take it back on its own. Unplug and replug the adapter,
or reboot. For the Cloud Key's built-in adapter, reboot.

**Good to know**
- The USB-C port is power-in only, so you can't plug a radio into it. Use Bluetooth (or a Wi-Fi radio).
- No Wi-Fi: it needs Ethernet (PoE).
- The status light blinks white forever once the UniFi software is gone. To make it solid blue:
  `echo none > /sys/class/leds/white/trigger; echo 0 > /sys/class/leds/white/brightness; echo none > /sys/class/leds/blue/trigger; echo 255 > /sys/class/leds/blue/brightness`
  (put it in a small boot service to keep it).

## Radios
Any MeshCore companion radio works. Popular choices: Heltec V3 / V4 and T114, RAK WisBlock (4631), Seeed WIO Tracker
L1 and SenseCAP T1000-E, LilyGO T-Deck / T-Echo. Flash **companion** firmware (BLE, USB or Wi-Fi) with the
[MeshCore flasher](https://meshcore.io/flasher).

Power it from the same UPS or battery as MeshHound. A radio with a GPS screen isn't needed; a small, cheap board is fine.
