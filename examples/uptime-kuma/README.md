# Uptime Kuma → MeshHound relay

Keep Uptime Kuma as your main dashboard and let MeshHound carry its alerts over the mesh when the internet is down.
Kuma's **Webhook** notification posts JSON with a `msg` field (like `[NAS web] [🔴 Down] connect ECONNREFUSED`), and
MeshHound's `/api/notify` takes `msg` as the message text, so no glue code is needed.

## In MeshHound
Settings → **Copy token** (the webhook token). Make sure at least one mesh alert target is turned on: webhook
messages go to every mesh channel and mesh DM target that isn't someone's personal one.

## In Uptime Kuma
Settings → Notifications → **Setup Notification** (or a monitor's **Edit** → Notifications):

| Setting | Value |
|---|---|
| Notification Type | Webhook |
| Friendly Name | MeshHound (mesh) |
| Post URL | `http://192.168.1.20:8787/api/notify` |
| Request Body | **Preset - application/json** |
| Additional Headers | `{"X-MeshHound-Token": "your-webhook-token"}` |

Press **Test**: the message should show up on the mesh within a few seconds (MeshHound's Log page shows
"webhook: message queued for N target(s)").

Notes:
- Use the **application/json** preset. The multipart/form-data preset wraps everything in a `data` field, which
  MeshHound doesn't read.
- Put the token in the `X-MeshHound-Token` header. A token in the URL (`?token=`) is refused, since URLs end up in logs.
- Each message is cut to MeshHound's mesh byte limit (130 bytes by default) and counts against the hourly mesh
  budget. Kuma sends one message per state change, which is fine; attach this notification only to monitors you
  want to hear about off-grid.
- Don't point Kuma at MeshHound and MeshHound at Kuma for the same service, or you get every alert twice.
- If MeshHound should watch the same things itself, its importer (Settings → Import from Uptime Kuma) is the other
  way round: it copies Kuma's monitors.

`kuma-webhook-sample.json` is what Kuma posts for a monitor going down (shortened); `tests/test_examples.py` sends it
to MeshHound's real route.
