# Testing MeshHound

```bash
pip install -e ".[dev]"
pytest -q                        # everything, a few seconds
coverage run -m pytest -q && coverage report
```

Tests never need a real radio, Bluetooth or the internet: everything talks to `127.0.0.1`.

## The fake radio
`tests/fakeradio.py` is a fake MeshCore companion radio: an asyncio TCP server that speaks the companion protocol
(the frames `meshcore_py` sends and reads), so `RadioManager` connects to it exactly as it would to a Wi-Fi companion
with `{"type": "tcp", "host": "127.0.0.1", "port": <port>}`.

What it covers: app start and self info, device query, battery, device time, contacts, reset path, channel get/set
(8 slots by default, `max_channels=` to change), channel messages, direct messages with MSG_SENT and an ACK (or no ACK),
inbound channel messages and DMs (MESSAGES_WAITING, then SYNC_NEXT_MESSAGE), advert pushes, logins to room servers and
repeaters, and status and telemetry requests. Unknown commands get
`ERR_CODE_UNSUPPORTED_CMD`, so a client never waits for a reply that won't come.

```python
from tests.fakeradio import ADV_REPEATER, FakeCompanion, lpp_voltage

fake = FakeCompanion(name="Test Base")
fake.add_contact("Phone A")
fake.add_contact("Solar Repeater", type=ADV_REPEATER)
fake.set_channel(1, "Alerts")                                 # private key; "#name" gets its hashtag key
port = await fake.start()

await fake.inject_channel_msg(1, "hello", sender="Phone A")   # arrives over the air
await fake.inject_dm(fake_key, "!status")
fake.set_ack(False)                                           # DMs go unacknowledged
await fake.drop()                                             # link lost (radio reboot, Wi-Fi drop)
await fake.power_off(); await fake.power_on()                 # connections refused while off
fake.sent_to_channel(1), fake.sent_dms(key)                   # what the app transmitted
fake.refuse_commands.add(32)                                  # answer a command code with ERROR
rep = fake.add_contact("Hill Repeater", type=ADV_REPEATER, password="password")
rep.status = {"bat": 3600, "noise_floor": -100}                 # answered after a login (see status_bytes)
rep.telemetry = lpp_voltage(1, 3.9)                             # CayenneLPP readings
rep.answers = False                                             # requests go unanswered (out of range)
await fake.stop()
```

Run it on its own to click through the UI without a radio: `python tests/fakeradio.py --port 5000`, then choose
**Radio → Wi-Fi companion (TCP)** with host `127.0.0.1` and port `5000`.

It is a test double, not an emulator: no airtime, routing or encryption. Anything that depends on real radio behaviour
goes on the [hardware checklist](HARDWARE-CHECKLIST.md).

## Route security matrix
`tests/test_route_security.py` lists every route with its access class: `public`, `token` (a secret in the URL or a
header), `user`, `chat` or `admin`. Adding a route without a row there fails the build, so each new route gets a
deliberate decision. For each class the test checks the promised behaviour: anonymous visitors are sent to the login
page, lower roles get 403, every POST needs the CSRF token, a GET changes nothing in the database, and the push and
webhook endpoints accept only their own token.

