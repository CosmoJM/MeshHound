# Installing MeshHound

- [One-line installer (recommended)](#one-line-installer)
- [Docker](#docker)
- [Connecting the radio](#connecting-the-radio)
- [Upgrading, backup, uninstall](#upgrading)
- [Remote access](#remote-access)
- [Troubleshooting](#troubleshooting)

Notes for particular systems (Raspberry Pi, Proxmox, TrueNAS, Unraid, Synology, QNAP, Home Assistant, Windows, macOS)
are in [PLATFORMS.md](PLATFORMS.md).

## One-line installer
Works on Debian 11+, Ubuntu 20.04+ and Raspberry Pi OS, on x86_64, arm64 and armv7 (Pi 2 and up, Pi Zero 2 W).
```bash
curl -fsSL https://raw.githubusercontent.com/CosmoJM/meshhound/main/install.sh | sudo bash
```
What it does:
1. Installs a few packages (`curl`, `iputils-ping`, `bluez`; `libusb-1.0-0` for Bumble; build tools on armv7).
2. Creates a `meshhound` system user (in the `bluetooth` and `dialout` groups).
3. Downloads [uv](https://github.com/astral-sh/uv), which installs a private Python 3.12 under `/opt/meshhound`. Your
   system Python isn't touched.
4. Installs MeshHound into `/opt/meshhound/venv` and links the `meshhound` command.
5. Creates the `meshhound` systemd service (data in `/var/lib/meshhound`) and starts it.
6. Prints the address to open.

It asks two questions: the **web port** (default 8787), and whether to add **Bluetooth-direct (Bumble)** support. Say
yes only for boxes whose kernel is too old for BlueZ (it suggests yes on kernels older than 4.9), such as the
[UniFi Cloud Key Gen1](HARDWARE.md).

Options: `--port 8787`, `--bumble`, `--version v0.1.0`, `--yes` (no questions), `--uninstall [--purge]`.
To read the script first: `curl -fsSLO https://raw.githubusercontent.com/CosmoJM/meshhound/main/install.sh`.

### Reproducible installs
Each release has a `constraints.txt` that pins every library MeshHound uses, Bumble's included, to an exact
version. The installer installs with it (`uv pip install -c constraints.txt …`) on a fresh install and on every
re-run, so two boxes on the same release get the same libraries, and an upgrade moves them to the tested versions.
The Docker image is built with it too. A source without the file (an older release, or a plain wheel) still
installs; the installer says so in one line and takes the newest versions `pyproject.toml` allows.

On armv7 a few libraries have no prebuilt wheels and are compiled during the install (the installer adds the build
tools): `argon2-cffi-bindings`, `cffi`, `pycryptodome` and `pyyaml`, and with Bumble also `dbus-fast`, `grpcio` and
`libusb-package`. `grpcio` takes a long time on a small board. With Bumble, armv7 gets Bumble 0.0.230, the newest
release whose `libusb-package` can be built there; other machines get the newest Bumble.

Maintainers regenerate the file with `scripts/update-constraints.sh` (`--upgrade` to move everything forward; it
needs [uv](https://github.com/astral-sh/uv)); `tests/test_constraints.py` checks it against `pyproject.toml`.

## Docker
```bash
mkdir meshhound && cd meshhound
curl -fsSLO https://raw.githubusercontent.com/CosmoJM/meshhound/main/docker/compose.yml
docker compose up -d
```
The image is `ghcr.io/cosmojm/meshhound` (amd64, arm64, armv7). Data lives in `./data`. For NAS systems see [PLATFORMS.md](PLATFORMS.md#truenas-scale).
- **Wi-Fi (TCP) radio:** nothing extra.
- **USB serial radio:** uncomment the `devices:` lines in `compose.yml`.
- **Bluetooth:** the container talks to the host's BlueZ over D-Bus. Uncomment the Bluetooth block: it needs
  `network_mode: host`, `/run/dbus` mounted, and `user: "0"`. Bluetooth is usually simpler with the installer.
- **Time zone:** a container runs on UTC. Set your zone under **Alerts → Rules → Time zone** (for example
  `America/New_York`) so quiet hours and the times in alert messages match your clock. Pages always show times in
  your browser's zone.

## Connecting the radio
MeshHound talks to a MeshCore **companion** radio (not a repeater or room server). Flash companion firmware with the
[MeshCore flasher](https://meshcore.io/flasher) and pick the **BLE**, **USB** or **Wi-Fi** build.

| Connection | Pick in MeshHound | Notes |
|---|---|---|
| Bluetooth | *Bluetooth (BlueZ)* | Enter the 6-digit PIN (shown on the radio's screen, or set in the MeshCore app). **Disconnect the radio from your phone first**: it takes one Bluetooth connection at a time. |
| Bluetooth on an old kernel | *Bluetooth direct over USB* | Uses [Bumble](https://github.com/google/bumble) with the USB Bluetooth adapter directly. Install with `--bumble`. |
| USB cable | *USB serial* | Usually `/dev/ttyUSB0` or `/dev/ttyACM0`. |
| Wi-Fi | *Wi-Fi companion (TCP)* | The radio's IP and port (default 5000). Best given a fixed IP in your router. |

Then on the **Radio** page:
1. **Create a private channel** (e.g. "Family"). Copy the secret key it shows, and add the channel on each family
   phone (in the MeshCore app, add a private channel and paste the key).
2. On **Alerts**, add that channel as a target and press **Send test**.

> Please don't send alerts to *Public* or *#hashtag* channels: everyone in range sees them, and the airtime is shared.

**Where to put it:** run MeshHound and the radio on the same UPS or battery as your router and modem. Then they keep
watching during a power cut, and the alert "Internet: DOWN" can actually go out. The radio needs to be in range of a
repeater, or of the phones directly.

## Upgrading
Run the installer again; it keeps your port, your data and Bumble support. To move to another port, add `--port N`. With Docker:
`docker compose pull && docker compose up -d`.

**Backup:** MeshHound keeps daily database snapshots in `backups/`, and Settings → Backups → **Download full backup**
gives everything (database and `secret.key`) in one file; see the README. By hand: copy `/var/lib/meshhound/` (or
`./data`) while MeshHound is stopped. Keep `secret.key` with `meshhound.db`: without it, the saved Apprise URLs and Bluetooth PIN can't be read and have to be entered again. The config download leaves
these secrets out unless you tick **Include secrets**.

**Uninstall:** `curl -fsSL …/install.sh | sudo bash -s -- --uninstall` (add `--purge` to delete the data and the `meshhound` user too).

## HTTPS
MeshHound serves plain HTTP by default, which is fine on a home network you trust. Two ways to encrypt it:

**Built in (self-signed).** Start it with `--tls`, or set `MESHHOUND_TLS=1` (systemd: `sudo systemctl edit meshhound`
and add `Environment=MESHHOUND_TLS=1` under `[Service]`; Docker: add it under `environment:` in `compose.yml`). The
first start makes a certificate in `<data>/tls/` (needs the `openssl` command, already on Debian, Ubuntu and in the
Docker image) and prints its SHA-256 fingerprint. Your browser warns the first time because nobody vouched for the
certificate. Compare the fingerprint in the warning with the one under **Settings → Connection**, then accept it. To
use your own certificate instead: `--cert fullchain.pem --key privkey.pem` (or `MESHHOUND_TLS_CERT` and
`MESHHOUND_TLS_KEY`).

**Behind a reverse proxy** (Caddy, nginx, Traefik) that handles HTTPS. Point it at `http://127.0.0.1:8787`. MeshHound
believes the proxy's `X-Forwarded-Proto` and `X-Forwarded-For` headers only from the addresses in
`--forwarded-allow-ips` (`MESHHOUND_FORWARDED_ALLOW_IPS`), `127.0.0.1` by default. Add the proxy's address if it runs
on another machine. Then the login cookie is marked secure and logins are counted against the real client address.
Caddy example: `meshhound.example.com { reverse_proxy 127.0.0.1:8787 }`. To serve it under a path such as `example.com/meshhound/`, start it
with `--root-path /meshhound` (`MESHHOUND_ROOT_PATH`). Configs for Caddy, nginx, Traefik and Nginx Proxy Manager:
[PROXY.md](PROXY.md).

## Remote access
MeshHound listens on your LAN. For access away from home, use a VPN (WireGuard, Tailscale), or put a reverse proxy with
HTTPS in front (see above). It is not built to be exposed directly to the internet.

## Troubleshooting
- **Logs:** `journalctl -u meshhound -f`, or Docker: `docker logs -f meshhound`. In the app: **Log**.
- **Forgot the admin password:** `sudo -u meshhound MESHHOUND_DATA=/var/lib/meshhound meshhound reset-password <user>`.
  A new password also lifts a "too many wrong passwords" lock on that username.
- **Can't find the Bluetooth radio:** `sudo -u meshhound meshhound check-ble` lists MeshCore radios in range. Make
  sure the phone app is disconnected and the radio is advertising (most radios advertise only while disconnected).
- **"Failed to create GATT database" in `bluetoothd`:** the kernel is too old for BlueZ; re-run the installer with
  `--bumble` and pick *Bluetooth direct over USB*.
- **Ping monitors say "Ping isn't allowed on this system (ICMP blocked)":** MeshHound pings without root when the system allows ICMP for its group. Most
  systemd distributions and Docker already do. Otherwise allow it with
  `echo 'net.ipv4.ping_group_range = 0 2147483647' | sudo tee /etc/sysctl.d/60-meshhound-ping.conf && sudo sysctl --system`.
  As a fallback MeshHound runs the `ping` command, which needs `CAP_NET_RAW` (the installer and the Docker image set
  this, except on kernels older than 4.3 such as the Cloud Key Gen1's, where systemd can't pass it on; there the
  installer allows unprivileged ICMP for the `meshhound` group in `/etc/sysctl.d/60-meshhound-ping.conf`). If neither is possible, watch the device with a **TCP port** monitor instead.
- **Quiet hours start at the wrong time:** they follow the zone under **Alerts → Rules → Time zone**, or the
  server's own zone when that is empty. **Settings → Time** shows both. On a system without a time zone database
  (rare; the Docker image has one) install `tzdata`.
- **IPv6:** ping and TCP monitors take IPv6 addresses (`fd00::1`; brackets are fine too). Internet anchors with IPv6
  need brackets and a port: `[2606:4700:4700::1111]:53`.
