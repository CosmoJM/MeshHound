# Hardware checklist

Things the automated tests can't confirm, because they need a real radio, a real mesh or a small board. The tests use
a fake companion radio (`tests/fakeradio.py`) instead. Tick an item when it has been tried on real hardware, and add
the firmware version and board.

## Radio links
- [ ] BLE (BlueZ) pairing and reconnect on a Raspberry Pi with a Heltec V3, T114 or WIO Tracker L1.
- [ ] Bumble on the UniFi Cloud Key Gen1: install with `--bumble`, pair, 24-hour run, recovery after the radio is
  power-cycled.
- [ ] Bumble adapter release (T-219): switching the radio type to *None* and stopping the service both give the adapter
  back (`hciconfig` or `bluetoothctl list` shows it again); unplug and replug a USB dongle while connected, and
  MeshHound reconnects without a restart; after `kill -9`, note whether the kernel takes the adapter back.
- [ ] Bumble pairing with a PIN (the automated tests pair without one).
- [ ] Bumble adapters (T-408), for each: `meshhound check-ble` names the adapter and its row in docs/HARDWARE.md,
  then *Bluetooth direct over USB* scans, pairs and reconnects. Move the row's status to tested (or known problem).
  - [ ] AR3012 on the Cloud Key Gen1, after the change: still connects with `usb:0CF3:3004`, no warnings in the log.
  - [ ] CSR8510 A10 (`0a12:0001`): a genuine one, and a cheap clone if you have one; note which fails.
  - [ ] Realtek RTL8761B/BU (`0bda:8771` or a TP-Link UB500): first without the firmware files (the Radio page and
    `check-ble` say what's missing and where to put it), then with `rtl8761bu_fw.bin` in `/lib/firmware/rtl_bt`; also
    after a cold plug, so the kernel hasn't loaded the firmware first.
  - [ ] Broadcom BCM20702 (`0a5c:21e8`): works on its ROM firmware without the `.hcd` patch, after a cold plug.
  - [ ] Intel AX210 (`8087:0032`): note whether Bumble loads `ibt-*.sfi` and scans; AX200 (`8087:0029`): confirm it
    fails and BlueZ works.
  - [ ] An adapter whose `btusb` can't be detached: the busy message shows the right unbind command, and it works.
  - [ ] The installer's udev rule lets the `meshhound` user open each of them without root.
- [ ] USB serial companion: Heltec V3 (CP210x) and RAK4631 (ttyACM).
- [ ] Wi-Fi/TCP companion: reconnect after the radio reboots and after the Wi-Fi drops.
- [ ] Serial discovery (T-402): a CH340/CH9102 board and a CP210x board (for example Heltec V3) show their chip and
  USB ID on the Radio page, and saving `/dev/ttyUSB0` stores the `/dev/serial/by-id/…` name. Remove the `meshhound`
  user from `dialout` (or open the port in `screen`, or unplug it) and check the plain message for each case.
- [ ] Wi-Fi companion dropping off (T-402): switch off the access point (not the radio) for 10 minutes. MeshHound shows
  "the radio stopped answering" within about 3½ minutes, counts up "Reconnecting in … (attempt n)", reconnects when
  the Wi-Fi is back, and sends an alert queued meanwhile exactly once.
- [ ] Re-flashed BLE radio (T-402): pair, re-flash or factory-reset the radio, and check that the Radio page shows
  **Remove pairing**, that it works as the `meshhound` user (BlueZ D-Bus policy for the `bluetooth` group), and that
  MeshHound pairs again. Note which firmware uses `123456` and which shows a random PIN.
- [ ] Setup wizard (T-214): on a fresh install, the radio step lists a plugged-in USB radio under the serial port
  (`/dev/serial/by-id/…`, `/dev/ttyUSB0` or `/dev/ttyACM0`) and connects with it; the channel step's key joins from
  the phone app; the suggested *Router/gateway* monitor shows the router's real address (Pi on Wi-Fi and on Ethernet,
  and in Docker with host networking).
