<p align="center"><img src="assets/brand/logo.png" alt="MeshHound: off-grid monitoring & alerts" width="520"></p>

<p align="center">
  <a href="https://github.com/CosmoJM/meshhound/actions/workflows/ci.yml"><img src="https://github.com/CosmoJM/meshhound/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/CosmoJM/meshhound/actions/workflows/docker-check.yml"><img src="https://github.com/CosmoJM/meshhound/actions/workflows/docker-check.yml/badge.svg?branch=main" alt="Docker image check"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License: MIT"></a>
</p>

**MeshHound** watches your home lab like Uptime Kuma does, and it can still reach you when the internet or the power is
out. Alerts go out over **[MeshCore](https://meshcore.io/) LoRa** radio as well as regular notifications. While things are
up, you can also use your home MeshCore node from your phone's browser.

<p align="center"><img src="docs/screenshots/dashboard-desktop.png" alt="MeshHound dashboard" width="720"></p>

<!-- The outage demo (T-505). CI's browser job makes it from the fake radio (tests/test_demo_gif.py) and puts it in
the "screenshots" artifact; once it is saved as docs/screenshots/outage-demo.gif, use this line in place of this comment:
<p align="center"><img src="docs/screenshots/outage-demo.gif" alt="The NAS goes down, one short alert goes out over LoRa, and one more when it is back" width="720"></p>
-->

## What it does
- **Watches anything:** ping, TCP ports, websites (status code, keyword, certificate expiry), DNS records,
  Docker containers, Home Assistant entities, a UPS through NUT, MQTT topics, SNMP values, "is the internet up?", push/heartbeat URLs for cron jobs and backups, **MeshCore nodes going quiet** (e.g. your
  solar repeater), and a **repeater's health** (battery, noise, airtime, restarts) with charts.
- **Alerts over the mesh:** to a **private channel** (your family's phones running the MeshCore app) or as **direct
  messages** with delivery ACKs and retries. Messages are short (≤ 130 bytes) and grouped:
  `MH DOWN: Router+3, NAS | UP: Plex`.
- **Regular notifications too:** ntfy, Pushover, Telegram, Discord, email, Home Assistant and
  [100+ more via Apprise](https://github.com/caronc/apprise/wiki).
- **Outage mode:** when the internet is down, alerts go over LoRa. When it's back, regular notifications get one
  summary of the outage ("Internet was down 2h13m. During it: NAS down 40m, back up").
- **Polite on the air:** only state changes are sent (never heartbeats), changes are batched, messages have an hourly cap,
  and nothing goes to public channels unless you choose it.
- **Smart grouping:** "the NAS depends on the router", so one router outage means one alert, not ten. Something that
  fails while the router is already down is folded in quietly (the event log still shows it); if it is still down once
  the router is back, you get its alert then.
- **Use your node remotely:** a web chat for channels, DMs and room servers (with login), a contacts list, and radio status and adverts.
- **For the whole family:** one admin plus view/chat users; works well on phones and can be installed as a home-screen app.
- **Bring your Uptime Kuma monitors:** import a Kuma backup in one click. Any app can also send a mesh message through
  MeshHound's webhook.
- **Small:** about 60 MB of RAM. Runs on a Raspberry Pi, an old PC, a VM, a NAS container, or even a
  [UniFi Cloud Key Gen1](docs/HARDWARE.md) rescued from the e-waste pile.

<p align="center"><img src="docs/screenshots/dashboard-phone.png" alt="On a phone" width="260"> &nbsp; <img src="docs/screenshots/alerts-phone.png" alt="Alert targets" width="260"></p>

## How it compares

MeshHound owes a lot to [Uptime Kuma](https://github.com/louislam/uptime-kuma), and it can import a Kuma backup. If
you don't need alerts over the radio, Uptime Kuma is the more complete monitor. [MeshMonitor](https://meshmonitor.org/)
and similar Meshtastic-based dashboards watch the mesh itself, which MeshHound only does for MeshCore nodes. This is how
they differ as far as we know (December 2026); corrections are welcome.

| | MeshHound | Uptime Kuma | MeshMonitor |
|---|---|---|---|
| Main job | Watch a home lab, alert over LoRa | Watch websites and services | Dashboard for a mesh network |
| Checks your services (web, ping, DNS, Docker, …) | Yes | Yes, more kinds | No |
| Sends its alerts over LoRa radio | Yes, over MeshCore | No | Not that we know of |
| Watches mesh nodes (gone quiet, battery) | MeshCore nodes | No | Yes |
| Mesh networks | MeshCore | None | Meshtastic, and MeshCore too |
| Notification services | 100+ through Apprise | 90+ built in | Apprise and Web Push |

## What you need
- A **MeshCore companion radio** (Heltec V3/T114, RAK WisBlock, Seeed WIO Tracker L1, T-Deck, …) running companion
  firmware. MeshHound connects to it over **Bluetooth**, **USB serial** or **Wi-Fi (TCP)**. The Radio page shows the
  board, firmware and protocol version, and warns about firmware older than MeshHound works with. Which firmware
  versions are known to work: [docs/HARDWARE.md](docs/HARDWARE.md#firmware-versions).
- A Linux box to run MeshHound on, ideally on a UPS or battery together with your router, so it keeps running during
  an outage.
- People to alert: their phones with the MeshCore app, in range of your mesh.

## Install
**One line** (Debian, Ubuntu, Raspberry Pi OS; x86_64, arm64 or armv7):
```bash
curl -fsSL https://raw.githubusercontent.com/CosmoJM/meshhound/main/install.sh | sudo bash
```
It asks two questions, installs into `/opt/meshhound` with its own Python, and starts a service. Then open
`http://<that-box>:8787/` and the [setup wizard](#setup-wizard) walks you through it: create the admin account,
connect the radio, make a private channel, add an alert target, add monitors.

**Reproducible installs:** the installer and the Docker image install the exact library versions listed in
`constraints.txt`, the ones that release was tested with on Python 3.11 to 3.14. To do the same by hand:
`pip install -c constraints.txt ".[bumble]"` from a checkout. More in
[docs/INSTALL.md](docs/INSTALL.md#reproducible-installs).

**Docker:** see [docs/INSTALL.md](docs/INSTALL.md#docker). Everything else (upgrades, Bluetooth notes, uninstall) is
in [docs/INSTALL.md](docs/INSTALL.md) too; reverse proxies are in [docs/PROXY.md](docs/PROXY.md).

**Other systems:** [docs/PLATFORMS.md](docs/PLATFORMS.md) has notes for the Raspberry Pi (including the 512 MB Pi Zero
2 W), Armbian, DietPi, Proxmox containers and VMs, TrueNAS SCALE, Unraid, Synology, QNAP, a Home Assistant add-on,
Windows (WSL2) and macOS, and says which of them have been tested.

## Quick tour
1. **Radio** → choose how the radio is connected → **Save & connect**. Then **Create a private channel** and share
   its key with your family's MeshCore apps.
2. **Alerts** → add the channel (and/or your ntfy/Telegram/… URL) as a target → **Send test**.
3. **Status** → **+ Add monitor**. Good first ones: *Internet reachable*, your router (ping), your NAS, Home Assistant.
   Mark the router as **critical**, and make the other monitors **depend on** it.
4. Optional: set **quiet hours** (and your time zone if MeshHound runs in Docker), add family members under **Settings → Users**, and import your Uptime Kuma backup.

## Connecting the radio
- **USB cable:** the Radio page lists plugged-in radios with their USB chip (CH340, CP210x, FTDI, ESP32-S3 or nRF52
  native USB) and saves the `/dev/serial/by-id/…` name, which doesn't change after a reboot. If MeshHound isn't
  allowed to open the port, or another program holds it, or the radio is unplugged, the Radio page and the event log
  say so in plain words, with the command that fixes it (usually adding the `meshhound` user to the `dialout` group).
- **Wi-Fi (TCP):** if the radio drops off the network, MeshHound notices within a few minutes even when the
  connection just goes quiet, and reconnects with a growing wait (5 s up to 5 minutes). The Radio page shows
  "Reconnecting in 40 s (attempt 3)". Alerts waiting for the radio go out once it is back, each one once.
- **Bluetooth:** some firmware uses the PIN `123456`, others show a random PIN on the radio's screen. After a radio
  is re-flashed or reset it forgets the pairing; the Radio page then offers **Remove pairing**, and MeshHound pairs
  again. More in [docs/HARDWARE.md](docs/HARDWARE.md#connecting-the-radio).

## Setup wizard
After you create the admin account, five short pages walk you through the rest. Each one has **Skip** and **Back**.
1. **Radio:** connect by Bluetooth, USB cable or your network. USB serial devices that are plugged in are listed. You
   can carry on before the radio is connected.
2. **Private channel:** makes a channel with a random key in a free slot (never slot 0, Public) and sends alerts to
   it. The key is shown once, with a **Copy key** button: anyone who should read the alerts adds it in their MeshCore
   app. This step needs a connected radio.
3. **Alert target:** an Apprise URL (for example `ntfys://ntfy.sh/your-topic`) or a direct message to a contact, then
   **Send test**.
4. **Suggested monitors**, ticked for you: *Internet reachable*, *Router/gateway* (a ping of the default gateway
   MeshHound finds on Linux) and *This MeshHound* (a TCP check of its own web port). Monitors with the same name are
   never added twice.
5. **Done:** a summary, with links to Status, Alerts and Radio.

Until you finish or dismiss it, admins see a **Finish setting up** banner on the Status page. **Settings → Run setup
again** opens the wizard later; going through it changes nothing unless you save something.

## The Status page
Monitors are grouped by tag, with a count per group (for example "Home · 5 up, 1 down"). A monitor with several tags
sits in its **first** tag's group; monitors without a tag are under **Other**. Click a group's name to fold it; your
browser remembers which are folded. **Ungroup** shows one list instead (also remembered by this browser).

Above the list you can search by name, tag or type, sort (custom order, name, problems first or last change), show
**Only problems** (monitors that are down or pending) and switch to a **Compact** view. These are remembered by your
browser too. Admins can press **Arrange** to drag the cards into their own order, or use the ↑ ↓ buttons on a phone or
from the keyboard; the order is saved for everyone, and a monitor added later goes at the end. **Select** puts a tick
box on each card to pause or resume many monitors at once. Without JavaScript the page still lists every monitor, and
admins get the tick boxes all the time.

### Phones, large text and the keyboard
Every page works on screens down to 320 px wide and with your phone's or browser's larger text. Wide tables scroll
sideways on their own instead of the whole page. With a keyboard, the first Tab gives a **Skip to content** link, and
you can always see where you are. If you've asked your device for less motion, MeshHound doesn't animate anything.
Tested in Chrome; Safari on iPhone, Chrome on Android and Firefox are supported too (see docs/DESIGN.md).

## Importing from Uptime Kuma
**Settings → Import from Uptime Kuma** takes the JSON file from Kuma's **Settings → Backup → Export**. Monitors of the
types MeshHound has come over; the rest are listed with the reason. The sections below say what each type brings.

Kuma's notifications come over too, as regular-notification (Apprise) alert targets: ntfy, Telegram, Discord,
Pushover, Gotify, Slack, email (SMTP) and webhooks (JSON or form data). Their URLs and passwords are stored encrypted,
like any Apprise URL. Each new target gets every alert of normal importance and up; change that on the **Alerts**
page and press **Test**. Some things to know:
- A notification that was turned off in Kuma is added turned off.
- One whose URL is already a target is skipped, so importing the same backup twice is safe.
- Other providers, and ones with a setting missing, are listed under **Notifications not imported** with the reason.
- Kuma links notifications to single monitors; MeshHound's targets get alerts for every monitor, so those links are
  not imported.
- Email without Kuma's **Secure** setting uses STARTTLS when it logs in, so a password never goes out unencrypted.
- A webhook receives Apprise's message format, not Kuma's, and a Kuma webhook with a custom body is not imported.

## Sending your own messages to the mesh
```bash
curl -X POST http://meshhound.lan:8787/api/notify \
  -H 'X-MeshHound-Token: <token from Settings>' -H 'Content-Type: application/json' \
  -d '{"text":"Freezer temperature high"}'
```
**Settings → Copy command** copies this with your token filled in.
Push monitors work like Kuma's: `GET http://meshhound.lan:8787/api/push/<token>` (add `?status=down&msg=…` to report a
failure).
Ready-made, tested examples (Home Assistant, cron and systemd backups, Uptime Kuma relay, Node-RED, Prometheus) are in
[examples/](examples/).

## Maintenance windows
On **Status → Maintenance**, add a window when you know something will go down: a router firmware update, a nightly
backup that takes the NAS offline. A window is **once** (start and how long) or **every week** (days and a time, which
can run past midnight), and covers every monitor, the monitors with one tag, or one monitor. Weekly times use the time
zone under **Alerts → Rules**.

During a window MeshHound keeps checking but sends no alerts for those monitors; the Status page shows which are in
maintenance. If a monitor is still down when the window ends (or came back up after being down before it), that is
alerted then, once. Downtime in a window still counts in uptime and incidents.

## Charts and incident history
Each monitor's page has a **History** section for the last 24 hours, 7 days, 30 days or 90 days. The response time
chart shows the average time per point (about 200 points across the range), with failed checks shaded red and breaks
in the line where there were no checks. Under it are the average, the slowest, and for 24 hours the time 95% of checks
came in under. The uptime bars show one bar per hour (24 hours), per 6 hours (7 days) or per day: green is all up,
yellow some down, red mostly down and grey no checks. Hover or tap a bar for its time and uptime.

**Incidents** in the top bar lists every outage in the chosen range across all monitors, newest first, with a strip
per monitor showing when it was down. Everyone who can log in can see both. The last 24 hours come from the single
checks (Settings → **Keep every single check for**); longer ranges come from hourly summaries (**Keep history for**).

## When an alert can't be delivered

Each alert waits in a queue that survives a restart. Under **Alerts → Rules** you can set:

- **Tries per alert** (default 5, 1 to 20): failed sends are tried again after 1, 2, 4, 8… minutes (at most an hour
  apart), then the alert is marked failed in **Recent deliveries**.
- **Drop unsent mesh alerts after** (default 12 hours, 1 to 72): if the radio was away that long, old news is dropped
  rather than sent late.
- **Sends per mesh DM** (default 3, 1 to 5): how many times one direct message is sent while waiting for its delivery
  ACK. The first two follow the known path; the third and later flood the mesh, so keep this low on a busy mesh.

## Website, API and ping options
- **Website / HTTP(S)** can send any method (GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS), extra request headers
  (one `Name: value` per line), a request body (JSON adds `Content-Type: application/json` unless your headers set
  one; choose *raw* for anything else), and basic or bearer-token authentication. The password or token is stored
  encrypted. **Down if slower than** marks it down when the answer takes longer than that many milliseconds.
- **HTTP(S) JSON query** fetches a URL with the same options, reads one value from the JSON answer and compares it,
  for example `data.items[0].status` `==` `ok`, or `$.sensors.temp` `<` `30`. The path takes keys, `[index]`
  (`[-1]` is the last item), an optional `$.` at the start and `` `odd key` `` for keys with spaces. It is the plain
  part of Uptime Kuma's JSONata only: no filters, functions or wildcards. Numbers compare as numbers; `contains`
  looks inside text, or for a matching item in a list. The monitor shows the value it found, like `status = ok`.
- **Ping** can send up to 10 packets per check and go down when too many are lost or the average reply is too slow.
  The default is still one packet with no limits.
- The Uptime Kuma import brings these over: method, headers, body, basic authentication (the password is encrypted
  on import) and JSON query monitors. Monitors that use NTLM or mTLS authentication, or a JSON query MeshHound can't
  read, are listed as skipped.

## Network notes
- **Address family:** ping, TCP port, website, JSON query and TLS certificate monitors can use **Any** (the default:
  whatever the name resolves to), **IPv4 only** or **IPv6 only**. Pick one to watch each side of a dual-stack host,
  or an IPv6-only one. When the host has no address of that kind the monitor is down and says so, for example
  `nas.local has no IPv6 address`. IPv6 addresses can be typed with or without brackets (`fd00::10`, `[fd00::10]`,
  `http://[fd00::10]:8080/`).
- **DNS over a specific server:** the DNS record monitor's **DNS server** asks that server directly instead of the
  system resolver: an IP address with an optional port, IPv6 in brackets (`192.168.1.1`, `192.168.1.1:5353`,
  `[fd00::53]:53`), several separated by commas. Long answers are fetched again over TCP.
- **When ping is blocked:** some systems and containers aren't allowed to send ICMP, and some hosts and firewalls
  drop it. MeshHound then says `Ping isn't allowed on this system (ICMP blocked)`, or, when a ping gets no reply but
  port 443, 80 or 22 on the host answers, that ICMP looks blocked. Use a **TCP port** monitor on a port the host
  listens on. That port check runs at most once an hour per address, so a host that is really down isn't probed on
  every check.
- **Captive portals:** a hotel or guest network can let the internet monitor's anchors through while every web page
  turns into a login page. Set **HTTP 204 check** to *also* (anchors and the URL must pass) or *instead* (only the
  URL). The URL must answer `204 No Content`; anything else, such as a login page (200) or a redirect (302), is
  reported as `A captive portal or proxy answered instead of the internet (HTTP 302)`. The default URL is
  `http://connectivitycheck.gstatic.com/generate_204`. **That endpoint receives a request from your network on
  every check**; you can point it at one you run yourself, like `http://192.168.1.10/generate_204`.
- The Uptime Kuma import brings over the **IP family** of HTTP monitors and the resolver port of DNS monitors. Kuma
  also accepts a host name as a DNS resolver; MeshHound needs an IP address, so such a monitor is listed as skipped.

## Certificates, mail servers and domains
- **TLS certificate expiry** connects to any host and port, reads the certificate and goes down when it has expired,
  isn't trusted, or expires within the days you set (14 by default). It shows the days left and who issued it, like
  `expires in 41 days (R11)`. For a NAS or router with its own self-signed certificate, tick **Ignore trust errors**:
  it still reads the expiry date. **Server name** is for when you connect by IP address but the certificate is for a
  name. **STARTTLS** reads the certificate of a mail port that starts in plain text (smtp 25/587, imap 143, pop3 110).
- **Mail server** connects to an SMTP, IMAP or POP3 port, plain, with TLS from the start (465, 993, 995) or with
  STARTTLS, and is up when the server greets the usual way (`220`, `* OK` or `+OK`). It can also look for text in the
  greeting, such as the server's name. It says goodbye (`QUIT` or `LOGOUT`) and never logs in.
- **Domain expiry** looks the domain up with RDAP through the public `rdap.org` service and goes down within 30 days
  of the registration's end (you can change that), or when the domain isn't found. Some registries publish no expiry
  date; the monitor is then up and says so. It checks once a day by default and never more than once an hour, so the
  public service isn't asked too often. This monitor needs the internet.
- The Uptime Kuma import brings over Kuma 2's SMTP monitors as mail server monitors. Kuma has no certificate or
  domain monitor types; its HTTP **certificate expiry notification** still becomes the 14-day certificate limit of
  the website monitor.

## Docker, Home Assistant and UPS
- **Docker container** asks the Docker Engine API about one container. It is up when the container is running and,
  if it has a health check, when that says healthy (untick **Down unless its health check says healthy** to accept
  any running container). It shows `running, healthy`, `exited (code 137)`, `unhealthy` or `no container called web`.
  Point it at a socket path (`/var/run/docker.sock` by default) or a TCP address like `http://192.168.1.20:2375`.
  - **In Docker**, mount the socket read-only and add its group, as the commented lines in `docker/compose.yml` show:
    `/var/run/docker.sock:/var/run/docker.sock:ro`. Know what this means: anything that can talk to the Docker socket
    can control Docker, and so the host, and `:ro` doesn't change that (it only protects the socket file). The safer
    choice is a socket proxy that only lets container reads through, for example `tecnativa/docker-socket-proxy`
    with `CONTAINERS=1`; then use `http://<proxy>:2375` as the address. Never open Docker's own TCP port to your
    network without TLS.
- **Home Assistant entity** reads one entity's state over Home Assistant's REST API with a long-lived access token
  (make one on your Home Assistant profile page, under Security; it is stored encrypted). Give the base URL, like
  `http://homeassistant.local:8123`, and an entity ID, like `sensor.ups_load`. The condition works like the JSON
  query monitor's (`==`, `<`, `contains` and so on, numbers compare as numbers); leave the expected state blank to
  be up whenever the entity is available. It shows the state with its unit, like `sensor.ups_load = 23 %`, and is
  down when the entity is `unavailable`, when it doesn't exist, or with `401: check the token`.
- **UPS (Network UPS Tools)** talks to `upsd` on port 3493, the server `upsc` uses, and reads the UPS's status,
  charge, runtime and load: `on mains, battery 100%, runtime 42 min, load 18%`. It goes down on low battery (or a
  forced shutdown), when the UPS runs on battery (you can turn that off), or when the runtime left is below the
  minutes you set (5 by default). Most servers let anyone on the allowed networks read a UPS; give a username and
  password only if yours asks for one (the password is stored encrypted). Your `upsd.conf` must `LISTEN` on an
  address MeshHound can reach, not only on 127.0.0.1.
- The Uptime Kuma import brings over Docker container monitors. When the backup lists Kuma's Docker hosts, the socket
  path or TCP address comes along; otherwise the monitor uses `/var/run/docker.sock` and the import page lists it
  under **Check these**. Kuma has no NUT monitor, and no Home Assistant one except through HTTP or JSON query
  monitors, which import as those.

## MQTT topics and SNMP values
- **MQTT topic** connects to your broker (port 1883, or 8883 with **Use TLS**), subscribes to a topic and waits for
  the first message until the timeout; a retained message counts. `+` and `#` wildcards work. Leave the expected
  value blank to be up on any message, or compare it like the JSON query monitor (`==`, `<`, `contains`, numbers as
  numbers). A **JSON path** like `data.state` reads one value out of a JSON message. It shows
  `home/ups/status = OL`, or is down with `no message on home/ups/status within 10 s` or
  `connection refused by broker (bad username or password)`. It only reads: it never publishes. The password is
  stored encrypted.
- **SNMP value** sends one SNMP GET (v1 or v2c) to a switch, printer, NAS or UPS card and shows the answer, like
  `1.3.6.1.2.1.1.3.0 = 123456 (up 20 min)`. Give the OID as dotted numbers; names like `sysUpTime.0` aren't
  understood. The community string is stored encrypted, and blank means `public`. Leave the expected value blank to
  be up on any answer. It is down when the device has no such object, or with `no answer` (a wrong community string
  usually looks like this, since devices don't reply to it). **SNMPv3 isn't supported.**
- Neither needs an extra package: MeshHound speaks both protocols itself, to stay small on a Pi.
- The Uptime Kuma import brings over MQTT monitors (keyword and JSON query checks; not MQTT over WebSocket) and SNMP
  v1 and v2c monitors with their community string. SNMPv3 monitors are skipped.

## Home Assistant and MQTT
MeshHound can publish every monitor's state, and the radio's, to an MQTT broker such as Mosquitto. It is off until
you turn it on under **Settings → Home Assistant and MQTT**: give the broker's address, port (1883, or 8883 with
**Use TLS**; tick **Allow a self-signed certificate** if yours is), and a user name and password if the broker asks
for them. The password is stored encrypted and never shown again. **Test connection** tries to log in with what is
in the form and says plainly what went wrong, and the section shows whether MeshHound is connected right now. If
the broker goes away, MeshHound keeps trying (waiting longer each time, up to 2 minutes); checks and alerts never
wait for it.

Everything is published retained, under the base topic (`meshhound` by default):
- `meshhound/status`: `online`, or `offline` when MeshHound stops or loses the connection.
- `meshhound/monitor/<id>/state`: `up`, `down`, `pending`, `paused` or `maintenance`, sent when it changes.
- `meshhound/monitor/<id>/attributes`: JSON with the name, type, last check, response time, message and since when,
  at most once a minute per monitor unless its state changed.
- `meshhound/radio/state` (`connected`, `waiting`, `off`…) and `meshhound/radio/attributes` (battery, when the mesh
  was last heard, model, firmware, protocol).

With **Home Assistant discovery** on (it is by default), Home Assistant adds a **MeshHound** device with one
connectivity sensor per monitor (on when the monitor is up, unknown while pending, paused or in maintenance), a
**Radio** connectivity sensor, **Radio battery** (%) and **Mesh last heard**. They show as unavailable while
MeshHound is offline. For example, a monitor called NAS appears as `binary_sensor.meshhound_nas`, `Connected`, with
its message and response time as attributes. Rename a monitor and the entity's name follows; delete it and the entity
and its retained topics go away. When Home Assistant restarts it announces itself on `homeassistant/status`, and
MeshHound sends the discovery messages again. Change the discovery prefix only if you changed it in Home Assistant.

Changing the base topic or prefix leaves the old retained topics on the broker; clear them with your broker's tools.

## API and metrics
Scripts and dashboards can read MeshHound without logging in, using an **API token**. An admin makes one under
**Settings → API and metrics**: give it a name, press **Make token** and copy it. It is shown once; MeshHound keeps
only a fingerprint of it. The list shows when each token was made and last used, and **Revoke** stops one at once.
A token can only read: it works on GET requests to `/api/…` and `/metrics`, never on pages or anything that changes
settings. Requests to `/api/…` without a login or a token get `401`.

```bash
curl -H 'Authorization: Bearer mh_...' http://nas.local:8787/api/monitors
```

- `GET /api/monitors`: every monitor's name, type, state, last check, response time, message, tags and paused.
- `GET /api/monitors/<id>`: one monitor, plus its uptime over the last 24 hours.
- `GET /api/incidents?since=<unix time>&limit=100`: outages, newest first, up to 500 a page; pass `next` back as
  `before` for the next page.
- `GET /api/radio`: the radio's state, battery and protocol.
- `GET /api/status`: what the Status page shows.

Settings and secrets (passwords, Apprise URLs, push tokens) are never included. **API reference** on the Settings
page (`/api/docs`) lists every endpoint with its parameters and an example answer; `/api/openapi.json` is the same
as an OpenAPI schema.

**Prometheus:** `/metrics` has each monitor's up/down state (`meshhound_monitor_up`), response time, last check and
paused flag, plus open incidents, radio connection and battery, alerts waiting to be sent, mesh messages sent in the
last hour and the version. By default it needs a token (or a login). You can also turn it off, or let it answer
without a token; then anyone who can reach the port can read your monitor names. A scrape config:

```yaml
scrape_configs:
  - job_name: meshhound
    scrape_interval: 30s
    metrics_path: /metrics        # /meshhound/metrics when served under a sub-path
    authorization:
      type: Bearer
      credentials: mh_...         # or credentials_file: /etc/prometheus/meshhound.token
    static_configs:
      - targets: ["nas.local:8787"]
```

## Watching a repeater's health
The **MeshCore repeater health** monitor asks a repeater or room server for its status over the mesh: battery,
noise floor, how much of the time it transmits (airtime), packets waiting to send, how long it has been running, and
its last SNR. It goes down when a reading crosses a limit you set, when the repeater has just restarted, or when it
doesn't answer. The monitor page shows the latest reading and charts of the last 7 days.

Each check is a request and an answer on the air, so it checks every 15 minutes by default, never more often than
every 5, and spreads checks out a little so several repeaters never ask at once. Leave **Also read its telemetry** off
unless the node has sensors you want in the history; it costs a second request.

**The password.** Most repeaters answer status requests only after a login. Use the repeater's **admin password** or
its **guest password**:
- A new repeater's admin password is `password` until someone changes it. If you set the repeater up, it's the one you
  chose; if someone else runs it, ask them for the guest password.
- You can set or change them on the repeater itself: connect it over USB at [config.meshcore.io](https://config.meshcore.io)
  or in a serial console and use `password <new>` (admin) or `set guest.password <new>` (guest). The MeshCore app's
  remote admin screen can do it over the air once you're logged in as admin.
- A repeater with no guest password set may answer without one: leave the field blank.

MeshHound stores the password encrypted, never shows it again (leave the field blank to keep it), and leaves it out of
the config download unless you tick **Include secrets**.

## Nodes, signal and the map
**Radio → Every node heard** lists each node this MeshHound's radio has received an advert, a message or an answer
from: its type, when it was last heard, SNR, RSSI and hops, and a small chart of its SNR over the last 7 days. Each
node has its own page with SNR and RSSI charts and the last 20 times it was heard. The log keeps at most one entry a
minute per node (the same advert arrives over several paths) for as long as **Keep every single check for** under
Settings (7 days by default); the hourly averages the charts use are kept with the rest of the history.

**The map** shows the nodes whose adverts carry a position, as set by each node's owner; MeshHound never works a
position out. It is drawn on this machine and needs no internet. An admin can add a background of online map tiles
(OpenStreetMap or another tile server) under the map. They are off by default, because then the browser of everyone
who opens the map asks the tile server for the pieces it shows: the server sees their IP address, the area shown and
this MeshHound's address, though never the nodes' positions.

**Neighbours.** On a repeater's page an admin can **Ask for its neighbours**: the repeater answers with the nodes it
hears directly and their SNR, and the map draws a line between those it can place. It is one request and one answer
over the mesh, so it asks for confirmation and counts in the hourly mesh budget. When a repeater health monitor
watches the same repeater, MeshHound logs in with its password first.

## Managing the radio
Admins can change the radio from the **Radio** page without the MeshCore app:

- **This node:** its name, TX power (up to what the radio says it allows) and the position it advertises. The radio
  puts that position in every advert, so anyone on the mesh can see it; leave it empty to share none. Choose whether
  new nodes are added to the contacts as they are heard or wait for an admin to **Add** them.
- **Contacts:** each contact's stored route. **Find a route** floods one request and the node answers with its route
  both ways; **Trace** sends one packet along the stored route and back and shows the SNR at every repeater;
  **Forget the route** makes the next message flood; **Remove** takes it off the radio.
- **Adverts:** a zero-hop advert reaches only nodes in direct range; a flood advert crosses the whole mesh. Repeaters
  already advertise every 12 hours, so send one only after changing the name or position.

Adverts, route searches and traces transmit, so each one asks first, says what airtime it uses, and counts in the
hourly mesh budget; once the budget is used, they wait for the next hour. When MeshHound connects, it reads the
radio's clock and sets it from its own only when the radio is more than 10 minutes off and this computer's clock has
been set. **Counters** show the radio's own figures: uptime, airtime sent and received, noise floor and packets.

## Reminders and on-call
A critical monitor that stays down with nobody acknowledging it can remind you. Under **Alerts → Rules → Reminders for
critical outages**, set how often (for example every 30 minutes) and how many reminders at most (1 to 5). Off by
default.

- Each reminder goes to the alert targets again, unless you untick that.
- Pick up to three targets as an on-call list: the 1st reminder also goes to the first, the 2nd to the second, and so
  on. A target can be a mesh DM to another person or an Apprise service such as their phone.
- Reminders stop when someone acknowledges (on the monitor's page or with `!ack <name>`), the monitor comes back, or
  it is muted or in maintenance.
- Mesh reminders never use the last message of the hourly limit, and after a restart only the latest missed reminder
  goes out.

### Your own alerts
Anyone with an account can add their own alert target on their **Account** page: a direct message to their mesh node
(picked from the radio's contacts) or an Apprise URL such as their phone's ntfy topic. It doesn't get every alert:
it only hears about an outage when an admin picks that person as a step of the on-call list above. That keeps the
mesh quiet and leaves who is on call to the admin.

## Install as an app and browser notifications
MeshHound can be installed like an app on phones and computers, and can send alerts as browser notifications. Both
need MeshHound on **HTTPS** with a certificate the browser trusts (or opened as `localhost`): a reverse proxy
([docs/PROXY.md](docs/PROXY.md)) or `--cert`/`--key`. The self-signed `--tls` certificate works only on devices
set to trust it.

- **Install:** Chrome, Edge and Android show an **Install MeshHound** button in the header (× hides it for good in
  that browser). On iPhone and iPad, open it in Safari, tap **Share → Add to Home Screen**.
- **Offline:** if the server stops answering, the Status page keeps the last data with a "Last updated … ago, can't
  reach MeshHound" note until it's back. Opening MeshHound with no connection shows an offline page with the last
  known status. Only the style sheet, script, icons, that page and the last status are kept in the browser, never
  other pages; the status is forgotten when you log out.
- **Browser notifications:** an admin adds a **Browser push** target under **Alerts** (with the usual alert level,
  "when" and message templates). Then anyone can press **Turn on in this browser** on their **Account** page.
  Every browser that did gets the target's alerts; clicking one opens the monitor. On iPhone and iPad this works in
  the Home Screen app only (iOS 16.4 or later). Alerts go through the browser maker's push service (Google, Mozilla,
  Apple), encrypted so only the browser can read them; while the internet is down they wait, like Apprise alerts.
- MeshHound only sends to public https push addresses, so an account can't make it post into your network. For a
  push service of your own on the LAN, import a config file with `settings: {push_private_endpoints: true}`
  under **Settings**.

## Two-step sign-in
Each account can turn on two-step sign-in on its **Account** page: after the password, MeshHound asks for a 6-digit
code from an authenticator app on your phone (any app that does TOTP codes). MeshHound can't draw a QR code, so it
shows the key as text and as an `otpauth://` link: type the key into the app, or paste the link on the phone. Enter
one code to finish. You then get 10 recovery codes, shown once: each logs you in once if you lose the phone.

- You have 5 minutes after the password to enter the code. Each code works once, and wrong codes count towards the
  same lockout as wrong passwords.
- Admins can require it for every admin (**Settings → Users**). An admin without it is sent to the Account page
  after logging in and can't do anything else until it's on.
- An admin can turn it off for someone who lost their phone and their recovery codes (**Users → Manage**). On the
  server, `meshhound reset-password --reset-2fa NAME` does the same for a locked-out admin; leave the new password
  empty to keep the old one.

## Audit log
**Log → audit log** (`/audit`, admins only) lists what admins changed, sign-ins (including failed ones) and account
changes, apart from the monitor and radio events in the full log. Filter by user, by text and by date (days in the
alert time zone), and **Download CSV** to keep a copy. Passwords, keys and Apprise URLs are never written to the log;
a failed login with an unknown username shows as "an unknown username", in case a password was typed there.

## Message templates
Each alert target can use its own wording. Open the target on the **Alerts** page and expand **Message template**:
Apprise targets have a title and a body, mesh targets one short text. Leave a field blank for the built-in text.
Templates use Jinja syntax in a locked-down sandbox and see only these names:

- `event`: `down`, `up`, `still_down` (a reminder) or `test`
- `monitor`: `name`, `type`, `tags` (a list), `criticality`, `url` and `host` (never a password, token or query)
- `reason`, `duration` (how long it was down, on `up` and `still_down`), `since` (in the alert time zone)
- `instance`, `prefix` (the mesh prefix), and for grouped alerts `count`, `downs`, `ups` and `alerts` (each with the
  same fields)

```
{{ prefix }} {{ event|upper }}: {{ monitor.name }}{% if count > 1 %} (+{{ count - 1 }}){% endif %}
{% for a in alerts %}{{ a.event|upper }} {{ a.monitor.name }} {{ a.reason }}{{ " after " ~ a.duration if a.duration }}
{% endfor %}
```

**Preview** shows the message for two sample alerts, and for the mesh how many bytes it takes; mesh text is cut to the
mesh message size. A template with a mistake (an unknown name included) can't be saved. If one still fails when an
alert goes out, the built-in text is sent instead and the event log says why, so no alert is lost. Templates are
limited to 1,000 characters and a short running time. **Send test** uses the sample alerts with `event` = `test`.

**UP messages** can be turned off per target: it then only hears when something goes down.

**Digests:** set an Apprise target's **When** to *Collect into a daily or weekly digest*, and pick the time (and the
day for weekly). Its alerts are collected instead of sent, then one summary goes out: how many went down and came back,
each monitor's downtime, and what is still down. Digests are for Apprise targets only; a summary doesn't fit in a mesh
message. If MeshHound was off at digest time, the digest goes out when it starts, if that is within 12 hours;
otherwise its alerts go in the next one. While the internet is down a digest waits.

## Asking MeshHound from the mesh
Send `!status` and MeshHound answers with one line, like `MH: 12 OK, DOWN: NAS, Printer`. Turn it on under
**Alerts → Rules**:
- **Direct messages:** from the contacts you list (public-key prefixes).
- **Private alert channels:** anyone on a channel that already gets alerts. Never Public or a `#hashtag` channel, and at
  most one answer every 5 minutes per channel.

Both count toward the hourly mesh message limit. Off by default.

The contacts you list can also send these as direct messages (never on a channel, where anyone with the key could):
- `!ack <name>`: someone is on it. The outage shows as acknowledged on the monitor's page.
- `!mute <name> 1h`: no alerts from that monitor for a while (`30m`, `4h`, `2d`; one hour if you leave it out, a week at
  most). If it's still changed when the mute ends, you hear then. `!unmute <name>` ends it early.
- `!help`: the list.

A name can be any case, or the start of one monitor's name (`!mute nas` for "NAS backup"). The same buttons are on each
monitor's page.

## Backups
**Snapshots:** every day (or week; **Settings → Backups**) MeshHound saves a copy of its database in `backups/` in
its data folder (`/var/lib/meshhound/backups/`, or `./data/backups/` with Docker) and keeps the newest 7. The copy is
made while MeshHound runs, without pausing checks, and is skipped with a warning when less than 200 MB of disk is free.
A snapshot holds the database only; the key that opens saved passwords stays in `secret.key` beside it.

**Full backup:** **Download full backup** gives one `.tar.gz` file with a fresh copy of the database, `secret.key` and
a small `manifest.json` (MeshHound version, database version, when, and an ID for this install). Anyone with the file
can read your saved Apprise URLs and Bluetooth PIN, so keep it somewhere safe, or set a passphrase to encrypt it.

**Restore:** on the same or a new machine, install MeshHound, create any admin account, then **Settings → Backups →
Restore** with the file and `RESTORE` typed to confirm. A backup from a newer MeshHound is refused. The current data is
saved first as `backups/pre-restore-<date>.tar.gz` (restore that to undo), then MeshHound swaps the files, updates the
database if it's from an older version, and logs everyone out: log in with an account from the backup. A snapshot in the
list can be restored the same way.

Without the web page: stop MeshHound, copy the data folder (`meshhound.db` and `secret.key` together), start it again.

## Config file (meshhound.yaml)
Keep your monitors and alert targets in a file, for example in git. Put `meshhound.yaml` in the data folder
(`/var/lib/meshhound/`, or `./data/` with Docker), or point to it with `--config PATH` or `MESHHOUND_CONFIG`. MeshHound
applies it when it starts, on `sudo systemctl reload meshhound` (or `kill -HUP`) and on `meshhound config reload`.

```yaml
managed: merge            # or exclusive: the file is the whole list, and monitors made on the web are removed
settings:
  batch_seconds: 30
monitors:
  - name: NAS
    type: http
    config: {url: "https://nas.local"}
    interval: 120
  - name: Lights
    type: homeassistant
    depends_on: NAS
    config: {url: "http://192.168.1.5:8123", token: "${HA_TOKEN}", entity_id: sensor.ups_load}
targets:
  - name: Phones
    kind: apprise
    config: {url: "${NTFY_URL}"}
```

- It has the same shape as the config download, so `meshhound export -o meshhound.yaml` is a valid start.
- Monitors and targets are matched by **name**: change a setting and the same monitor (with its history) is updated;
  rename it and it is removed and made again. One already made on the web with that name is taken over.
- What the file made is read-only on the web ("Set in meshhound.yaml"); pause, resume, **Check now** and **Send test**
  still work. Remove it from the file and it is removed. Delete the file and it can be edited on the web again.
- `${NAME}` in any value is read from MeshHound's environment (`Environment=` in the service, `environment:` in
  Docker), so passwords and Apprise URLs needn't sit in the file. An unset name is an error; `$${` writes `${`. A blank
  password or Apprise URL keeps the one MeshHound already has saved for that name.
- Settings it may set: `instance_name`, `mesh_prefix`, `batch_seconds`, `mesh_budget_per_hour`, `mesh_max_bytes`,
  `outbox_max_tries`, `mesh_expire_hours`, `dm_attempts`, `retention_days`, `raw_retention_days`, `quiet_hours`,
  `time_zone` and `outage_summary` (a change on the web lasts until the file is applied again). The radio, users,
  MQTT and the webhook token are never read from it.
- The whole file is checked first. A mistake (unknown type or field, a name used twice, broken YAML) is logged with
  the monitor and field, nothing in it is applied, and MeshHound runs on with what it had.
  `meshhound config check [PATH]` checks a file and exits 1 on a mistake (with your shell's environment).

## Behind a reverse proxy
You can put MeshHound behind Caddy, nginx, Traefik or Nginx Proxy Manager, with its own name
(`meshhound.example.com`) or under a path on a site you already have (`example.com/meshhound/`). For a path, start
it with `--root-path /meshhound` (or `MESHHOUND_ROOT_PATH=/meshhound`); every link, cookie and push URL then stays
under that path. [docs/PROXY.md](docs/PROXY.md) has configs for each proxy and explains which forwarded headers
MeshHound trusts. Don't open it to the internet without a VPN or a second login on the proxy.

## Command line
The same things you do on the web pages, from a shell on the MeshHound box. Run them as the service user so they can
read the data folder: `sudo -u meshhound meshhound --data /var/lib/meshhound monitor list` (in Docker:
`docker compose exec meshhound meshhound monitor list`).

- `meshhound monitor list [--json]`: every monitor with its state and last check.
- `meshhound monitor add --name NAS --type http --set url=https://nas.local --set interval=120`: settings are
  checked like the web form, so a bad value gives the same message. `--set` also takes `retries`, `timeout`,
  `criticality` and `tags`.
- `meshhound monitor pause NAS` / `monitor resume 3`: by id or exact name.
- `meshhound test-alert Ops`: sends the alert target's test message, like **Test** on the Alerts page.
- `meshhound export [-o file] [--secrets]` and `meshhound import file`: the same file as Settings → Download / Upload.
- `meshhound config check [PATH]` / `meshhound config reload`: check `meshhound.yaml`, or check it and have the
  running server apply it (see "Config file" above).
- `meshhound doctor [--json] [--ble]`: checks ping, BlueZ, serial port permissions, the radio, free disk space, time
  sync, the meshcore version and the web port, one line each (✓ fine, ! worth a look, ✗ broken) with a fix. It
  exits 1 if anything is broken. `--ble` also looks for a Bluetooth radio.

Changes go straight into the database. If MeshHound is running, the command tells it to pick them up at once and
says so; if not, they take effect when it next starts. (The running server writes `local-api.json`, readable only
by its own user, to the data folder; the command uses it to reach the server on this machine only.)

## Bluetooth adapters for old kernels
*Bluetooth direct over USB* talks to a USB Bluetooth adapter itself, for boxes whose own Bluetooth can't (like the
UniFi Cloud Key Gen1). The Cloud Key's AR3012 is tested; CSR8510, Realtek RTL8761B and Broadcom BCM20702 dongles are
expected to work, and Realtek needs its firmware files. Run `meshhound check-ble` to see which adapter you have, what
to expect and whether firmware is missing. On a normal Linux box, plain **Bluetooth (BlueZ)** is easier.
[docs/HARDWARE.md](docs/HARDWARE.md#bluetooth-adapters-for-the-direct-path) has the full table.

## Project status
**v0.1: the first public release.** Its Bluetooth link has been tested with a Seeed WIO Tracker L1, but it has not yet seen
in long-term use. Planned next: repeater telemetry thresholds (e.g. battery voltage), a public status page, MQTT for
Home Assistant, a UPS/NUT monitor and a map of heard nodes. See [docs/DESIGN.md](docs/DESIGN.md) and the
[changelog](CHANGELOG.md).

Ideas, bug reports and pull requests are welcome. Please read [SECURITY.md](SECURITY.md) before reporting a security issue.

## Development
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pre-commit install            # optional: lint + format on every commit
ruff check . && ruff format --check .
coverage run -m pytest -q && coverage report
```

## Translating MeshHound
The web pages can be shown in another language. English is the original; MeshHound ships no other language yet.
Once a language is there, an admin picks it under **Settings → Language of the pages**. The choice is for the whole
install, not per person. Mesh and Apprise alerts, the event log, the command line and the API stay in English, and
any page text a translation doesn't cover yet shows in English.

To add a language (German as the example), with the development install below:

```bash
scripts/update-translations.sh new de   # makes meshhound/locale/de/LC_MESSAGES/meshhound.po
# translate the msgstr lines in that file (Poedit or any text editor), then:
scripts/update-translations.sh          # updates every language and compiles the .mo files
```

Run the script again whenever the code's strings change: new strings arrive empty, changed ones are marked fuzzy.
Commit the `.pot`, `.po` and `.mo` files together. Keep each `%(name)s` placeholder and any HTML tags in a string
as they are, and use `’` or `'` rather than `"` in button and confirm texts. Restart MeshHound to see a new language.

## Credits
- [meshcore_py](https://github.com/meshcore-dev/meshcore_py) by the MeshCore developers: the radio protocol.
- [Apprise](https://github.com/caronc/apprise): regular notifications.
- [Google Bumble](https://github.com/google/bumble): Bluetooth on old kernels.
- [msutara/uck-gen1](https://github.com/msutara/uck-gen1): Debian 11 for the Cloud Key Gen1.
- Inspired by [Uptime Kuma](https://github.com/louislam/uptime-kuma).

MIT License. MeshHound isn't affiliated with the MeshCore project.
