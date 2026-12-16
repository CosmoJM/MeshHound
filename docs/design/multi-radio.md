# Multi-radio: design note (T-318)

Status: **proposal**, nothing built yet. Written against the code as of 16 December 2026 (v0.1.1 plus the
Unreleased work, database migration 16, including the meshhound.yaml config file and browser push).

Today MeshHound talks to exactly one MeshCore companion radio. This note works out what it would take to run more
than one, with alert targets and mesh monitors picking a radio, and recommends how far to go for v1.0.

## 1. Use cases

1. **Two sites, one radio each.** A house and a cabin, each with its own companion radio on its own mesh, watched
   from one MeshHound and one dashboard. Alerts about the cabin go out on the cabin's mesh.
2. **A spare radio at one site.** A USB serial radio as the main path and a Bluetooth (or Wi-Fi) radio as a backup on
   the same mesh, so a radio that hangs, loses its pairing or gets unplugged doesn't silence mesh alerts.
3. **Two meshes at one site.** Two radios on different presets or regions (for example a local community mesh and a
   private one on another frequency), with some targets on each.

Case 1 already works today with **one MeshHound per site** (each on its own small box). Multi-radio would only add the
single dashboard. That matters for the recommendation in section 9.

**Non-goals**
- Bridging meshes: passing messages from one radio's mesh to another's. That is a repeater's job, would break the
  "no chatter" rule, and has its own etiquette problems.
- Meshtastic radios (still a non-goal in docs/DESIGN.md).
- Load balancing, or sending the same alert over two radios "to be sure". One alert goes out once.
- More than a handful of radios. A cap of 4 keeps the pages and the memory use simple.

## 2. What is tied to "the radio" today

