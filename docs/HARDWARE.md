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

## Bluetooth adapters for the direct path
*Bluetooth direct over USB* (Bumble) is for boxes whose own Bluetooth stack can't do the job, like the Cloud Key. On a
normal Linux box, the **Bluetooth (BlueZ)** radio type is simpler and works with almost any adapter. Bumble drives the
chip itself, so it only loads firmware for the chips it has a driver for: Realtek and Intel (read from Bumble's
`bumble/drivers` source, versions 0.0.230 and 0.0.236).

| Adapter | USB ID | Bumble directly? | Firmware | Status |
|---|---|---|---|---|
| Qualcomm Atheros AR3012 (Cloud Key Gen1 built-in) | `0cf3:3004` | Yes | None | **Tested** |
| CSR8510 A10 | `0a12:0001` | Yes | None | Expected to work (untested). Many cheap "CSR 4.0" dongles are clones with the same ID that fail to scan or pair: known problem, try another dongle |
| Realtek RTL8761B / RTL8761BU (generic, TP-Link UB500, ASUS USB-BT500 and others) | `0bda:8771`, `0bda:a728`, `0bda:a729`, `2357:0604`, `0b05:190e`, `2550:8761` | Yes, Bumble's Realtek driver | `rtl8761bu_fw.bin`, and `rtl8761bu_config.bin` if present, loaded on every start | Expected to work (untested) |
| Broadcom BCM20702 | `0a5c:21e8` | Yes, from its ROM | Linux loads a `.hcd` patch (patchram); Bumble has no Broadcom driver and runs it without one | Expected to work (untested) |
| Intel AX200 (built in) | `8087:0029` | No: not in Bumble's Intel driver | `ibt-*.sfi`, which Bumble won't load | Known problem: use BlueZ |
| Intel AX210 (built in) | `8087:0032` | Yes, Bumble's Intel driver | `ibt-*.sfi` and `.ddc` from the `intel` firmware folder | Use BlueZ: it drives these better (untested with Bumble) |
| Raspberry Pi built-in (UART, not USB) | none | No | Loaded by the system | Use BlueZ, not the direct path |