- [ ] Channel slots (T-207): on a build with more than 8 slots (for example 40), the Radio page shows the board, firmware
  and slot count, lists a channel in a slot above 7, and offers slots above 7 when creating a private channel.

- [ ] Firmware versions (T-401): connect a companion on the newest MeshCore firmware and note on the Radio page the
  firmware, protocol version and path hash size; send a DM and check it shows as acked once with `multi_acks` on, and
  with the companion's path hash size set to 2 bytes. Repeat with the oldest firmware you have, and fill in the
  firmware table in docs/HARDWARE.md.

- [ ] `meshhound doctor` (T-316) with a Wi-Fi radio while MeshHound is connected to it: the Radio line is ✓ and the
  running server's link to the radio stays up (the check only opens and closes a TCP connection). With a USB radio
  and the service user outside `dialout`, the Serial port line is ✗ with the `usermod` fix; after the fix, ✓.

## Alerts over the mesh
- [ ] Outage drill: unplug the WAN. The MeshCore alert reaches the family phones; Apprise alerts are held, then sent
  when the internet is back.
- [ ] A private channel created by MeshHound joins correctly from the iOS and Android MeshCore apps.
- [ ] DM acknowledgements across 1 to 3 repeater hops; `!status` and `!ack` from a phone.
- [ ] `!status` on a private alert channel from a phone (turn it on under Alerts → Rules); check that the channel
  list marks Public and `#hashtag` channels as open, which needs the firmware to report channel keys.
- [ ] Room servers (T-208): log in with the guest password from the Chat page, see the missed posts arrive with their
  authors, post to the room, then restart the radio and check that a remembered password logs in again by itself.

## Mesh nodes
- [ ] Repeater telemetry from a real repeater (battery, noise floor).
- [ ] Repeater login (T-301): the admin password logs in; check whether the guest password, or a v1.19 read-only
  password, is enough for a status request, and whether a repeater with no guest password answers without a login.
- [ ] Status request: the values MeshHound reads (battery in mV, noise floor, airtime, TX queue, uptime, last SNR) match
  what the MeshCore app shows for the same repeater. Note how long a request two or three hops away takes to answer.
- [ ] Repeater health monitor: battery mV matches the repeater's own reading; airtime % between two checks is close to
  what the repeater reports; a power-cycled repeater shows "restarted … ago" and MeshHound logs in again by itself.
- [ ] Telemetry request: a repeater or sensor with telemetry turned on answers with CayenneLPP readings; note which
  firmware versions answer and which permission they need.
- [ ] Last heard (T-203): a repeater's flood advert updates **Last heard**, SNR, RSSI and hops on the Radio page.
  Check which firmware versions send the RX log event with the signal readings; without it, only the time is shown.
- [ ] Last heard: a mesh node monitor stays up across a repeater's 12-hour advert interval with **Down if not heard for**
  left blank (780 minutes for repeaters), and goes down when the repeater is switched off.
- [ ] Last heard: a node with a wrong or zero clock (for example a repeater that has lost its time after a power cut)
  is still reported correctly.

- [ ] Heard log and positions (T-307): a repeater with a position set shows on the map at that position after its
  flood advert, and one without a position doesn't show. Check which firmware versions send the RX log event with
  the position (advert flag 0x10); without it, the position comes from the contact list after a refresh.
- [ ] Heard log on a busy mesh: with 50+ nodes in range for a day, the log grows by at most one row a minute per node,
  the Nodes page stays quick on a Pi Zero 2 W, and idle RAM stays under 80 MB.
- [ ] Neighbours (T-307): **Ask for its neighbours** on a real repeater (admin login, then guest login, then a v1.19
  read-only password) returns the list the repeater's CLI shows (`neighbors`); note how many fit in one answer, the
  order they come in, and how long a repeater two or three hops away takes to answer.
- [ ] Map tiles: with OpenStreetMap tiles on, the tiles load from a phone on mobile data and from a desktop browser,
  and the requests carry only this MeshHound's origin as the referrer.