| Where | What assumes one radio |
|---|---|
| `db.py` | The `radio` setting (one JSON object: type, address, sealed PIN, transport, host/port, serial port/baud). `seal_plain_secrets` seals its PIN. |
| `radio/manager.py` | One `RadioManager`: link, reconnect with backoff, idle probe, send lock, contacts (held by the radio itself, read through `mc.contacts`), channels, room logins, Bumble keys in `<data>/bumble-keys.json`. |
| `core.py` | `Hub.radio` (25 uses). The outbox sends every mesh target through it; "radio not connected" pushes a row back 15 s; the hourly budget counts all `mesh_messages` sent by MeshHound; escalation and `!status` replies share that budget; `_on_node_heard` writes `mesh_nodes`; `run_check` builds `Ctx` from this radio's contacts, `since` and `node_status`; room re-login after a connect. |
| Tables | `targets.config` holds `channel_idx` (a slot on *this* radio) or `contact` (a key prefix in *this* radio's contacts). `mesh_messages` and `mesh_nodes` have no radio column. `outbox` doesn't record which radio sent a row. |
| `web/app.py` | `/radio` page and form, `/radio/{action}` (advert, refresh, unpair, channel), setup wizard radio and channel steps, target forms (channel and contact pickers), chat, personal DM targets on the account page (14 uses). |
| `web/api.py` | `/api/radio`; `/metrics` gauges `meshhound_radio_connected` and `meshhound_radio_battery_percent` with no labels, `meshhound_mesh_messages_sent_last_hour`. |
| `mqtt_out.py` | `<base>/radio/state` and `/attributes`, discovery ids `radio`, `radio_battery`, `radio_last_heard`. |
| `configio.py` | Exports the radio (PIN only with secrets) but **never imports it**: radio settings are hardware-specific. |
| `backup.py` | A full backup is a database copy plus the vault key, so the radio setting comes along. Bumble keys are not in it. |

There is no alert for the radio itself: a radio going down is an event-log line, an MQTT state and a metric.

## 3. Data model

### 3.1 A `radios` table
One row per radio, replacing the `radio` setting. Migration 17 (append-only, plain SQL, so it runs in `migrate()` and
is easy to test from a v0.1.1 database):

```sql
CREATE TABLE radios (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, mesh TEXT NOT NULL DEFAULT 'default',
    config TEXT NOT NULL DEFAULT '{"type":"none"}', enabled INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
INSERT INTO radios(id, name, config, created) VALUES (1, 'Radio',
    COALESCE((SELECT value FROM settings WHERE key = 'radio'), '{"type":"none"}'),
    CAST(strftime('%s', 'now') AS REAL));
ALTER TABLE outbox ADD COLUMN radio_id INTEGER;
ALTER TABLE mesh_messages ADD COLUMN radio_id INTEGER;
```

- **Radio 1 always exists** and is the default. Every existing install ends up with exactly its current radio as
  row 1, PIN still sealed (the JSON is copied as is).
- `config` keeps today's JSON shape, so `RadioManager.configure` and the form code don't change.
- `mesh` is a short label the admin sets: radios with the same label are on the same mesh (section 3.4).
- The old `radio` setting is left in place but no longer read or written. A downgrade then finds the radio it had at
  upgrade time. (Changes made after the upgrade are not carried back; that is acceptable for a downgrade.)
- `seal_plain_secrets` seals PINs in `radios.config` too.
- `radio_id` NULL in old `outbox` and `mesh_messages` rows means radio 1.

### 3.2 Per-radio state
- **Contacts** already live on each radio. Nothing to store.
- **Channels** are slots on each radio. A slot number only means something together with a radio.
- **Heard nodes:** `mesh_nodes` stays as the "heard by any radio" summary (what the dashboard and the node monitor use
  now). Phase 2 adds `mesh_heard(radio_id, pubkey, last_heard, snr, rssi, path_len)`, primary key
  `(radio_id, pubkey)`, `WITHOUT ROWID`, for monitors pinned to one radio and for showing which radio hears a node
  best. That is two small upserts per heard event instead of one.
- **Chat history:** `mesh_messages.radio_id`. The chat page filters by radio.
- **Outbox:** `outbox.radio_id` is set when a row is claimed (`_claim`): the radio that actually tried to send it.
  Failover (section 5) depends on it.
- **Room logins** are per link and already sit on the manager. `room_passwords` stays one setting keyed by node key;
  re-login runs on each radio that has that room in its contacts.
- **Bumble keys:** radio 1 keeps `bumble-keys.json`; others use `bumble-keys-<id>.json`.

### 3.3 Targets and mesh monitors pick a radio
No schema change: a `radio` key in the JSON config of mesh targets (`mesh_channel`, `mesh_dm`) and of the
`mesh_node` and `mesh_repeater` monitors.

- Missing, or `1`: radio 1. Every existing row behaves exactly as today.
- A radio id: that radio only.
- `"any"` (phase 3): any connected radio on the same mesh as the target's home radio. A channel target then also needs
  to know which slot holds the same channel on the other radio (section 5).

For monitors, `run_check` builds `Ctx` from the chosen radio: its contacts, its `since`, its `node_status`. A
`mesh_node` monitor set to "any" reads `mesh_nodes` (as now); one set to a radio reads `mesh_heard`.

### 3.4 Budget: per mesh, not per radio
The hourly budget exists to protect **airtime**, and airtime belongs to a mesh, not to a radio. Two radios on the same
mesh with a budget each would double what MeshHound may put on the air, which is exactly what the budget forbids.

**Recommendation:** one budget per `mesh` label. `_mesh_sent_last_hour(mesh)` counts `mesh_messages` sent by
MeshHound through any radio with that label. All radios start with the label `default`, so with no extra setup the
budget stays global, as today. An admin who adds a radio at another site, or on another preset, gives it its own label
and it gets its own budget of the same size. One `mesh_budget_per_hour` setting still applies to each mesh; a
per-mesh number can come later if anyone asks.

Telling meshes apart automatically isn't reliable: two radios on the same preset may be far apart and never hear each
other, and frequency, bandwidth and spreading factor say nothing about that. The Radio page can **warn** when radios
with the same label report different radio settings (`freq`, `bw`, `sf` from the self info), since those can't be on
one mesh.

Escalation reminders and `!status` replies already share the budget; they count against the mesh of the radio that
sends them.

## 4. Runtime

### 4.1 One manager per radio
`Hub.radios: dict[int, RadioManager]`, built from the `radios` table at start and on every change to it.
`Hub.radio` stays as a property that returns radio 1, so phase 1 doesn't touch the 25 uses in `core.py` and the 14 in
`web/app.py`; they move over one feature at a time in phase 2. The callbacks (`on_message`, `on_status`, `on_heard`)
get the radio id bound with `functools.partial`.

The outbox worker stays one loop. Each mesh row looks up its radio, checks that radio's link and its mesh's budget. A
DM waiting for an ack holds only its own radio's send lock, but the loop is sequential, so a slow DM on radio A delays
the next row for radio B by up to the ack wait. At 10 messages an hour that's fine; one worker per radio can come
later if it isn't.

### 4.2 Cost on a Pi Zero 2 W
Measured here (x86-64, Python 3.13, `RadioManager` over TCP to `tests/fakeradio.py` running in other processes, two
contacts on each fake radio; RSS from `/proc/self/status`):

| Step | RSS |
|---|---|
| Python started | 20.5 MB |
| `meshcore` and the manager imported | 26.8 MB (+6.3, once per process) |
| First radio connected | 27.8 MB (+1.0) |
| Second, third, fourth radio connected | +0.13, +0.03, +0.02 MB |
| 4 radios, 10 s idle | 0.000 s of CPU, 9 asyncio tasks in all |

One-off import costs of the link libraries, measured the same way: `bleak` (BlueZ) 9.7 MB, `serial_asyncio` 9.1 MB,
`bumble` 28.7 MB. They are paid once per process, whatever the number of radios, but a second radio of a *different*
kind pays its library: USB serial plus a BlueZ backup costs about 10 MB more than USB serial alone.

Estimate for real use: a radio holding a full contact list (firmware limits are in the hundreds) adds well under 1 MB
for the contact dicts. So a second radio costs about **1 to 2 MB**, or about **11 MB** if it brings a new link library
(about 30 MB for Bumble). Against the 62 MB idle baseline in docs/PERFORMANCE.md that fits the 80 MB target, except
Bumble plus an Apprise target, which is already over it with one radio. The numbers are from x86-64; armv7 and arm64
were not measured and should be checked on a real Pi Zero 2 W (checklist item if this is built).

There is no new periodic traffic: the idle probe (a battery read after 3 minutes of silence) stays between MeshHound
and each radio and never goes out over the mesh.

### 4.3 Bluetooth limits
- **Known:** Bumble takes over the whole USB adapter (docs/HARDWARE.md), so each Bumble radio needs its own adapter,
  with its own transport (`usb:0`, `usb:1`, or `usb:<vid>:<pid>#n`). A Bumble radio and a BlueZ radio can't share one
  adapter. The form should refuse two radios with the same transport.
- **Known:** `BLEConnection` with no address scans and takes the first MeshCore radio it finds. With two Bluetooth
  radios, each must have its address set, or they may swap. The form should require it once there is a second
  Bluetooth radio.
- **Known in general, untested here:** BlueZ and most controllers can hold several LE connections at once, but cheap
  adapters and combined Wi-Fi/Bluetooth chips (like the Pi Zero 2 W's) are often unreliable with more than one,
  especially while scanning or while Wi-Fi is busy. Two Bluetooth radios on one adapter should be shown as
  "may work, not recommended", and the recommended spare is USB serial or Wi-Fi.
- **Untested:** whether `bleak` handles two `BleakClient`s to two companions on one BlueZ adapter, and how a reconnect
  of one affects the other. This needs real hardware.

### 4.4 Serial names
`links.stable_path` already saves `/dev/serial/by-id/…` names. With two radios of the same model this can break:
cheap CP210x and CH340 boards often share one USB serial number (or have none), so udev makes only one `by-id` link,
or none. For those, `/dev/serial/by-path/…` (the USB socket) is the stable choice. The port list should show the
`by-path` name when two devices would get the same `by-id` name, and the form should refuse two radios on one port.

## 5. Failover

Failover is for use case 2 (a spare on the same mesh). It is the part with real risks, so it comes last and is
**off by default**, per target ("Radio: any connected radio on this mesh").

**When a radio counts as down:** its state hasn't been `connected` for a grace period (suggested 2 minutes), so a
normal reconnect after a blip doesn't move anything.

**What may move:** only outbox rows that were never tried, i.e. still `queued` with `last_error` "radio not
connected" and no `radio_id`. They go to the first connected radio on the same mesh, by `position`. Nothing ever
moves between meshes.

**What must not move:** a row that radio A already tried.
- A DM that got no ack may still have arrived; acks get lost more often than messages. Sending it again from radio B
  means the person gets it twice, from a different sender.
- A channel message has no ack at all; "sent" only means the radio took it. If A took it and then dropped the link,
  it may be on the air already.
- `sending` rows cut off by a stop are already marked `interrupted` and never resent (`_recover_outbox`); that stays.
So a tried row keeps its `radio_id` and waits for that radio (and expires after `mesh_expire_hours`, as now).

**What the receiving side sees:** the alert comes from a different node name. MeshCore puts the sender's name in front
of channel messages, so people on the channel see "Spare: …" instead of "Base: …". The Radio page should say so.

**Channel targets:** the spare must hold the same channel (same key), but maybe in another slot. MeshHound doesn't
store channel keys. At each refresh the manager can keep a short fingerprint (a hash) of each slot's key, and
failover picks the slot on radio B whose fingerprint matches the target's slot on radio A. No match, no failover; the
target page shows "the spare radio doesn't have this channel".

**DM targets:** the contact must be in the spare radio's contacts. The first send from the spare probably floods (it
has no path yet), which costs more airtime; it still counts as one message against the mesh's budget.

**Two radios on one mesh hear each other.** Both receive the same channel messages, and each hears the other's alert
posts. So:
- chat history drops a channel message already logged in the last 30 s with the same channel fingerprint, sender
  and text;
- messages from MeshHound's own radios (matched by their public keys) are not logged as incoming;
- `!status` on a channel is answered by one radio per mesh only: the first connected one by `position`. DMs are
  addressed to one radio's key, so only that radio receives them; it answers.

## 6. UI

- **Radio page** becomes a list of radio cards (name, mesh label, kind, state, battery, last error) with **Add radio**
  (admins, up to 4). Each card opens `/radio/<id>`, which is today's page (connection form, channels, contacts,
  pairing, advert) for that radio. With one radio, `/radio` shows its page directly, so nothing changes for most
  people. Deleting a radio is refused while targets or monitors point to it; radio 1 can be switched to "none" but not
  deleted.
