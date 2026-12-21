# Changelog

## 1.0.1 (2026-12-21)
A small update.
- **Cleaner logo:** the app icon, the browser-tab icon and the banner no longer have a thin white edge around
  their rounded corners.
- **Library updates:** FastAPI 0.168.3, python-multipart 0.0.36, opentelemetry-api 1.46.2 and platformdirs 4.16.0.
- A test that could fail when its network port was already in use now picks another port.

## 1.0.0 (2026-12-19)
The first stable release. Highlights since 0.2.0:
- **The mesh itself:** every node the radio hears, with signal history, an offline map of nodes that advertise a
  position, and a repeater's neighbours.
- **Manage the radio from its page:** name, TX power, position, contacts, route discovery, traces, and the radio's own
  counters; the radio's clock is set on connect when it is clearly wrong. Everything that transmits asks first and
  counts in the hourly mesh budget.
- **Security:** sign-in forms sent from other websites are refused, the webhook token is accepted only in its header
  (**move any `?token=` webhook to the `X-MeshHound-Token` header**), and an open `/metrics` hides monitor names.
- **Small boards:** ping works on kernels older than 4.3 (UniFi Cloud Key Gen1), and SQLite writes less to SD cards.
- **Errors in plain words:** the Radio page, check results, alert deliveries and the event log say what went wrong
  and what to do, instead of showing Python error names.
- Each version tag now gets a GitHub Release, so the one-line installer installs the latest release, not `main`.

### How it's tested
Every change runs about 1,900 automated tests on Python 3.11 to 3.14. They drive a simulated MeshCore radio
over its real protocol, run full sign-up-to-alert flows in a real browser (with accessibility checks on phone and
desktop, light and dark), install and upgrade MeshHound from scratch on Debian 11, 12 and 13 and Ubuntu 20.04,
22.04 and 24.04, build the Docker image for amd64, arm64 and armv7, and check against the newest MeshCore library.
Security scanners (CodeQL, Bandit, pip-audit, ShellCheck) run on every change too. MeshHound also runs day to day
on a UniFi Cloud Key Gen1 with a Seeed WIO Tracker connected over Bluetooth.

### Reliability and safety
- The installer says "Updated; your monitors, alerts and settings were kept" after an upgrade, instead of asking
  to finish setup.
- `install.sh --source` accepts a tarball address without `.tar.gz` (such as a codeload.github.com link).
- **The engine keeps going:** an error in one monitor's check, or in sending a batch of alerts, is logged and tried
  again instead of silently stopping that monitor or losing the batch. `/healthz` answers 503 with the reason when the
  database, the outbox or a monitor loop has stopped or fallen behind.
- **Database:** each upgrade step is all-or-nothing, and a database from a newer MeshHound is refused instead of
  being opened by an older one.
- **Mesh input is trusted less:** a node's position, name and signal change only from adverts the radio has verified;
  nodes are matched by key, and a name that several nodes share is refused; a repeater monitor with a password
  stores the node's key (a name typed on the form is swapped for it).
  Mesh commands older than 10 minutes, repeated, or posted in a room are not run. The allow-list keeps only real keys.
- **Channel alerts:** private channels are listed first; a public channel needs a tick confirming everyone in range
  can read the alerts. If the channel in that slot is removed or replaced on the radio, the alert is held with the
  reason instead of going to the wrong channel.
- **Accounts:** non-admin accounts can't point a personal notification at an address on the local network, and can
  send a test at most once a minute. Wrong passwords tried against a username no longer lock out its owner on a
  device they signed in from before. Changing your password or two-step settings with a wrong current password
  too often signs you out. Password hashing no longer stalls the rest of MeshHound.
- **Config import:** settings are checked like the settings page does; security settings (accounts, tokens, the
  allow-list) are never imported, and the page lists what was left out. Importing twice doesn't duplicate alerts.
- **Mesh airtime:** the hourly mesh budget counts every transmission (a direct message nobody acknowledged counts
  each attempt). Replies to mesh commands have their own allowance of 10 an hour, chat from the web page is limited
  to 30 messages an hour, and critical alerts are sent before others when the budget is short.

### Security
- Sign-in, two-step code and first-admin forms sent by a page on another website are refused (login CSRF), using the
  browser's `Sec-Fetch-Site` header, or `Origin` on older browsers.
- `/api/notify` takes the webhook token only in the `X-MeshHound-Token` header. `?token=` in the address is refused
  with a hint, since addresses end up in proxy and server logs. **If a webhook uses `?token=`, move it to the header.**
- `/metrics` open without a login no longer shows monitor names (only id and type); with a token or a login it does.

### Errors in plain words
- A Bluetooth radio that refuses the PIN now says so: "The radio refused the Bluetooth PIN…", with what to do,
  instead of `ProtocolError(smp/CONFIRM_VALUE_FAILED)`. A radio that can't be found, a radio that connects but
  doesn't answer (wrong firmware) and a lost link each get their own sentence.
