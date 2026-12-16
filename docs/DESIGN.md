# MeshHound — design (updated for v0.1.0, 2026-12-15)

> An Uptime-Kuma-style watchdog for your home lab that still reaches you over **MeshCore** LoRa when the internet or
> power is down — and lets you use your home MeshCore node from anywhere while things are up.

## 1. Who it's for
Home-lab and off-grid folks with a MeshCore companion radio who want to know when their **main stuff** goes down
(internet, router, NAS, server, Home Assistant, cameras, websites), even during an outage. Runs on anything small:
old SBCs (Pi Zero 2 W and up), old PCs, a VM or a NAS container. The UniFi Cloud Key Gen1 is the showcase build.

**Non-goals:** replacing Home Assistant automations; flooding the mesh with chatter; public internet exposure by default;
Meshtastic support.

## 2. Features
### v1 (MVP)
**Monitors** (Kuma-style, any target): ping/ICMP, TCP port, HTTP(S) (status code, keyword, TLS-expiry), DNS record,
"internet reachable" (several anchors), push/heartbeat URL (something checks in, or it's down), MeshCore node last-heard
(e.g. a repeater went quiet), MeshCore repeater telemetry thresholds (e.g. battery < X V).
Per monitor: interval, retries before DOWN, timeout, tags/groups, criticality (critical / normal / info), maintenance
windows, pause.

**Alert engine**
- State changes only (UP→DOWN, DOWN→UP) with retries/debounce; flap damping; per-monitor cooldown.
- **Routing rules:** which monitors/criticalities go to which targets; **quiet hours**; "only when internet is down, use the
  mesh" vs "always also send to the mesh".
- **Outage mode:** when "internet reachable" is DOWN, regular notifications are queued and the mesh becomes the primary path;
  one compact **outage digest** on the mesh instead of one message per monitor; full report via regular channels when back
  (one outage summary per target in place of the held alerts; a setting turns this off).
- **Grouping:** "5 services down (likely: router)" instead of five messages; dependency hints (monitor A depends on B).

**Delivery targets**
- **MeshCore**: private channel (default; random key, not a `#name` channel) and/or DMs to contacts, with ACK tracking for
  DMs, bounded retry, persisted queue (survives reboot), airtime budget (msgs/hour), ≤ 130-byte messages with smart
  abbreviation.
- **Regular notifications** via **Apprise** (100+ services: ntfy, Pushover, Telegram, Discord, email, Home Assistant, …).
- Inbound **webhook** → mesh (lets Uptime Kuma / HA / scripts send through MeshHound).

**Remote node use (gateway)** — while power + internet are up: web chat for channels + DMs, contacts, message history,
send advert, node/radio status, repeater status/telemetry requests. Optional mesh commands (e.g. `!status` from an allowed
contact → short status reply), off by default.

**Web GUI** (phone-first, responsive): dashboard (status tiles, uptime bars, response-time sparkline), monitor editor,
alert rules, notification targets (test button), radio page (connection, pairing, signal), mesh chat, logs/events,
settings, backup/restore of config. Everything editable live (no restarts).

**Users**: one **admin** (everything) + **users** (view dashboards/chat; optional per-user permissions: chat, ack alerts).
Local accounts, hashed passwords, sessions; optional TOTP 2FA later. HTTPS via reverse proxy docs + built-in self-signed
option.

**Import**: Uptime Kuma backup JSON → monitors, tags, intervals (notification mappings best-effort).

**Data/logging**: SQLite with retention settings — check results (every check for 7 days, hourly summaries for the history
period, 90 days by default), incidents, alert deliveries (sent / acked /
failed), mesh traffic seen (adverts, SNR/RSSI, neighbors), repeater telemetry history. CSV export.

### Later (v1.x / v2)
Status page (public, read-only, opt-in); MQTT discovery → Home Assistant; UPS/NUT monitor type; SNMP; certificate/domain
expiry; local BLE sensor logging; mesh map of heard nodes; multi-radio; PWA push; i18n; HA add-on packaging.

## 3. Architecture
```
            ┌────────────── MeshHound (one process) ─────────────┐
 browser ──▶│ Web UI + JSON API (FastAPI/Starlette, Jinja + JS)  │
            │ Scheduler ─▶ Monitor runners (async, plugin types) │
            │ Alert engine ─▶ Router ─▶ Delivery queue (SQLite)  │
            │        ├─▶ Mesh sender ─┐   └─▶ Apprise sender     │
            │ Radio manager (meshcore_py: BLE / TCP / serial) ◀──┘│
            │ Store: SQLite (config, state, history, queue)       │
            └─────────────────────────────────────────────────────┘
```
- **Python 3.12+**, asyncio throughout. Deps kept small: `meshcore` (official), `fastapi`/`starlette` + `uvicorn`, `jinja2`,
  a small vanilla-JS file for live refresh (no htmx after all), `apprise`, `aiosqlite`, `argon2-cffi`, `pyyaml`, `httpx`,
  `dnspython`. Optional `bumble` for Bluetooth on old kernels. No Node toolchain.
- **Radio manager** owns the single companion connection; auto-reconnect with backoff; health shown in UI; supports BLE
  (pairing PIN), TCP (Wi-Fi companions, :5000) and USB serial. MeshHound does **not** take over the radio's contacts/channels
  beyond what the user enables.
- **Apprise** runs in a short-lived helper process (`python -m meshhound.notify`) for each send and each URL check.
  Apprise loads about 230 plugin modules the first time it reads a URL, and Python can't unload them; in the helper,
  that memory is freed when it exits.
- **Config** lives in SQLite (edited from the GUI); export/import as YAML for backup and "config as code".
- **Footprint targets:** < 80 MB RAM idle, < 250 MB disk incl. Python; works on 512 MB devices.

## 4. Install (one go, guided)
1. **One-liner** (Debian/Ubuntu/Raspberry Pi OS, x86_64/arm64/armv7): downloads `uv`, which installs its own Python 3.12
   (so the system Python doesn't matter), installs MeshHound into `/opt/meshhound`, creates a service user + systemd unit,
   asks 4 questions (port, admin user, radio type, start now?), prints the URL + QR code.
2. **Docker / Compose** (multi-arch image): for VMs, NAS, unRAID/TrueNAS; BLE via host D-Bus (documented), TCP radios
   simplest.
3. **First-run web wizard:** create admin → connect radio (scan BLE / enter IP) → pick or create the private channel →
   add a notification target (test) → add first monitors (suggested: internet, router/gateway, this host) → done.
4. Upgrades: `meshhound update` (or re-run installer); config + DB migrations automatic with backup first.

## 5. Mesh etiquette (built in)
State-change only; digest in outage mode; per-hour airtime budget; no periodic heartbeats on shared channels; private
channel by default; ACK-tracked DMs with capped retries; clear "sent / acked / failed" in the UI.

## 6. Security
LAN/VPN by default; argon2 passwords; login throttling; CSRF + same-site cookies; roles; audit log of admin changes;
webhooks need a token. v0.1 stores secrets (Apprise URLs, BLE PIN) in the 0600 SQLite file; encryption at rest is a
later item.

## 7. Build order
0. **Spike (risk first):** Cloud Key Gen1 → BLE → WIO Tracker L1 companion: pair, send/receive channel + DM, reconnect after
   radio power-cycle, 24 h soak. Then T114. Measure RAM/CPU.
1. Core: store, scheduler, ping/TCP/HTTP/DNS/internet monitors, alert engine, mesh + Apprise senders, queue.
2. Web GUI: auth/roles, dashboard, monitor + rule + target editors, logs.
3. Gateway: chat, contacts, history, radio page.
4. Kuma import, webhook-in, repeater telemetry/last-heard monitors, outage digest.
5. Installer + Docker + first-run wizard; docs; screenshots; v0.1 release.
6. YouTube: e-waste Cloud Key → off-grid home watchdog (script + shot list).

## 8. Repo layout
```
meshhound/          python package (app, monitors/, notify/, radio/, web/templates, web/static)
install.sh          guided one-liner installer
docker/             Dockerfile, compose.yml
docs/               DESIGN.md, INSTALL.md, HARDWARE.md (Cloud Key Gen1 guide, credit msutara/uck-gen1), FAQ.md
tests/
LICENSE (MIT)  README.md  CHANGELOG.md  pyproject.toml
```

## 9. v0.1.0 status (2026-12-15)
Done: build-order items 1-3 and most of 4-5 (Kuma import, webhook-in, last-heard monitor, grouping/outage handling,
installer, Docker, first-run page). Not yet: repeater telemetry thresholds, maintenance windows, TOTP, the multi-step
first-run wizard (v0.1 has a first-run admin page that leads to Radio → Alerts), secrets encryption at rest.

## 10. Browsers and accessibility
**Supported:** Safari on iPhone and iPad (also installed as a home-screen app), Chrome on Android, Firefox, and
Chrome or Edge on the desktop, in their versions of the last two years. Screens down to 320 px wide, the browser's
large-text settings (up to 200%), keyboard only, and "reduce motion".

**How the pages are built for it** (plain CSS in `style.css`, no framework):
- Font sizes and text boxes are in `rem`/`em`, so they follow the browser's text size; the only `px` font size is the
  16 px floor on form fields (iOS Safari zooms in on smaller ones), and it carries a comment saying so. Grid columns
  use `min(…, 100%)` so a card never needs more than the screen.
- Wide tables scroll sideways inside their own `.table-wrap` box, never the whole page; while one does, `app.js` makes
  it a named, focusable region so the keyboard can scroll it. Long names, URLs and keys wrap.
- A **Skip to content** link is the first Tab stop on every page; everything the keyboard reaches has an orange
  `:focus-visible` ring (in the header it stays the light orange, since the header is navy in both themes). Escape
  leaves **Arrange** and **Select** on the Status page; the ↑ ↓ buttons move cards without dragging.
- `prefers-reduced-motion: reduce` turns transitions and animations off, and `app.js` only scrolls smoothly (new chat
  messages, a moved card) when it isn't set.
- iOS: `viewport-fit=cover` with `env(safe-area-inset-*)` padding for the notch and home bar; `dvh` after a `vh`
  fallback; date and time fields keep their height. Firefox: the details marker is styled with `::marker`;
  `scrollbar-gutter` stops the page shifting when a scrollbar appears. Newer CSS (`:has()`, nesting, `color-mix()`)
  isn't used.

**How it's tested:** `tests/test_accessibility_static.py` (runs everywhere) reads `style.css`, `app.js` and the pages:
the reduced-motion rule and a global focus ring are there, no `px` font size without a comment, every `vh` has a
`dvh`, no newer CSS, every table is in a `.table-wrap`, and the skip link is the first focusable element. In CI,
`tests/test_browser.py` (Chromium) also checks that no page scrolls sideways at 320, 390 and 1280 px, that key pages
still fit with text at 200% and reduced motion on (and nothing animates), and walks each page with Tab: the first stop
is the skip link, every stop is visible with a focus ring, and Tab reaches the end. Safari, Firefox and real phones
are checked by hand (docs/HARDWARE-CHECKLIST.md).