- **Setup wizard:** unchanged; it sets up radio 1. The done step mentions that more radios can be added on the Radio
  page.
- **Target form:** a **Radio** select, shown only when there are two or more radios. The channel and contact pickers
  list that radio's channels and contacts. Phase 3 adds "any connected radio on mesh *X*".
- **Monitor form** (`mesh_node`, `mesh_repeater`): the same select. "Any" for `mesh_node` reads the summary table.
- **Chat:** a radio picker above the channel list; personal DM targets on the account page use radio 1 unless the
  admin picks otherwise.
- **Dashboard:** the "Radio: connected" pill becomes "Radios: 2 of 2 connected" with more than one.
- `tests/test_browser.py` `PAGES` needs the new `/radio/<id>` page and the target form with the select.

## 7. API, metrics, MQTT, export and backup

- **API:** `/api/radio` and the `radio` field of `/api/status` keep their answer (radio 1), so existing scripts
  work. New `/api/radios` lists every radio with `id`, `name` and `mesh` plus the same fields.
- **Metrics:** add a `radio` label (the id) to `meshhound_radio_connected` and `meshhound_radio_battery_percent`, and
  a `meshhound_radio_info{radio, name, mesh, type}` gauge that is always 1, so a rename doesn't start new series.
  `meshhound_mesh_messages_sent_last_hour` gets a `mesh` label. Queries without labels keep working; an alert rule
  like `meshhound_radio_connected == 0` then fires per radio.