- [ ] Radio management (T-308): rename the radio, set TX power and a position, then send a flood advert; the MeshCore
  app on another radio shows the new name and position. A TX power above the radio's reported maximum is refused.
- [ ] Manual contact adding: with automatic adding off, a new node shows under **waiting to be added** after its
  advert, and **Add** puts it in the radio's contacts (check in the MeshCore app).
- [ ] Find a route and Trace (T-308): on a node two or three hops away, the route matches what the MeshCore app finds,
  and the trace's SNR per hop looks right. Note how long each takes, and whether firmware with 2- or 3-byte path
  hashes traces (MeshHound refuses 3-byte hashes, which the trace packet can't carry).
- [x] Clock, first real check (2026-12-16, Seeed Wio Tracker L1, firmware v1.18.0, over Bumble on the Cloud Key): the
  radio was 11.7 days behind and was set once on connect ("radio clock was -1009262s off").
- [ ] Clock: a radio that lost its time (unplugged, no battery) is set on connect, once; a radio a few minutes off is
  left alone; on a Pi without network time at boot, the radio is left alone and the Radio page says why.
- [x] Counters, first real check (same radio): uptime, airtime, noise floor (-103 dBm), last RSSI/SNR, packet and
  flood/direct counts and errors all show on the Radio page; the radio reports a maximum TX power of 22 dBm.
- [ ] Counters: uptime, airtime, noise floor and packet counts match the MeshCore app's stats. Note the first firmware
  version that answers them; on older firmware the Counters section should stay hidden.

## Small boards
- [ ] Ping (T-209) on Raspberry Pi OS and on the Cloud Key: unprivileged ICMP works without the `ping` command, and an
  IPv6 ping to the router's link or ULA address answers.
- [ ] Network edge cases (T-407) on a real dual-stack LAN: IPv4 only and IPv6 only ping, TCP and website monitors to a
  dual-stack host; `IPv6 only` to an IPv4-only host says it has no IPv6 address; the HTTP 204 check behind a real
  captive portal (a guest Wi-Fi) goes down; a host whose firewall drops ICMP gets the "ICMP looks blocked" hint.
- [ ] Installer on a real Pi Zero 2 W (RAM headroom with 50 monitors) and on a Pi 5.
- [ ] Idle memory and memory with 200 monitors on an armv7 board, using `tests/perf/harness.py`.
- [ ] Each new radio-side feature against real firmware.
- [ ] Pi Zero 2 W (T-403) on Raspberry Pi OS Bookworm Lite with the default 100 MB swap: the installer shows the
  low-memory warning and still finishes; on Trixie Lite (zram swap) it shows no warning. Note the image (32 or 64-bit).

## Platforms (T-403)
See [PLATFORMS.md](PLATFORMS.md). Tick each with the system's version.
- [ ] Proxmox LXC, unprivileged: a USB serial radio passed through with `dev0: …,gid=20`, and by hand with the
  `lxc.idmap` lines; MeshHound connects after a container restart.
- [ ] Home Assistant add-on as a local add-on on HA OS (aarch64 or amd64): builds, the web page opens on port 8787, a
  USB serial radio connects, data survives an add-on restart and is in a Home Assistant backup.
- [ ] TrueNAS SCALE custom app YAML and Unraid template: the container starts, can write its data folder, and opens a
  USB serial radio.
- [ ] WSL2 with usbipd-win: a USB serial radio connects.

## Home-lab services
- [ ] UPS through NUT (T-304c): against a real `upsd` with a UPS attached, the monitor shows the same charge, runtime
  and load as `upsc ups@host`; pulling the UPS's mains plug turns it down with "on battery" within one check; a
  server that needs a login accepts the username and password. Note the UPS model and NUT version.
- [ ] Docker container (T-304c): in the MeshHound container with the socket mounted read-only (and the socket's group
  added), and through `tecnativa/docker-socket-proxy` with `CONTAINERS=1`, a stopped container shows "exited (code
  …)" and a container with a failing health check shows "unhealthy".