**Firmware for Realtek and Intel.** Bumble looks in, in order: the folder in `BUMBLE_RTK_FIRMWARE_DIR`
(`BUMBLE_INTEL_FIRMWARE_DIR` for Intel; when it is set, nowhere else), then `~/.local/share/bumble/firmware/realtek`
(or `/intel`) in the home folder of the user running MeshHound (`/var/lib/meshhound` for the installer's service),
then `/lib/firmware/rtl_bt` (or `/lib/firmware/intel`), then the current folder. The simplest fix is the system
package: `sudo apt install firmware-realtek` on Debian (from `non-free-firmware`), or copy the files from the
[linux-firmware](https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git) `rtl_bt` folder. Some
distributions ship them compressed (`.zst` or `.xz`); Bumble reads only the unpacked file. Bumble also has a
`bumble-rtk-fw-download` tool that fetches them into its own folder.

**Check your adapter.** `meshhound check-ble` lists the USB Bluetooth adapters it finds, with the row above that
matches, and says when firmware is missing. If MeshHound can't start the adapter, the Radio page says why in plain
words: missing firmware and where to put it, no permission (re-run the installer with `--bumble`, then replug), or
the kernel's `btusb` driver holding it. Bumble normally detaches `btusb` by itself. If it can't, either use the BlueZ
radio type, or unbind it by hand with the command the message gives (MeshHound never does this for you; it comes back
on replug or reboot).

The installer's udev rule lets the `meshhound` group open every adapter in this table, plus any Bluetooth adapter that
is plugged in while it runs. Tried one on real hardware? Add it to [the hardware checklist](HARDWARE-CHECKLIST.md).

## Radios
Any MeshCore companion radio works. Popular choices: Heltec V3 / V4 and T114, RAK WisBlock (4631), Seeed WIO Tracker
L1 and SenseCAP T1000-E, LilyGO T-Deck / T-Echo. Flash **companion** firmware (BLE, USB or Wi-Fi) with the
[MeshCore flasher](https://meshcore.io/flasher).

Power it from the same UPS or battery as MeshHound. A radio with a GPS screen isn't needed; a small, cheap board is fine.

## Connecting the radio

### USB serial
Plug the radio in and open the Radio page (or the setup wizard): every USB serial device is listed with its chip and
its USB vendor:product ID.

| Chip | USB ID | Shows up as | Typical boards |
|---|---|---|---|
| CP210x | 10c4:ea60 | `/dev/ttyUSB0` | Heltec V3, many ESP32 boards |
| CH340 / CH9102 | 1a86:7523 / 1a86:55d4 | `/dev/ttyUSB0` (some kernels: `ttyACM0` for CH9102) | LilyGO and cheap ESP32 boards |
| FTDI | 0403:6001 / 0403:6015 | `/dev/ttyUSB0` | USB-UART adapters |
| ESP32-S3 native USB | 303a:1001 | `/dev/ttyACM0` | Heltec V4, T-Deck |
| nRF52 native USB | 239a:… | `/dev/ttyACM0` | RAK4631, T114, WIO Tracker L1, T-Echo |

`/dev/ttyUSB0` and `/dev/ttyACM0` are handed out in plug-in order, so they can change after a reboot or when you plug
in another device. MeshHound saves the `/dev/serial/by-id/usb-…` name instead when there is one, and warns when the
saved port is a `ttyUSB`/`ttyACM` name.

**Permission.** Serial ports belong to the `dialout` group (`uucp` on Arch). The installer adds the `meshhound` user
to it. If MeshHound can't open the port, the Radio page and the event log say which user it runs as and the command:
`sudo usermod -aG dialout meshhound`, then `sudo systemctl restart meshhound` (group changes need a restart).
In Docker, pass the device and its group in `compose.yml`:

```yaml
    devices:
      - /dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0:/dev/ttyUSB0
    group_add: ["20"]   # the device's group id on the host: stat -c %g /dev/ttyUSB0
```

**Busy.** Only one program can use the port. Close the MeshCore app or flasher, `screen`/`minicom`, and on desktop
Linux make sure ModemManager isn't probing it. **Not there:** the radio is unplugged or came back under another name.
MeshHound keeps retrying in both cases.

### Wi-Fi (TCP)
A Wi-Fi companion listens on port 5000. When its Wi-Fi drops, the connection often doesn't close: it just goes quiet.
MeshHound asks the radio for its battery level when the link has been silent for 3 minutes (this stays between
MeshHound and the radio; nothing is sent over the mesh) and treats two unanswered asks as a lost link. It then
reconnects after 5 s, 10 s, 20 s and so on, up to 5 minutes between tries, and starts from 5 s again after a good
connection. Give the radio a fixed address (a DHCP reservation in your router).

### Bluetooth PIN and re-pairing
Some companion firmware pairs with the default PIN `123456`; others show a random 6-digit PIN on the radio's screen
when pairing starts (set a fixed one in the MeshCore app if you can). After the radio is re-flashed or reset, it
forgets the pairing but this machine still has the old keys, and connecting fails with "Authentication failed" or
drops right after connecting. The Radio page then says **The radio may have forgotten this pairing** and shows
**Remove pairing** (admins). That runs `bluetoothctl remove <address>` for BlueZ, or deletes the saved keys from
`bumble-keys.json` in the data folder for the direct USB (Bumble) mode, then reconnects, which pairs again. For BlueZ
MeshHound needs to know the address: enter it in the form, or let it connect once. By hand:
`bluetoothctl remove AA:BB:CC:DD:EE:FF`.

## Firmware versions
MeshHound talks to the radio through the [meshcore](https://pypi.org/project/meshcore/) Python library (tested with
2.3.25 to 2.3.x; see below). The radio reports two versions, both shown on the Radio page: the **firmware** version
(for example `v1.14.0`) and the **companion protocol** version, a small number that says which fields the radio sends.

| Companion firmware | Protocol | What changes for MeshHound | Status |
|---|---|---|---|
| Before protocol 3 | 1–2 | The radio doesn't report its board, firmware or channel slots. MeshHound assumes 8 slots and the Radio page warns you to update. | Untested (fake radio only) |
| Up to v1.13 | 3 and later | Board, firmware and channel slots reported. Paths use 1-byte hashes. | Untested on hardware |
| v1.14 and later | 10 and later | **Path hash mode:** the device info also says how many bytes per hop its paths use (1, 2 or 3; 1 is the default). Repeaters older than v1.14 silently drop 2- and 3-byte packets, so keep the companion at 1 byte until the repeaters near you are updated. MeshHound counts hops, not bytes, and shows the size on the Radio page. | Untested on hardware |
| v1.16 and later | 10 and later | Longer over-the-air ACKs (repeaters need updating first) and a larger companion frame (176 bytes). The radio still tells MeshHound about an ACK in the same 4-byte form. | Untested on hardware |

**Multi-acks.** A companion can be set to send an extra ACK for each direct message it receives (`multi_acks` in its
settings). The sending side may then hear the same ACK twice. MeshHound matches each ACK to the message it belongs to
and counts a delivered message once, so a repeated or late ACK never marks another message as delivered.

**The meshcore library.** `pip install meshcore` pulls in whatever is newest. MeshHound pins the versions it is tested
with (`meshcore>=2.3.25,<2.4`). With another version installed, MeshHound logs one warning and still tries. If a
part of the library it needs is gone, the Radio page and the event log say what is missing and how to install a tested
version, and MeshHound stops trying until you fix it. A CI job (`meshcore-latest`) runs the radio tests against the
newest release on every push, as an early warning.

Firmware details come from the MeshCore release notes and docs (docs.meshcore.io, blog.meshcore.io). Which protocol
number first sends the path hash mode (10) comes from the meshcore library's parser, not from a device. Rows marked
untested have only been tried against the fake radio in the test suite. Tried one on a real radio? Add it to
[the hardware checklist](HARDWARE-CHECKLIST.md).