- **MQTT:** radio 1 keeps `<base>/radio/…` and its discovery ids, so Home Assistant entities and automations don't
  change. Other radios use `<base>/radio/<id>/…` and ids `radio_<id>`, `radio_<id>_battery`,
  `radio_<id>_last_heard`, named "Radio *name*". Deleting a radio clears its retained topics, as a deleted monitor does.
- **Config export:** a `radios:` list (PINs only with secrets), in place of the `radio` setting. **Import still skips
  radios**, as it skips the radio today: ports, addresses and pairings belong to the hardware. Imported targets and
  monitors keep their `radio` choice only if a radio of the same name exists here, else they fall back to radio 1.
- **meshhound.yaml:** the config file skips radios for the same reason, and a target or monitor naming a radio that
  doesn't exist is a validation error, so the file is never applied half-way.
- **Full backup and restore:** the `radios` table comes along with the database. Bumble key files are not in a backup
  today, for any radio; after a restore onto other hardware, Bumble radios pair again (as now).

## 8. Phased plan

Sizes are rough, in changed lines including tests, against the ~600-line limit per PR.

**Phase 1: data model, no behaviour change (about 500 lines, one PR).** Migration 17 with an upgrade test from a
v0.1.1 database (with and without a `radio` setting, with a sealed PIN); `Hub.radios` and the `Hub.radio` property;
the Radio page and wizard read and write row 1 instead of the setting; `seal_plain_secrets` and config export read
the table; `outbox.radio_id` is filled in; metrics get the `radio` label. Everyone still has exactly one radio.