- Check results, alert deliveries, push notifications, radio actions and config imports explain common failures
  (no answer, refused, no route, unknown name, bad certificate, permission denied) in everyday words. The technical
  details stay in the server log.
- Monitor checks that fail in an unexpected way are logged with the full error, so they can still be diagnosed.

### Mesh network
- Radio → **Every node heard** (T-307): each node the radio has heard, with its last SNR, RSSI and hops and a 7-day
  SNR chart; a page per node with SNR and RSSI charts and the times it was heard. The heard log keeps one entry a
  minute per node and follows **Keep every single check for**; the charts read hourly averages.
- A map of the nodes that advertise a position, drawn offline as SVG with a scale bar. Online map tiles
  (OpenStreetMap or another https tile server) are off until an admin turns them on, with a note on what the
  viewers' browsers then send.
- Admins can ask a repeater for its neighbours (one request over the mesh, confirmed first and counted in the hourly
  budget, logging in with a repeater health monitor's password when there is one). The map joins neighbours it can
  place with a line.

### Radio
- The Radio page manages the radio (T-308): admins set its name, TX power (limited to what the radio allows) and
  advertised position, choose whether new nodes are added automatically, add waiting nodes, find routes, trace them,
  forget a route or remove a contact, and send zero-hop or flood adverts. Everything that transmits asks first,
  explains the airtime, and counts in the hourly mesh budget.
- On connect, MeshHound sets the radio's clock only when it is more than 10 minutes off and this computer's clock has
  been set. The radio's own counters (uptime, airtime, noise floor, packets) show on the Radio page.

### Documentation
- The README has a row of badges (CI, Docker image check, license) and a short comparison with Uptime Kuma and
  MeshMonitor (T-505). The browser tests in CI now also record an outage demo with the fake radio as a GIF
  (`tests/test_demo_gif.py`, in the `screenshots` artifact), ready for the README.

### Changed
- SQLite runs with `synchronous=NORMAL` (safe in WAL mode), which writes far less often to SD cards.

### Installer
- On kernels older than 4.3 (UniFi Cloud Key Gen1) ping monitors failed with "ICMP blocked": the service can't get
  `CAP_NET_RAW` there, so the installer now allows unprivileged ICMP for the `meshhound` group
  (`/etc/sysctl.d/60-meshhound-ping.conf`, removed by `--uninstall`).

## 0.2.0 (2026-12-16)
The big hardening and features release. Highlights:
- **More monitor types:** JSON query, TLS certificate, mail server, domain expiry, Docker, Home Assistant, UPS (NUT),
  MQTT, SNMP, plus MeshCore repeater health (battery, noise, restarts, charts).
- **Alerting:** maintenance windows, acknowledge and mute (also from your phone over the mesh with `!ack`/`!mute`),
  escalation to an on-call list, message templates, digests, one outage summary when the internet comes back, and
  quieter dependency folding.
- **Safety:** saved passwords and notification URLs encrypted at rest, two-step sign-in, an audit log, read-only API
  tokens, login lockout that survives restarts, optional HTTPS.
- **Running it:** setup wizard, backups and restore, a `meshhound.yaml` config file, command line tools and
  `meshhound doctor`, Prometheus metrics, MQTT with Home Assistant discovery, serving under a sub-path, installable app.
- **Upgrading from 0.1.x:** the database is migrated on first start and existing secrets are encrypted with a new
  `secret.key` in the data folder. Back up the data folder (both files together) from now on.

### Alerts
- A monitor that goes down while one it depends on is already down is folded in without a new message (the event log
  records it). If it is still down once the parent is back, its alert is sent then; if it recovers first, nothing is.
- Mesh node monitors: leave **Down if not heard for** blank to get 13 hours for repeaters and room servers (they
  advertise every 12 hours) and 3 hours for other nodes.

### Fixes
- MQTT publishing could stop MeshHound from shutting down on Python 3.11 (a cancel lost inside `asyncio.wait_for`).
- With "reduce motion" turned on, every style change ran as a near-instant transition; transitions are now off.

### Installer
- On kernels older than 4.3 (UniFi Cloud Key Gen1) the service no longer fails with 218/CAPABILITIES: the installer
  leaves out `AmbientCapabilities`, which those kernels lack.

### Security
- Requests to `/api/…` without a login now get `401` JSON instead of a redirect to the login page. FastAPI's own
  `/openapi.json` (which listed every route) is gone; `/api/openapi.json` covers only the API and needs a login or token.
- A failed login with a username that doesn't exist is logged as "an unknown username", so a password typed into
  the username box never ends up in the event log.
- Login throttling now also counts per username (10 wrong passwords in 15 minutes locks that username, from any
  address) as well as per address (8 in 5 minutes), and the counts survive a restart. Behind a trusted reverse proxy
  it counts the real client address. A new password, set by an admin or with `meshhound reset-password`, lifts the
  lock. Failed logins in the event log show the address.
- Your account page lists where you're logged in (browser, address, last used) and can log out any of them, or all
  but this one. Admins can log a user out everywhere from Settings → Users.
- The Settings page no longer shows the webhook token in full: only its first four characters, with **Copy token**
  and **Copy command** buttons.
- A reverse proxy on another machine can now be trusted (`--forwarded-allow-ips`), so the session cookie is marked
  secure behind it too. Before, only a proxy on the same machine was believed.
- Apprise URLs and the Bluetooth PIN are stored encrypted, with a key file (`secret.key`) in the data folder.
  Existing ones are encrypted when you upgrade. Back up `secret.key` together with the database.
- The Alerts page no longer shows saved Apprise URLs in full: only their start (`ntfy://…`). Admins can press
  **Show URL**, which is written to the event log. Leave the field blank when editing to keep the saved URL.
- The config download leaves Apprise URLs and the Bluetooth PIN out unless you tick **Include secrets**. Apprise
  targets imported without a URL are added turned off.
- A monitor's push URL, which can report the monitor as up, is now shown to admins only.

### Added
- The web pages can be translated (T-317). Every page, button, help text and message goes through gettext
  catalogs in `meshhound/locale/`; an admin picks the language for the whole install under Settings once a
  translation exists (English only for now, so the picker stays hidden). `<html lang>` follows the choice, and text
  a translation lacks stays English. Alerts, the event log, the CLI and the API stay English.
  `scripts/update-translations.sh` extracts the strings (Babel, in the `dev` extra) and compiles the catalogs; see
  "Translating MeshHound" in the README.
- Config as code: monitors, alert targets and a few settings in `meshhound.yaml` (in the data folder, or
  `--config` / `MESHHOUND_CONFIG`), applied at start, on SIGHUP (`systemctl reload meshhound`) and on
  `meshhound config reload`. Matched by name; what the file made is read-only on the web (pause, resume and check
  now still work) and removed when it leaves the file; `managed: exclusive` makes the file the whole list. `${NAME}`
  reads secrets from the environment. A bad file is logged and changes nothing. `meshhound config check` checks a
  file. The installer's service gets `ExecReload`.
- Install as an app and browser notifications (T-315): a service worker keeps the static files and an offline page
  (with the last known status), the Status page shows "Last updated … ago, can't reach MeshHound" while the server
  doesn't answer, Chrome/Edge/Android get an **Install MeshHound** button and iPhones a hint on the Account page, and
  the app manifest has a 512 px icon and a scope that follows `--root-path`. A new **Browser push** alert target sends
  Web Push notifications (RFC 8291 encryption, VAPID keys made once and the private key stored encrypted) to every
  browser that turned them on from its Account page; a browser's subscription is removed when the push service says
  it's gone or the account is deleted. Push addresses must be public https addresses. Needs HTTPS or localhost.
- Read-only API and Prometheus metrics: admins make API tokens under **Settings → API and metrics** (shown once,
  stored as a SHA-256 fingerprint, last use shown, revoke at any time; making and revoking is logged). A token sent
  as `Authorization: Bearer mh_...` reads `GET /api/monitors`, `/api/monitors/<id>` (with 24-hour uptime),
  `/api/incidents` (paged, up to 500), `/api/radio` and `/api/status`, and nothing else. `/metrics` serves monitor,
  incident, radio, outbox and mesh-budget gauges in the Prometheus text format; it can be turned off or opened
  without a token. `/api/docs` lists every API endpoint with parameters and an example answer, without loading
  anything from the internet, and `/api/openapi.json` is its schema.
- Message templates per alert target: your own title and body (Apprise) or short text (mesh), in a sandboxed Jinja
  template with the monitor's name, type, tags, address, the reason, duration and time. A **Preview** shows the result
  and the mesh byte count. A template that fails when an alert goes out falls back to the built-in text.
- A per-target **UP messages** choice, for targets that only want to hear when something goes down.
- Digest targets: an Apprise target can collect its alerts and send one daily or weekly summary (counts, downtime per
  monitor, what is still down). A digest missed while MeshHound was off is sent on start if it was due within 12 hours.
- Two-step sign-in: each account can turn on authenticator app codes (TOTP) on its Account page, with 10 one-time
  recovery codes. Admins can require it for all admins, turn it off for a user who lost their phone, and
  `meshhound reset-password --reset-2fa` does the same from the server.
- An audit log page (Log → audit log): admin changes, sign-ins and account changes, filtered by user, text and date,
  with a CSV download. Changing the general or snapshot settings, taking a snapshot and downloading one are now
  logged too.
- Your own alerts: an Account page setting for a mesh DM to your node or an Apprise URL, which admins can put on the
  on-call list for reminders.
- Home Assistant and MQTT: MeshHound can publish each monitor's state and attributes, and the radio's, to an MQTT
  broker (retained, with `offline` as the last will), with Home Assistant MQTT discovery: one device, a connectivity
  sensor per monitor, and radio connected, battery and last-heard sensors. Off by default; set it up under Settings,
  with a **Test connection** button and a status line. The broker password is stored encrypted and left out of the
  config download unless you tick **Include secrets**.
- Command line tools: `meshhound monitor list|add|pause|resume`, `meshhound test-alert`, `meshhound export|import`
  (the same file as the Settings page) and `meshhound doctor`, which checks ping, BlueZ, serial permissions, the
  radio, disk space, time sync, versions and the web port and prints a fix for each problem. Changes reach a
  running MeshHound at once through a local-only endpoint, or apply at the next start.
- Backups (**Settings → Backups**): a snapshot of the database every day or week (newest 7 kept, skipped when the
  disk has under 200 MB free) in `backups/` in the data folder; **Download full backup** (database, `secret.key` and a
  manifest in one `.tar.gz`, optionally encrypted with a passphrase); and **Restore** from such a file or a listed
  snapshot. A restore checks the file first (manifest, database version, integrity, file names), saves the current
  data as a `pre-restore` backup, swaps the files without a restart and logs everyone out.
- Radio connections: the Radio page lists USB serial radios with their chip (CH340, CH9102, CP210x, FTDI, ESP32-S3 or
  nRF52 native USB) and USB ID, saves the stable `/dev/serial/by-id/…` name, and warns about a `ttyUSB`/`ttyACM` name.
  A serial port MeshHound may not open, one held by another program, or an unplugged radio gets a plain message on the
  Radio page and in the event log, with the `dialout` (or `uucp`) command or the Docker `devices:`/`group_add:` lines.
  A link that goes quiet (a Wi-Fi radio that dropped off) is found with a battery read after 3 silent minutes;
  reconnects wait 5 s doubling to 5 minutes, and the Radio page shows "Reconnecting in 40 s (attempt 3)". The Bluetooth
  form explains the default PIN `123456` and on-screen PINs, and a stale pairing (a re-flashed radio) gets a **Remove
  pairing** button that runs `bluetoothctl remove`, or clears Bumble's saved keys, and pairs again.
- Bluetooth direct over USB on more adapters: docs/HARDWARE.md has a table of common USB Bluetooth adapters (AR3012,
  CSR8510, Realtek RTL8761B, Broadcom BCM20702, Intel AX200/AX210, the Pi's built-in) with their USB IDs, firmware
  needs and whether they've been tested. `meshhound check-ble` lists the adapters plugged in with the matching row and
  says when Realtek or Intel firmware is missing and where to put it. When the adapter won't start, the Radio page
  now says why in plain words (missing firmware, no permission, or the kernel's `btusb` driver holding it, with the
  unbind command; MeshHound never unbinds it itself) instead of a raw error. The installer's udev rule covers every
  adapter in the table, even one plugged in later. The Cloud Key's AR3012 works as before.
- Reverse proxies and sub-paths: `meshhound serve --root-path /meshhound` (or `MESHHOUND_ROOT_PATH`, or the
  installer's `--root-path`) serves MeshHound under `example.com/meshhound/`. Links, forms, redirects, scripts,
  cookies (`Path=/meshhound`), the manifest and the push and webhook URLs all keep the prefix, whether or not the
  proxy strips it. New docs/PROXY.md with configs for Caddy, nginx, Traefik and Nginx Proxy Manager, and what
  MeshHound does with forwarded headers.
- Radio compatibility: MeshHound checks the installed meshcore library before it connects: a version outside
  the tested range (2.3.25 to 2.3.x, now also the install pin) gets one warning in the log and on the Radio page; if a
  part of the library MeshHound needs is missing, the Radio page and the event log say what and how to install a
  tested version, instead of retrying with a traceback. The Radio page also shows the companion protocol version and
  path hash size, and warns about firmware that doesn't report its board and channel slots. Radios using 2- or 3-byte
  path hashes and repeated ACKs (multi-acks) are covered by tests. A non-blocking CI job runs the radio tests against
  the newest meshcore release, and docs/HARDWARE.md has a firmware versions table.
- `docs/PLATFORMS.md`: notes for Raspberry Pi OS (Bookworm and Trixie, including the 512 MB Pi Zero 2 W), Armbian,
  DietPi, Ubuntu Server, Proxmox containers (USB serial passthrough) and VMs, TrueNAS SCALE, Unraid, Synology, QNAP,
  Windows (WSL2) and macOS, each saying what has and hasn't been tested.
- Templates in `integrations/`: a Home Assistant add-on (USB serial and Wi-Fi radios, data in the add-on's folder), a
  TrueNAS SCALE custom app YAML and an Unraid template. Tests keep their version, port and image in step with the code.
- The installer warns when a system has less than 1 GB of RAM and less than 256 MB of swap, which can make the
  install run out of memory on a Pi Zero 2 W.
- A setup wizard after the first admin account: radio (Bluetooth, USB serial with the plugged-in ports listed, or
  TCP/IP), a private alert channel with a random key shown once, a first alert target with **Send test**, and
  suggested monitors (internet, the router found from the default route, this MeshHound's web port), then a summary.
  Every step can be skipped. Admins see a **Finish setting up** banner until it's done or dismissed, and can run it again
  from Settings.
- The Status page groups monitors by their first tag (or **Other**), with up/down counts and folding remembered per
  browser, and an **Ungroup** switch. It has a search box (name, tag or type), sorting (custom order, name, problems
  first, last change), an **Only problems** filter (down or pending) and a **Compact** view, all remembered per
  browser. Admins can **Arrange** the cards by dragging or with ↑ ↓ buttons (saved for everyone), and **Select**
  several to pause or resume them at once; that also works as a plain form without JavaScript.
- Charts on each monitor's page: response time and uptime bars for 24 hours, 7 days, 30 days or 90 days, with failed
  checks shaded and gaps left open, plus a small table of the average, slowest and 95th percentile. A new
  **Incidents** page shows outages across all monitors for the chosen range, newest first, with a timeline strip per
  monitor. Both are plain SVG drawn by the server and work in the dark and light themes and without JavaScript.
- The Uptime Kuma import brings over notifications as Apprise alert targets: ntfy, Telegram, Discord, Pushover,
  Gotify, Slack, email (SMTP) and webhooks. URLs are stored encrypted; ones already present are skipped, ones turned off
  in Kuma are added turned off, and the rest are listed with the reason.
- **MQTT topic** monitor: subscribes to a topic (wildcards allowed) and judges the first message, retained ones
  included, optionally reading a value with a JSON path; optional login (password encrypted) and TLS. It never
  publishes. **SNMP value** monitor: one SNMP v1/v2c GET with an encrypted community string, compared like the JSON
  query monitor; TimeTicks also show as an uptime. Both are built in, with no new dependency. SNMPv3 isn't
  supported. The Uptime Kuma import maps MQTT and SNMP v1/v2c monitors.
- **Docker container** monitor: reads a container's state through the Docker socket or a TCP address (such as a
  socket proxy); down when it isn't running or, optionally, isn't healthy. The README explains the socket's risks.
- **Home Assistant entity** monitor: reads an entity's state over the REST API with a long-lived token (stored
  encrypted) and compares it like the JSON query monitor; shows the value with its unit.
- **UPS (Network UPS Tools)** monitor: talks to `upsd` directly and goes down on low battery, on battery (optional)
  or when the runtime left is short; shows status, charge, runtime and load. Optional login, password encrypted.
- The Uptime Kuma import maps Docker container monitors, with the Docker host when the backup has it; monitors it
  had to guess at are listed under **Check these** on the import page.
- **TLS certificate expiry** monitor for any host and port: down when the certificate has expired, isn't trusted or
  expires soon; shows the days left and the issuer. Can ignore trust errors (self-signed) and use STARTTLS on
  SMTP, IMAP and POP3 ports.
- **Mail server** monitor (SMTP, IMAP, POP3; plain, TLS or STARTTLS): checks the server's greeting, optionally for a
  text, and says goodbye without logging in.
- **Domain expiry** monitor using RDAP (through rdap.org): down within 30 days of expiry or when the domain isn't
  found. Checks daily by default, at most hourly.
- The Uptime Kuma import maps Kuma 2's SMTP monitors to mail server monitors.
- **HTTP request options:** website monitors can use any method, send headers and a body (JSON or raw), log in with
  basic auth or a bearer token (stored encrypted), and go down when the answer is slower than a limit.
- **HTTP(S) JSON query** monitor: reads a value from a JSON answer by a path like `data.items[0].status` and compares
  it with `==`, `!=`, `<`, `<=`, `>`, `>=` or `contains`.
- **Ping** can send up to 10 packets per check, with limits for packet loss and average reply time. One packet with
  no limits stays the default.
- The Uptime Kuma import maps HTTP method, headers, body, basic auth and JSON query monitors; imported passwords
  are stored encrypted.
- **Reminders and on-call** (Alerts → Rules): a critical outage nobody acknowledges can be repeated every N minutes,
  at most 5 times, to the alert targets and/or the next target on a three-step on-call list. Stops on acknowledge,
  recovery, mute or maintenance. Off by default.
- **Acknowledge** an outage and **mute** a monitor for 1 hour to a week, from the monitor's page or by direct message
  from an allowed contact: `!ack <name>`, `!mute <name> 1h`, `!unmute <name>`, `!help`. A muted monitor shows as
  "muted" on the Status page; a change still holding when the mute ends is alerted then.
- Maintenance windows (Status → Maintenance): once or every week, for every monitor, a tag or one monitor. No alerts
  during a window; a change that still holds when it ends is alerted then. The Status page marks monitors in
  maintenance.
- **MeshCore repeater health** monitor: battery, noise floor, airtime, TX queue and restarts of a repeater or room
  server, read over the mesh with its admin or guest password, with limits for each and charts of the last 7 days on
  the monitor page. It checks every 15 minutes by default (never more often than every 5, with a little jitter), and a
  failed check isn't retried sooner. See "Watching a repeater's health" in the README.
- MeshHound can now log in to a repeater as well as a room server, and ask a repeater or sensor for its status
  (battery, noise floor, airtime, TX queue, uptime, SNR) and telemetry. This is the groundwork for repeater health
  monitors.
- Monitor settings can hold a password. It is stored encrypted, never shown again on the edit page (leave it blank to
  keep it), and left out of the config download unless you tick **Include secrets**.
- Alert retries are now settings under Alerts → Rules: tries per alert (1 to 20), how long unsent mesh alerts are kept
  (1 to 72 hours) and how many times a mesh DM is sent while waiting for its ACK (1 to 5). The defaults are unchanged
  (5 tries, 12 hours, 3 sends). The wait between tries now stops growing at one hour.
- `!status` on private alert channels (off by default, under Alerts → Rules). MeshHound answers only on a channel it
  already sends alerts to, never on Public or a `#hashtag` channel, at most once every 5 minutes per channel, and
  within the hourly mesh message limit.
- A time zone setting under Alerts → Rules for quiet hours and the times in alert messages (for example
  `America/New_York`). Settings → Time shows the server's zone next to it. The Docker image now includes the time
  zone database.
- Optional HTTPS: `--tls` (or `MESHHOUND_TLS=1`) makes a self-signed certificate on first start and prints its
  fingerprint, also shown under Settings → Connection. `--cert`/`--key` use your own. The Docker healthcheck follows.
- `--forwarded-allow-ips` (`MESHHOUND_FORWARDED_ALLOW_IPS`): which reverse proxies to believe about https and the
  client's address. Default `127.0.0.1`, as before.
- IPv6 for ping and TCP port monitors, and for Internet anchors (`[2606:4700:4700::1111]:53`).
- Room servers in Chat: rooms on the radio are listed next to people, with a login box (rooms often use the guest
  password `hello`). Posts show their author. **Remember** keeps the password encrypted and logs in again after the
  radio reconnects, two seconds apart per room.
- The Radio page shows when each contact was last heard, with its signal (SNR, RSSI) and hop count.
- `docs/HARDWARE-CHECKLIST.md`: what still needs trying on real radios and boards.
- Uptime and average response time for the last 7, 30 and 90 days on each monitor's page, from hourly summaries
  kept with each check. Existing results are summarised when you upgrade.
- Settings: "Keep every check for" (default 7 days). Older checks are removed and only their hourly summaries are
  kept, so the database stays small with many monitors.
- A load and soak test harness (`tests/perf/harness.py`) and a weekly performance workflow; results are in
  `docs/PERFORMANCE.md`. The installer tests now check the install stays under 250 MB.
- Reproducible installs: `constraints.txt` pins every library MeshHound uses (and Bumble's) to an exact version
  that works on Python 3.11 to 3.14 and on amd64, arm64 and armv7. The installer uses it for fresh installs and
  upgrades (an upgrade moves libraries to the pinned versions too), and so does the Docker image. Installing a
  source without the file still works and says so. `scripts/update-constraints.sh` regenerates it, and a test checks
  that it pins every dependency within the ranges in `pyproject.toml`.
- Network edge cases: ping, TCP port, website, JSON query and TLS certificate monitors have an **Address family**
  setting (Any, IPv4 only, IPv6 only). With one family chosen, a host without that kind of address is down with a
  plain reason, like `nas.local has no IPv6 address`. IPv6 addresses work with or without brackets.
- DNS monitors ask the server you give directly, now also with a port (`192.168.1.1:5353`, `[fd00::53]:53`), and say
  `no answer from …` when it stays silent. The server must be an IP address; this is checked when you save.
- Ping says when ICMP is blocked: `Ping isn't allowed on this system (ICMP blocked)` when the system refuses to send
  it, and, when a ping gets no reply but a common TCP port (443, 80 or 22) answers, that ICMP looks blocked and which
  port to watch with a TCP monitor. That port check runs at most once an hour for each address.
- The internet monitor can also (or instead) fetch an HTTP endpoint that must answer 204, to spot captive portals
  and proxies: `A captive portal or proxy answered instead of the internet (HTTP 302)`. Off by default.
- The Uptime Kuma import brings over the IP family of HTTP monitors and the port of DNS monitors.
- `docs/design/multi-radio.md`: a design note for running more than one companion radio (data model, per-mesh
  budget, Bluetooth and serial limits, failover risks, a phased plan and open questions). Nothing is built yet.
- Contributor files: `CONTRIBUTING.md` (setup, tests and checks, pull request rules, mesh etiquette, migrations and
  the route security matrix), a code of conduct, issue forms for bugs (with `meshhound doctor` output), features and
  hardware reports, a pull request template, and the label list in `.github/labels.yml` with
  `scripts/sync-labels.sh` to apply it by hand.
- `examples/`: tested snippets for a Home Assistant automation, a cron backup and a systemd service and timer that
  ping a push monitor, an Uptime Kuma → mesh relay through the webhook, a Node-RED flow and a Prometheus scrape
  config. A test sends what each one sends to MeshHound's real routes.

### Changed
- Errors on web pages (page not found, not allowed, expired form, server error) show a MeshHound page with a way back,
  instead of a line of JSON. Addresses under `/api/` still answer in JSON. A server error page never shows its
  details; they go to the server log.
- Pages show times in your browser's time zone (they used to show the server's). Without JavaScript they show UTC.
- Ping monitors no longer need root or the `ping` command: MeshHound sends ICMP itself where the system allows it
  (most do), falls back to the `ping` command, and otherwise says plainly what to change or suggests a TCP monitor.
- When the internet comes back, each Apprise target gets one outage summary (how long it was down, what else went
  down and whether it's back) in place of every alert held during the outage. Turn it off under Alerts > Rules to get
  the held alerts as before. The separate "Internet back up" alert is no longer sent to Apprise, since the summary
  says it.
- History is kept for 90 days by default (was 30), so 90-day uptime is available. A value you saved in Settings is
  kept. After upgrading, single check results older than 7 days are removed at the next hourly clean-up; their hourly
  summaries stay.

### Fixed
- Phones, large text and the keyboard: no page scrolls sideways on screens down to 320 px or with text at 200% (wide
  tables scroll in their own box; long names, URLs and keys wrap; status cards and form rows no longer need 300 px).
  Text sizes follow the browser's font-size setting, and form fields stay at 16 px or more so iPhones don't zoom in.
  A **Skip to content** link comes first on every page, everything you can Tab to shows a focus ring in both themes,
  and Escape leaves Arrange and Select on the Status page. "Reduce motion" turns off any animation and smooth
  scrolling. On iPhones installed as a home-screen app, the page keeps clear of the notch and home bar.
- Apprise no longer breaks sends on Python 3.11 and 3.12 when warnings are turned into errors
  (`PYTHONWARNINGS=error`): its `imghdr` import warning is ignored in the notifier. On 3.13 and 3.14, where
  `imghdr` is gone, Apprise works without it.
- On the Status page, the live refresh no longer overwrote a critical monitor's "critical" label with its status.
- Bluetooth direct over USB (Bumble) always lets go of the adapter: after a failed connection attempt (it is opened
  again on the next try, so a replugged dongle recovers), when switching to another radio type and when MeshHound
  stops. A scan that finds no radio can no longer be left running. The Radio page only accepts adapter names like
  `usb:0`, `usb:0CF3:3004` or `serial:/dev/ttyUSB0`, and a missing adapter is reported by name.
- Quiet hours follow the wall clock across daylight saving changes, and a container running on UTC no longer
  starts them hours early or late once you set your time zone.
- An Internet anchor written as a bare IPv6 address was read as host and port; a mistyped anchor now says which one
  is wrong instead of failing the whole check with an error.
- The Radio page now reads every channel slot the radio has (MeshCore builds have 8 to 40), not just slots 0 to 7,
  and shows the board, firmware and slot count. Creating a private channel offers only free slots, up to the last one.
- Changing the monitor type while adding or editing a monitor no longer reloads the page and loses what you typed.
  Each type keeps its own values, and a shared field such as the host carries over (for example from Ping to TCP port).
- Stopping or restarting MeshHound no longer loses alerts still waiting to be grouped: they are sent before it stops
  (it keeps sending for up to 5 seconds, inside Docker's 10-second stop time) or, if time runs out, on the next start.
- An alert that was being sent at the moment MeshHound stopped is no longer at risk of arriving twice. After the
  restart it shows as "interrupted" on the Alerts page, with a warning in the event log, instead of being sent again.
- A "MeshCore node last heard" monitor now goes by when MeshHound's own radio last heard the node (an advert, a path
  update or a message), not by the time in the node's advert, which comes from the node's clock and can be wrong or
  zero. Time when the radio wasn't connected doesn't count against the node, so a node isn't reported down just
  because MeshHound was offline.
- The dashboard reads every monitor's status bars in one database query instead of one per monitor, so it stays quick
  with many monitors while checks are being saved.
- Idle memory stays at about 63 MB with an Apprise target set up (it was 85 MB): Apprise now sends from a short-lived
  helper process, so its plugins are no longer loaded into the server. Adding an Apprise target no longer pauses the
  server while the URL is checked.
- HTTP monitors share one TLS setup instead of loading the certificate bundle for every check. With 200 monitors,
  memory use fell from about 190 MB to 95 MB, CPU use by three quarters, and the dashboard's slowest status
  requests from 2 seconds to 65 ms.
- Installer: `--port` on a re-run now changes the port (it was ignored in favour of the old one); `--uninstall`
  removes the `meshhound` command link and reloads systemd; `--purge` without `--uninstall` stops with an error instead
  of installing; `--help` lists every option.
- Creating a private channel on the Radio page ended in an error page instead of showing the new channel's secret
  (the channel was created on the radio, but the secret was never shown).
- Mesh alerts that were waiting for the radio go out as soon as it reconnects, instead of at their next 15-second retry.
- "Check now", and deleting a monitor whose name has an emoji or other non-Latin-1 text, no longer end in an error
  page (the confirmation message couldn't be stored in its cookie).
- Mesh alerts no longer cut names that fit: the UP list gets the room the DOWN list doesn't need, and a name list
  never runs past its share of the message. Messages still never exceed the byte limit.
- Uptime Kuma import: a monitor it can't read is listed as skipped with the reason, instead of stopping the import
  partway or crashing. Imported monitors get the same checks and limits as the monitor form (for example a ping
  monitor needs a host; interval, retries and timeout are kept within the form's bounds).
- Restoring a MeshHound config file checks the file even when Python runs with optimisations (`-O`).
- Accessibility: every form field now has a label that screen readers announce, the chat history can be scrolled
  with the keyboard, and messages and errors are announced. Primary buttons use navy text on the brand orange, and the
  light theme's notices, links and sent chat bubbles have enough contrast to read.

### Development
- Lint and format with `ruff` (config in `pyproject.toml`), a `pre-commit` config, and a coverage gate in CI
  (`coverage run -m pytest`; the floor rises as tests land). The codebase was reformatted once; no behaviour changes.
- A fake MeshCore companion radio for tests (`tests/fakeradio.py`, see `docs/TESTING.md`) and radio integration tests:
  connect, contacts and channels, channel send/receive, DM ACK and no ACK, link loss with reconnect, and alerts queued
  while the radio is down. A per-test timeout stops a hung test from stalling CI.
- Route security matrix (`tests/test_route_security.py`): every route must be classified (public, token, user,
  chat, admin), or the build fails. It checks anonymous redirects, role 403s, CSRF on every POST, that GETs change
  nothing, and push and webhook token handling.
- Property and fuzz tests (`tests/test_properties.py`, Hypothesis, derandomized so every run checks the same inputs):
  mesh text stays within the byte limit and valid UTF-8 for any names, prefixes and limits; the monitor state machine
  matches a reference model (retries, incidents, alerts, flap filtering); monitor config cleaning and the Uptime Kuma
  import fail only with a clear error on junk input.
- Docker checks on every pull request: the amd64 image is built and started on a named volume, and CI checks that
  it becomes healthy, answers `/healthz`, runs as a non-root user, can ping, can write to `/data`, and that
  `--version` works. A weekly job builds amd64, arm64 and armv7 without publishing.
- Security scanning on pull requests, on main and weekly: `pip-audit` (any known vulnerability in the installed
  dependencies fails the build), `bandit` (medium and high findings fail) and CodeQL for the Python code and the
  workflows. Dependabot opens weekly grouped updates for Python packages and GitHub Actions.
- Workflows use current action versions (Node 24), least-privilege permissions, and cancel superseded runs.
- End-to-end alert flows (`tests/test_e2e.py`): the real monitor, batch and delivery loops against the fake radio,
  a local HTTP service and a local Apprise `json://` capture server. Covers down and back up with the incident
  closed, an internet outage holding Apprise until the internet is back, and dependency folding across batches.
- Browser tests (`tests/test_browser.py`, Playwright and axe, extra `e2e`): the whole admin flow in Chromium, plus
  screenshots of every page on phone and desktop in dark and light, with no serious or critical accessibility
  findings allowed.
- Installer test matrix: `install.sh` in systemd containers on Debian 11 to 13 and Ubuntu 20.04 to 24.04 (fresh
  install, re-run, port change, upgrade from v0.1.1, uninstall, purge), without systemd, and weekly on arm64 and armv7.
  `shellcheck` runs on the installer scripts.
- CI tests Python 3.11 to 3.14, with the pinned library versions from `constraints.txt`.

## 0.1.1 (2026-12)
- Docker image now builds on armv7 (compiles the few dependencies without prebuilt ARM wheels).
- Lighter install: plain `uvicorn` instead of `uvicorn[standard]`.

## 0.1.0 (2026-12)
First public release.
- Monitors: ping, TCP port, HTTP(S) (status codes, keyword, TLS expiry), DNS, internet reachable, push/heartbeat,
  MeshCore node last heard. Retries, intervals, importance (critical/normal/info), tags, dependencies, pause.
- Alerts: state changes only, grouped per batch, flap-safe, dependency folding, quiet hours, per-target importance.
- Delivery: MeshCore private channel or direct message (ACK + retry), Apprise (100+ services), a persisted queue,
  an hourly mesh airtime budget, and outage mode (mesh first; regular notifications held until the internet is back).
- Radio: Bluetooth (BlueZ), Bluetooth direct over USB (Bumble, for old kernels like the UniFi Cloud Key Gen1),
  USB serial, Wi-Fi/TCP. Auto-reconnect, private channel creation, adverts, contacts.
- Web GUI: phone-first, dark/light themes, admin + users, mesh chat, log, Uptime Kuma import, YAML backup/restore,
  inbound webhook to the mesh, `!status` replies over DM (opt-in).
- Install: guided one-line installer (systemd), Docker image (amd64/arm64/armv7).