- [ ] Home Assistant entity (T-304c): a real long-lived token reads a sensor with its unit; a revoked token says
  "401: check the token".
- [ ] MQTT topic (T-304d): against Mosquitto (plain and with TLS on 8883) and the Home Assistant MQTT add-on, a
  retained status topic and a `+` wildcard topic are read; a wrong password says "bad username or password". Note
  the broker and version.
- [ ] SNMP value (T-304d): against a real switch, printer or UPS network card, v2c and v1 read sysUpTime
  (1.3.6.1.2.1.1.3.0) and sysName (1.3.6.1.2.1.1.5.0) as `snmpget` shows them; a wrong community says "no answer".
  Note the device model.

## Browsers and phones (T-405)
CI drives Chromium only. Note the device, OS and browser version.
- [ ] iPhone, Safari: with **Settings → Accessibility → Display & Text Size → Larger Text** at its largest, the Status,
  monitor, Alerts and Settings pages need no sideways scrolling; tapping a field doesn't zoom the page; a wide table
  (Radio → Contacts) scrolls on its own.
- [ ] iPhone, installed with **Add to Home Screen**, in portrait and on its side: the header and footer keep clear of
  the notch, Dynamic Island and home bar; Maintenance → **Starts** (date and time) looks like the other fields and
  opens the picker.
- [ ] Android, Chrome, at 320 px wide (display size largest) and font size largest: same pages, no sideways scroll.
- [ ] Firefox desktop: Tab from the address bar gives **Skip to content** first, every stop shows the orange ring in
  dark and light, and the details triangles (Alerts, Status groups) look right. With "reduce motion" on in the OS,
  new chat messages jump into view instead of scrolling.
- [ ] A screen reader (VoiceOver or TalkBack): the skip link, the Status page's Arrange arrows and a sideways-scrolling
  table (read as "… (scrolls sideways)") are announced.

## Installed app and browser notifications (T-315)
- [ ] Android, Chrome, over HTTPS: **Install MeshHound** appears, installs with the hound icon, opens full screen; ×
  hides the button for good. Turn notifications on (Account page), add a Browser push target, take a monitor down:
  the notification arrives with the screen off and opens that monitor's page.
- [ ] iPhone on iOS 16.4 or later: Add to Home Screen, open it from there, turn notifications on, get an alert while
  the app is closed; in Safari itself the Account page says to add it to the Home Screen first.
- [ ] Firefox desktop: notifications arrive (Mozilla's push service) and clicking one focuses an open MeshHound tab.
- [ ] Stop the server with the Status page open: within 10 s the "can't reach MeshHound" note appears and its minutes
  count up; start it again and the note goes. Reload while it's stopped: the offline page lists the last status.
- [ ] Upgrade MeshHound: after a reload the new style sheet and script are used (the old cache is replaced).

## Left from the last tasks (T-307, T-308, T-505)
- [ ] Nodes pages and map in a real browser, on a phone and a desktop: the SVG map fits, the scale bar reads right, the
      neighbour lines and the tile note are legible, and **Every node heard** with 50+ nodes stays quick. (Only CI's
      screenshots have seen them.)
- [ ] Radio page menus (T-308) on a phone: each contact's action menu opens, stays on screen and closes with Escape;
      every confirmation that transmits shows its airtime text before anything is sent.
- [ ] A real advert, path discovery and trace each count once in the hourly mesh budget (Alerts → Rules shows what is
      left), and nothing is sent once it is used up.
- [ ] TX power: on a board whose region allows less than its chip can do, the page offers only what the radio reports
      as allowed, and the radio keeps the value after a reboot.
- [ ] Outage demo (T-505): look through `outage-demo.gif` from the CI `screenshots` artifact (the captions read well,
      the chat frames show the `MH DOWN` and `MH UP` messages, the file is small enough for the README) before it is
      committed to `docs/screenshots/`.
- [ ] README badges on GitHub after the merge: CI and Docker image check show main's state, and the license badge links
      to `LICENSE`.