## Property tests
`tests/test_properties.py` uses [Hypothesis](https://hypothesis.readthedocs.io/) to throw generated input at the parts
that must never break: mesh messages (always within the byte limit and valid UTF-8, whatever the names), the monitor
state machine (checked step by step against a small reference model), monitor config cleaning and the Uptime Kuma
import (junk input gives a clear error, never a crash). Runs are derandomized: the same inputs every time, so a
failure seen once is seen every time. To explore more widely while working on that code:

```bash
MESHHOUND_EXPLORE=1 pytest tests/test_properties.py   # fresh random inputs, ten times as many
```

## What CI runs
| Workflow | When | What |
|---|---|---|
| `ci.yml` | every PR and push | ruff lint and format, pytest with coverage on Python 3.11 to 3.13, browser tests with screenshots |
| `installer.yml` | every PR and push to main; weekly | `shellcheck`; `install.sh` in systemd containers (see below); install without systemd; weekly Debian 12 on arm64 and armv7 |
| `docker-check.yml` | every PR and push to main; weekly | amd64 image smoke test (healthy, `/healthz`, non-root, ping, writable `/data`, `--version`); weekly amd64, arm64 and armv7 builds |
| `security.yml` | every PR and push to main; weekly | `pip-audit` on the installed dependencies, `bandit` on `meshhound/` |
| `codeql.yml` | every PR and push to main; weekly | CodeQL for the Python code and the workflows |
| `perf.yml` | weekly, or on demand | 30-minute load test and 5.5-hour soak test (see `docs/PERFORMANCE.md`) |
| `docker.yml` | version tags | builds and publishes the multi-arch image |

To run the security checks locally: `pip install -r .github/security-tools/requirements.txt`, then
`pip-audit` and `bandit -c pyproject.toml -r meshhound`. A bandit finding that is a false positive gets a
`# nosec BXXX  # reason` comment on the line, with the reason.

## End-to-end flows
`tests/test_e2e.py` runs the real hub (monitor loops, alert batching, outbox) against the fake radio, a small local
HTTP service the monitors check, a TCP port standing in for "the internet", and a local server that receives
Apprise `json://` notifications. Monitors check every second and the batch is 0.3 s, so the three flows take about
10 s together. To add a flow, use the `lab` fixture: `lab.add_web_monitor(name)`, flip `lab.web.status` (or
`lab.web.status_for`), then wait on `lab.mesh()` and `lab.apprise()`.

## Browser tests and accessibility
`tests/test_browser.py` starts MeshHound with `python -m meshhound serve`, connects it to the fake radio over TCP and
drives it with Chromium (Playwright): first-run setup, radio, a private channel, a mesh and an Apprise target with
test sends, one monitor of each type, pause, resume and delete, users, chat both ways, Uptime Kuma import, config
export and restore, and logging out and in. Everything talks to `127.0.0.1` only.

A second test opens every main page at 320 px (the smallest phones), on a phone (390 px) and on a desktop
(1280 px), in dark and light, saves a full-page screenshot of each and runs [axe](https://github.com/dequelabs/axe-core).
Serious and critical findings fail the build, and so does a page that scrolls sideways. CI uploads the screenshots as
the `screenshots` artifact of the run. Two more check key pages with text at 200% and reduced motion on, and walk
each page with Tab (see [Browsers and accessibility](DESIGN.md#10-browsers-and-accessibility)).

```bash
pip install -e ".[dev,e2e]" && python -m playwright install chromium
SCREENSHOT_DIR=/tmp/shots pytest tests/test_browser.py -v
```

The README's outage demo comes from `tests/test_demo_gif.py`. It seeds a home lab (Router, NAS, Plex depending on
the NAS, Home Assistant) against a local web stub and the fake radio, fails the NAS, and screenshots the Status page
and the chat as the alert goes out over the private channel and as the NAS comes back. `tests/gif.py` turns the
screenshots into a looping GIF in pure Python (no Pillow). It runs only when `DEMO_GIF` names the file to write; CI
sets it, so every run's `screenshots` artifact has `outage-demo.gif`. To make it yourself:

```bash
DEMO_GIF=docs/screenshots/outage-demo.gif pytest tests/test_demo_gif.py -v
```

Without Playwright or Chromium the browser tests are skipped. `tests/test_form_labels.py` runs everywhere: it checks
that every form field on every page has a label (or `aria-label`) and that ids are unique. So does
`tests/test_accessibility_static.py`, which reads the stylesheet and pages for the rules below.

## Installer tests
`.github/workflows/installer.yml` boots Debian 11, 12 and 13 and Ubuntu 20.04, 22.04 and 24.04 containers with systemd
running (`tests/installer/boot.sh`) and runs `tests/installer/scenario.sh` in each, twice:

- **fresh:** install with `--port 8899 --bumble`, check the service is active and enabled, runs as `meshhound` and
  answers `/healthz`; create an admin; re-run with no options and check the port, Bumble and the data are kept;
  re-run with `--port` and check the port moves; `--uninstall` keeps the data; `--uninstall --purge` removes it all.
- **upgrade:** install v0.1.1 with its own installer, create an admin, upgrade to the checked-out tree, check the
  version and that the data is kept, then purge.

The weekly run adds Debian 12 on arm64 and armv7 under QEMU (slow, so not on every PR). To run one locally with Docker:

```bash
tests/installer/boot.sh debian:12 linux/amd64
docker exec box bash /src/tests/installer/scenario.sh fresh
docker rm -f box
```

## Performance
`tests/perf/harness.py` runs a real server with many monitors against local fake targets and records memory, CPU,
database growth, API latency and event-loop lag. How to run it, and the results, are in
[PERFORMANCE.md](PERFORMANCE.md). `tests/test_perf_harness.py` runs it for 15 seconds on every PR.