**Phase 2: a second radio for targets (about 1,000 to 1,300 lines, two or three PRs).** Add, edit and delete radios;
the radio list page and `/radio/<id>`; per-radio Bumble keys and the transport, address and port checks; the radio
select on targets and mesh monitors; budget per mesh label; `mesh_heard`; chat filtered by radio; `/api/radios`;
MQTT topics per radio; room re-login per radio; tests with two fake radios. Hardware checklist: two USB radios of the
same model, a USB radio plus a BlueZ radio, Pi Zero 2 W memory with two radios.

**Phase 3: failover (about 400 to 600 lines, one PR, plus hardware time).** "Any radio on this mesh" for targets;
the grace period; channel fingerprints; moving only untried rows; deduplicated chat and one `!status` answer per mesh;
tests for each no-resend case. Hardware checklist: unplug the main radio mid-outage and watch the alert go out on the
spare, exactly once.

**Recommendation for v1.0: don't build it.** Phase 1 alone is simple, but it buys nothing anyone can see; it only
makes later phases smaller. Phase 2 touches the outbox, the budget, heard tracking, every radio-facing page, the API,
metrics and MQTT, and comes to two to three times the PR size limit. Phase 3 is where the risk is (duplicate alerts,
the etiquette rules) and it can't be proved without two real radios. None of this is "simple" by the work plan's
standard, and the main use case (two sites) already works with one MeshHound per site. The spare-radio case is real
but is mostly about flaky Bluetooth, which the reconnect and re-pairing work since v0.1.1 already targets.

So: keep this note, list multi-radio under v1.x, and if it's wanted, land phase 1 early in v1.x so the migration
happens once, while there's still only one radio per install in the wild.

## 9. Open questions for the maintainer

1. Is one dashboard for two sites wanted enough to justify this, given that one install per site works today?
2. Mesh label typed by the admin (as proposed), or something stricter, like radios on the same preset being one mesh
   unless told otherwise?
3. Should a radio being down become an alert in its own right (for example a `radio` monitor type, so it goes through
   the normal alert engine and reaches Apprise targets)? Today it's only an event, an MQTT state and a metric. With a
   spare radio this matters more.
4. Failover off by default per target (as proposed), or one global switch?
5. Is a cap of 4 radios right?
6. Should config import ever bring radios across (for example only Wi-Fi radios, which have no local hardware)?
7. Should radio 1 keep the old MQTT topics for good, or should all radios move to `<base>/radio/<id>/…` with a
   one-release overlap?
8. Personal DM targets on the account page: always radio 1, or let each user pick?
