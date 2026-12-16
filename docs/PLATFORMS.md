# Platforms

Notes for running MeshHound on specific systems. The general steps are in [INSTALL.md](INSTALL.md): the one-line
installer for Debian-style systems, or Docker.

Each section ends with a **Tested** line. "CI" means the automated runs on GitHub: the installer is tested in Debian
11, 12 and 13 and Ubuntu 20.04, 22.04 and 24.04 containers (amd64) on every change, and in Debian 12 arm64 and armv7
containers (emulated) once a week; the Docker image is built for amd64, arm64 and armv7. A container is close to the
real system but not the same: there is no real board, kernel, USB or Bluetooth in it.

- [Raspberry Pi](#raspberry-pi) · [Pi Zero 2 W](#pi-zero-2-w-512-mb)
- [Armbian](#armbian) · [DietPi](#dietpi) · [Ubuntu Server](#ubuntu-server)
- [Proxmox](#proxmox): [LXC container](#proxmox-lxc-container) · [VM](#proxmox-vm)
- [TrueNAS SCALE](#truenas-scale) · [Unraid](#unraid) · [Synology and QNAP](#synology-and-qnap)
- [Home Assistant add-on](#home-assistant-add-on)
- [Windows (WSL2)](#windows-wsl2) · [macOS](#macos-development-only)

## Raspberry Pi
Raspberry Pi OS **Bookworm** and **Trixie**, Lite (no desktop) recommended. Use the one-line installer.

- **64-bit or 32-bit:** pick the 64-bit image when the board can run it (Pi 3, 4, 5, Zero 2 W). Every dependency
  comes ready-built for 64-bit ARM. On the 32-bit image (armv7) a few have to be compiled during the install, which
  takes longer and needs more memory; the installer adds the build tools for that.
- **Bluetooth:** the Pi's own Bluetooth works with BlueZ. If you don't use it, nothing needs changing.
- **Data on the SD card:** MeshHound writes a little on every check. Settings → **Keep every single check for** and
  **Keep history for** control how much is kept.

**Tested:** CI runs the installer in Debian 12 (the base of Bookworm) arm64 and armv7 containers, and in Debian 13
(the base of Trixie) amd64. Not tested on a real Pi or on Raspberry Pi OS itself.

### Pi Zero 2 W (512 MB)
MeshHound uses about 60 MB once running, so the Zero 2 W is enough. The install is the tight moment: use the **64-bit
Lite** image, so nothing has to be compiled.

- **Swap:** the installer warns when a system has less than 1 GB of RAM and less than 256 MB of swap. On
  **Bookworm** the default swap file is 100 MB: set `CONF_SWAPSIZE=512` in `/etc/dphys-swapfile`, then
  `sudo systemctl restart dphys-swapfile`. **Trixie** replaces that with `rpi-swap`, which by default makes compressed
  swap in RAM (zram) about the size of the memory; that is usually enough. `free -m` shows what you have.
- **Turn off:** the desktop (use Lite), and any services you added but don't need. On a board with no screen,
  `gpu_mem=16` in `/boot/firmware/config.txt` gives the graphics memory back.

**Tested:** the memory warning was checked with sample memory figures. Not tested on a real Pi Zero 2 W (it is on
the [hardware checklist](HARDWARE-CHECKLIST.md)).

## Armbian
Armbian is Debian or Ubuntu underneath, so the one-line installer works on 64-bit (arm64) and 32-bit (armhf, which the
installer treats as armv7) boards. Armbian turns on compressed swap in RAM by default, which helps small boards.
For Bluetooth, check that the board's adapter shows up in `bluetoothctl list`; on some boards a USB or Wi-Fi radio is
simpler.

**Tested:** only through the Debian and Ubuntu CI runs. Not tested on Armbian.

## DietPi
DietPi is Debian underneath, and you are root by default, so run the installer without `sudo`:
`curl -fsSL https://raw.githubusercontent.com/CosmoJM/meshhound/main/install.sh | bash`. DietPi keeps Bluetooth off
on many boards; turn it on in `dietpi-config` (Advanced Options) if the radio uses Bluetooth. Its swap file setting is
in the same menu.

**Tested:** only through the Debian CI runs. Not tested on DietPi.

## Ubuntu Server
Ubuntu Server 20.04 and later, on x86_64, arm64 (including Raspberry Pi) and armv7. Use the one-line installer.

**Tested:** CI runs the installer in Ubuntu 20.04, 22.04 and 24.04 containers (amd64), fresh and as an upgrade. Not
tested on a real Ubuntu Server machine.

## Proxmox

### Proxmox LXC container
Make a Debian 12 or 13 container and run the one-line installer inside it. A Wi-Fi (TCP) radio needs nothing else.

**USB serial radio.** First find the device on the Proxmox host: `ls -l /dev/serial/by-id/`. A `ttyUSB` device has
major number 188, a `ttyACM` device 166 (`ls -l /dev/ttyUSB0` shows it). Then:

- **Proxmox VE 8.1 or later, the easy way:** container → **Resources → Add → Device Passthrough**, path
  `/dev/ttyUSB0`, GID `20`. In the config file that is `dev0: /dev/ttyUSB0,gid=20`. Group 20 is `dialout` in Debian,
  which the `meshhound` user is in.
- **By hand**, in `/etc/pve/lxc/<id>.conf` on the host (use the `/dev/serial/by-id/…` path as the source if you have
  more than one USB serial device):
  ```
  lxc.cgroup2.devices.allow: c 188:* rwm
  lxc.mount.entry: /dev/ttyUSB0 dev/ttyUSB0 none bind,optional,create=file
  ```
  In a **privileged** container that is enough. In an **unprivileged** one (the default, and the safer choice) the
  device shows up as owned by `nobody`, so also map the `dialout` group through: add these lines to the same file,
  and the line `root:20:1` to `/etc/subgid` on the host, then restart the container.
  ```
  lxc.idmap: u 0 100000 65536
  lxc.idmap: g 0 100000 20
  lxc.idmap: g 20 20 1
  lxc.idmap: g 21 100021 65515
  ```

**Bluetooth** in a container is awkward: BlueZ runs on the host, and the container would have to share the host's
network and D-Bus. Use a VM with the Bluetooth dongle passed through, or a USB serial or Wi-Fi radio.

**Tested:** not tested on Proxmox. Inside the container it is the same Debian install that CI tests.

### Proxmox VM
Make a Debian or Ubuntu VM and run the one-line installer. Pass the radio (or a USB Bluetooth dongle) through under
**Hardware → Add → USB Device**. Choose **Use USB Vendor/Device ID**, so it still works when plugged into another
port. Inside the VM it is then an ordinary USB device: `/dev/ttyUSB0` or `/dev/ttyACM0`, or an adapter BlueZ drives.

**Tested:** not tested on Proxmox.

## TrueNAS SCALE
TrueNAS SCALE 24.10 and later run apps with Docker. Use
[`integrations/truenas/meshhound.yaml`](../integrations/truenas/meshhound.yaml):

1. Make a dataset for the data, for example `/mnt/tank/apps/meshhound`, and give it to the `apps` user (568):
   `chown 568:568 /mnt/tank/apps/meshhound`. Change the path in the YAML if yours differs.
2. **Apps → Discover Apps → Custom App → Install via YAML**, and paste the file.
3. Open `http://nas.local:8787/`.

For a USB serial radio, uncomment the `devices:` and `group_add:` lines. If TrueNAS itself runs in a VM, pass the
radio through to the VM first. Bluetooth isn't practical here; use a USB serial or Wi-Fi radio.

**Tested:** the YAML is checked by the test suite (image and port match `docker/compose.yml`). Not installed on a
real TrueNAS.

## Unraid
Use the template [`integrations/unraid/meshhound.xml`](../integrations/unraid/meshhound.xml): save it as
`/boot/config/plugins/dockerMan/templates-user/my-MeshHound.xml`, then **Docker → Add Container** and pick
**MeshHound** from the template list. Data goes to `/mnt/user/appdata/meshhound`.

The container runs as Unraid's usual `nobody:users` (99:100), with the `dialout` group added for serial radios. If
the log says it can't write to `/data`, run `chown -R 99:100 /mnt/user/appdata/meshhound`. For a USB serial radio,
fill in **USB serial radio** (for example `/dev/ttyUSB0`); leave it empty for a Wi-Fi radio.

**Tested:** the XML is checked by the test suite (image and port match `docker/compose.yml`). Not installed on a real
Unraid server.

## Synology and QNAP
Both can run the existing [`docker/compose.yml`](../docker/compose.yml):

- **Synology** (DSM 7.2 and later): **Container Manager → Project → Create**, pick a folder such as
  `/volume1/docker/meshhound`, and upload `compose.yml`.
- **QNAP:** **Container Station → Applications → Create**, and paste `compose.yml`. Keep the data on a share such as
  `/share/Container/meshhound`.

The image runs as an unprivileged user, so the `data` folder must be writable by it. The simplest way is to run the
container as the NAS user that owns the folder: add `user: "1026:100"` under `meshhound:` in `compose.yml`, with
the numbers that `id <your-user>` shows over SSH.

**USB serial radio:** uncomment the `devices:` lines. These systems ship only some USB serial drivers; if no
`/dev/ttyUSB0` or `/dev/ttyACM0` appears when the radio is plugged in (`ls /dev/tty*` over SSH), use a Wi-Fi radio
instead. Bluetooth isn't practical on a NAS.

**Tested:** not tested on Synology or QNAP. The compose file is the same one the Docker instructions use.

## Home Assistant add-on
[`integrations/ha-addon/`](../integrations/ha-addon/) holds a working add-on: `config.yaml`, a Dockerfile that starts
from the released image, and a start script that keeps the data in the add-on's `/data` folder (so Home Assistant
backups include it). Its [README](../integrations/ha-addon/README.md) says how to install it as a local add-on or
publish it from its own repository; [DOCS.md](../integrations/ha-addon/DOCS.md) is the help page users see.
It supports USB serial and Wi-Fi radios, not Bluetooth, and the web page is on port 8787 rather than in the sidebar.

**Tested:** the test suite checks that the add-on's version, port and image match MeshHound's. Not installed on a
real Home Assistant.

## Windows (WSL2)
MeshHound runs in WSL2 (Ubuntu), with USB serial or Wi-Fi radios. There is no Bluetooth in WSL2.

1. Turn on systemd in WSL if it isn't already: `[boot]` and `systemd=true` in `/etc/wsl.conf`, then `wsl --shutdown`
   in Windows.
2. Run the one-line installer in the Ubuntu terminal.
3. **USB serial radio:** install [usbipd-win](https://github.com/dorssel/usbipd-win) (`winget install usbipd`). In
   an administrator PowerShell: `usbipd list`, then `usbipd bind --busid <id>` once, and
   `usbipd attach --wsl --busid <id>` after each replug or restart. The radio then shows up in WSL as `/dev/ttyUSB0`
   or `/dev/ttyACM0`.
4. Open `http://localhost:8787/` in Windows. To reach it from other devices, use WSL's mirrored networking
   (`networkingMode=mirrored` in `.wslconfig`, Windows 11) or a port forward.

WSL stops when Windows sleeps or restarts, so it suits trying MeshHound out more than watching a home all the time.

**Tested:** not tested on Windows. Inside WSL it is the same Ubuntu install that CI tests.

## macOS (development only)
macOS is fine for working on MeshHound (see [Development](../README.md#development) in the README), but there is no
installer or service for it.

- **Bluetooth:** bleak uses CoreBluetooth. Radios show up under an ID that macOS makes up instead of their MAC
  address, and the terminal app needs Bluetooth permission (System Settings → Privacy & Security → Bluetooth).
- **USB serial:** use the `/dev/cu.*` names: `/dev/cu.usbserial-*` (CP210x, CH34x, FTDI) or `/dev/cu.usbmodem*`
  (radios with native USB, such as RAK4631).

**Tested:** not tested on macOS. The test suite runs on Linux.
