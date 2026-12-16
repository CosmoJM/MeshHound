# Performance

MeshHound's footprint targets (from the work plan): **idle RAM under 80 MB**, **install under 250 MB**, and it has to
run on a Raspberry Pi Zero 2 W (512 MB of RAM, shared with the OS).

## How it's measured
`tests/perf/harness.py` starts a real server (`python -m meshhound serve`) and points it at fake targets on
127.0.0.1: the fake MeshCore radio, an HTTP service of which 5% go down or up every few minutes, a TCP port, a DNS
server (when port 53 can be opened) and an Apprise `json://` receiver. It finishes first-run setup, connects the
radio, adds a mesh and an Apprise alert target, waits for the server to settle and records the **idle RSS**, then adds
the monitors and samples every few seconds:

- **RSS and CPU** of the server process, from `/proc`.
- **Database size** on disk (database and write-ahead log).
- **Checks run** (rows in `results`), against the expected rate.
- **API latency:** an authenticated `GET /api/status`, which the dashboard polls.
- **Event-loop lag:** the latency of `GET /healthz`, which does no work, so a slow answer means the loop was busy.

```bash
python -m tests.perf.harness --monitors 200 --minutes 30 --out perf-load                          # load
python -m tests.perf.harness --monitors 200 --minutes 330 --sample-seconds 60 \
       --radio-drop-minutes 10 --out perf-soak                                                       # soak
```

Monitors cycle through a fixed mix: of every 21, 8 HTTP, 4 TCP, 3 ping, 2 DNS, 2 push, 1 internet and 1 mesh-node.
Where the `ping` binary isn't installed, ping is left out of the mix and the other types make up the number. Where
port 53 can't be opened, the DNS monitors stay in and report down.

`.github/workflows/perf.yml` runs the 30-minute load test and the soak test every week and on demand, and keeps the
results as artifacts for 30 days. The soak runs 5.5 hours rather than 6, because hosted CI jobs stop at 6 hours.
`tests/test_perf_harness.py` runs the harness for 15 seconds with 12 monitors on every PR, so it keeps working.

The install size is checked in the installer tests (`tests/installer/scenario.sh`): the upgrade scenario, which
installs without Bumble, fails if `/opt/meshhound` is 250 MB or more, and the fresh scenario prints the size with
Bumble.

## Results

### v0.1.1 baseline (16 December 2026)
Load test, 200 monitors at 60-second intervals for 30 minutes, Python 3.13 on an x86-64 Linux container, no ping
binary (so the mix had no ping monitors).

| Measure | Result | Target |
|---|---|---|
| Idle RSS, no monitors, no Apprise target | 62 MB | under 80 MB |
| Idle RSS once an Apprise target exists | 85 MB | under 80 MB |
| RSS with 200 monitors | 109 MB at the start, 190 to 194 MB from minute 10 on, steady | |
| CPU | 6.4% of one core on average | |
| Database growth | 0.9 MB per hour | |
| Checks per minute | 217 (200 expected) | |
| `/api/status` latency | 58 ms median, 2.0 s at the 95th percentile | |
| Event-loop lag | 2.1 ms median, 3.7 ms at the 95th percentile, 29 ms at most | |
| Install size without Bumble | 191 MB in `/opt/meshhound` (installer tests, Debian 11 and 12) | under 250 MB |
| Install size with Bumble | 218 MB | |

The install is under the limit, but with less room than it looks: the virtual environment itself is about 90 MB, and
the rest is the `uv` installer and the Python 3.12 that `uv` downloads, which `install.sh` keeps for upgrades.

Three things miss the targets or would hurt on a Pi Zero 2 W:

1. **Idle RAM is 85 MB once an Apprise target exists.** Importing Apprise costs about 17 MB, and the first time it
   reads a URL it loads about 230 plugin modules for another 23 MB. Python can't unload modules, so this stays for the
   life of the process. Without an Apprise target, idle RSS is 62 MB.
2. **RSS climbs to about 190 MB with 200 monitors.** It levels off rather than leaking, but it's too much for 512 MB.
   Python objects account for only about 60 MB of it (measured with `tracemalloc`); the rest is native memory. Each
   HTTP check makes a new HTTP client, and each new client loads the CA certificate bundle into a new TLS context
   (about 1.4 MB). With many checks due at once, that's hundreds of megabytes; 200 HTTP checks at once took a test
   process from 31 MB to 306 MB, while 200 TCP checks added 2 MB.
3. **`/api/status` sometimes takes 2 seconds.** The dashboard runs one database query per monitor for the status
   bars (T-202), and those queue behind the check results being written.

These are fixed in turn below.

### One shared TLS context for HTTP checks
HTTP checks now share one TLS context instead of building one each. Same load test as the baseline:

| Measure | Baseline | Now |
|---|---|---|
| RSS with 200 monitors | 190 to 194 MB | 93 to 95 MB, steady |
| CPU | 6.4% | 1.7% |
| `/api/status` latency | 58 ms median, 2.0 s p95 | 53 ms median, 65 ms p95 |
| Event-loop lag | 3.7 ms p95, 29 ms at most | 2.9 ms p95, 4.6 ms at most |

Building a TLS context loads the whole CA bundle, which also took CPU time on the event loop, so the slow status
requests were mostly waiting for that, not for the database. The dashboard's one-query-per-monitor (T-202) is still
worth fixing for slower storage.

### Apprise in a helper process
Apprise now runs in a short-lived helper process for each send and each URL check, so its modules never load into
the server. Idle RSS with an Apprise target: **63 MB** (was 85 MB), now under the 80 MB target. Each notification
starts a new Python process, which takes about a second on a Pi; alerts are already batched, so that's rare.

### All together (with the one-query dashboard, T-202)
The same 30-minute run with 200 monitors, with every fix above:

| Measure | Baseline | Now |
|---|---|---|
| Idle RSS | 85 MB (with an Apprise target) | 62 MB |
| RSS with 200 monitors | 190 to 194 MB | 68 to 70 MB, steady |
| CPU | 6.4% | 1.6% |
| `/api/status` latency | 58 ms median, 2.0 s p95 | 18 ms median, 26 ms p95 |
| Event-loop lag | 3.7 ms p95, 29 ms at most | 2.9 ms p95, 4.6 ms at most |
| Database growth | | 0.9 MB an hour |

All checks ran on time (228 a minute, against 200 expected, because failing monitors retry sooner), no API request
failed, and the server ran to the end.

## Not measured yet
- A real Raspberry Pi Zero 2 W or any armv7 board (see the [hardware checklist](HARDWARE-CHECKLIST.md)).
- The 5.5-hour soak with the radio dropping every 10 minutes; its first run will be the weekly CI run.
- Ping monitors, since the test container has no `ping` binary.
