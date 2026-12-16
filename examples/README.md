# Examples

Ready-to-copy snippets for sending things to MeshHound. Each uses `192.168.1.20:8787` (or `nas.local:8787`) for
MeshHound; change it to yours. `tests/test_examples.py` checks every file here: the YAML and JSON parse, the shell
script passes `bash -n`, the systemd units have the right sections, and the messages each example sends are
accepted by MeshHound's real routes.

| Example | What it does | Uses |
|---|---|---|
| [home-assistant/meshhound.yaml](home-assistant/meshhound.yaml) | A REST command and two automations (freezer too warm, UPS on battery) that send a mesh message | webhook |
| [backup/push-after.sh](backup/push-after.sh) + [crontab.txt](backup/crontab.txt) | Runs any command from cron and pings a push monitor: up on success, down with the exit code on failure | push monitor |
| [systemd/](systemd/) | The same with a systemd service and timer; a failure starts `meshhound-push-down@.service` | push monitor |
| [uptime-kuma/](uptime-kuma/README.md) | Uptime Kuma's Webhook notification relayed to the mesh, with the exact Kuma settings | webhook |
| [node-red/flow.json](node-red/flow.json) | A Node-RED flow (Menu → Import) that posts a message to the webhook | webhook |
| [prometheus/prometheus.yml](prometheus/prometheus.yml) | Scrapes `/metrics` with a read-only API token | API token |

## Which token is which
- **Webhook token** (Settings → Copy token): for `POST /api/notify`, sent as the `X-MeshHound-Token` header. It can
  put messages on the mesh, so keep it out of URLs and shared files. **New token** on the Settings page replaces it.
- **Push URL** (on a push monitor's page, admins only): `GET /api/push/<token>` marks that monitor up, and
  `?status=down&msg=...` marks it down with a reason. If nothing calls it within the monitor's interval (or
  "Down if no check-in for"), the monitor goes down by itself, which also catches jobs that never ran.
- **API token** (Settings → API and metrics): read-only, for `/api/...` and `/metrics`, sent as
  `Authorization: Bearer mh_...`.

## Be kind to the mesh
Webhook messages go to every shared mesh target and count against the hourly mesh budget, and each one is cut to
the mesh byte limit (130 bytes by default). Send events, not readings: "UPS on battery", not the battery level every
minute. Give Home Assistant triggers a `for:` so a flapping sensor sends one message, not ten.
