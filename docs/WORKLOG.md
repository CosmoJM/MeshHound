# Work log

Progress on the v1.0 work plan. One line per task: status, pull request, notes.
Status: `todo`, `wip`, `pr` (open for review), `merged`, `blocked`, `needs-decision`.

PRs are stacked: each branch starts from the one before it, so merging them in order keeps conflicts away.

## M1: test bed
| Task | Status | PR | Notes |
|---|---|---|---|
| T-106 Coverage and lint | pr | #1 | ruff (lint + format) and coverage gate at 55% (branch coverage). One-time reformat of the codebase. Follow-ups: the async `open`/`os.path` calls in `db.open()` are startup-only and marked `noqa`. |
| T-101 Fake MeshCore companion radio | pr | #2 | `tests/fakeradio.py` + `tests/test_radio.py` (12 tests, about 2 s). Fixed: alerts waiting for the radio now go out on reconnect. Coverage 62%, gate 60%. |
| T-102 End-to-end flow tests | pr | #8 | 3 flows, about 9 s, localhost only. Observed: a child that fails after its parent was already reported down gets its own message (folding only works within one batch); see decisions. |
| T-104 Route security matrix | pr | #3, fixes in #4 | Every route classified; 262 cases, about 10 s. Two app bugs pinned as strict xfail and fixed in the next PR: non-admins can see a monitor's push URL (a write credential), and flash messages with non-Latin-1 text ("…", emoji names) crash with a 500. |
| T-108 Docker checks on every PR | pr | #7 | `docker-check.yml`: amd64 smoke test (healthy, `/healthz`, non-root, ping, writable `/data`, `--version`); weekly multi-arch build. Not run locally (no Docker daemon here): first real run is in CI. |
| T-105 Browser E2E | pr | #9 | Playwright + axe in CI (Chromium can't be downloaded in the dev sandbox, so the first real run is in CI). Found and fixed: creating a private channel crashed with a 500 after the radio had already stored it, so the secret was lost. Also fixed: form labels not tied to their fields, primary buttons and light-theme notices under 4.5:1 contrast, chat history not keyboard scrollable. |
| T-103 Property and fuzz tests | pr | #5, fixes in #6 | 242 cases, about 8 s, derandomized. Bugs pinned as strict xfail: name lists overflow their room or drop names that fit, UP names cut when the whole message fits, Kuma import crashes on wrong types and stores monitors the form would refuse. None broke the mesh byte limit. |
| T-110 Dependency and security scanning | pr | #7 | pip-audit (clean), bandit (medium findings reviewed: two false positives marked `nosec`, SQL column names now checked against a fixed set; one `assert` replaced), CodeQL, Dependabot. Actions bumped to their Node 24 majors. |
| T-107 Installer test matrix | pr | #10 | 12 systemd container runs per PR plus a no-systemd run; arm64 and armv7 weekly. Fixed: `--port` ignored on re-runs, `--uninstall` left the `/usr/local/bin/meshhound` link and a stale unit in systemd, `--purge` alone ran an install. Not run locally (no Docker here): first real run is in CI. |
| T-109 Performance and soak harness | pr | #11, fixes in #12, #13 | `tests/perf/harness.py`, weekly `perf.yml` (30-minute load, 5.5-hour soak with radio drops), install-size check in the installer tests. Baseline in `docs/PERFORMANCE.md`: idle RSS 62 MB, but 85 MB once an Apprise target exists; 190 MB with 200 monitors (a new TLS context per HTTP check); `/api/status` p95 2 s (T-202). #12: one shared TLS context, 95 MB and p95 65 ms with 200 monitors. #13: Apprise in a helper process, idle 63 MB with an Apprise target. Install 191 MB (218 MB with Bumble), most of the rest being uv and its Python. |

## M2: hardening
| Task | Status | PR | Notes |
|---|---|---|---|
| T-202 Dashboard query | pr | #14 | One query for all status bars (a correlated subquery, last 30 results per monitor). 200 monitors: 8.3 ms with a query each, 4.5 ms with one, measured on a day of results. |
| T-201 Database growth | pr | #15 | `results_hourly` (one row per monitor per hour), written with each check and backfilled by migration 2. Raw results kept 7 days (setting), summaries for the history period (now 90 days by default). Uptime for 24 h, 7, 30 and 90 days reads the summaries: 0.8 ms for 437k rows, where a 24-hour GROUP BY over raw results took 188 ms. |
| T-203 Mesh node last heard | pr | #16 | `mesh_nodes` table (migration 3): first and last heard by MeshHound's clock, SNR, RSSI, hops. Fed by adverts, new contacts, path updates, advert RX log entries and DMs. The check counts only time the radio was connected. Real-firmware checks added to `docs/HARDWARE-CHECKLIST.md`. |
| T-204 Outage summary | pr | #17 | Internet back: held Apprise alerts are marked `summarized` and each target gets one summary (outage length and times, incidents that started during it, filtered by the target's minimum level). Setting `outage_summary`, on by default. Mesh targets unchanged. A lock keeps the outbox worker and the alert batch from both sending a summary. |
| T-218 Graceful shutdown | pr | #18 | On stop: checks stop, the waiting batch is written to the outbox, the outbox keeps sending for 5 s, a send still running is cut off at 8 s. Each row is claimed as `sending` before it goes out; a `sending` row at start-up becomes `interrupted` (not resent). SIGTERM test: the server stops cleanly in under 10 s. uvicorn re-raises SIGTERM after a clean stop, so the exit status reads as killed by SIGTERM; systemd and Docker treat that as a normal stop. |
| T-205 Secrets at rest | pr | #19 | `meshhound/vault.py`: AES-256-GCM with a 32-byte `secret.key` (0600) in the data folder, values stored as `enc:v1:…`. Plain values from v0.1.x are encrypted when the database is opened. Uses pycryptodome, already installed for meshcore (now listed directly). Missing key: the alert fails with a message to enter the URL again. Webhook token left as is (T-212). |
| T-206 Type switch keeps values | pr | #20 | The form renders every type's fields, one `fieldset` per type; the hidden ones are `disabled`, so only the chosen type is submitted and its required fields are the only ones checked. `app.js` swaps groups on change (no reload) and copies a shared field such as `host` into an untouched field of the new type. The server still saves only the chosen type's fields. Input ids are per type (`f-tcp-host`). No-JS fallback: `?type=` on the add page still works. |
| T-207 All channel slots | pr | #21 | Refresh sends the device query and reads `max_channels` slots (fallback 8 when the firmware answers with an error; counts above 64 ignored). Radio page shows board, firmware and slot count; the create form lists free slots only and the server refuses a used or out-of-range slot. Fake radio tests at 8, 16 and 40 slots. |
| T-208 Room servers in chat | pr | #22 | Chat lists companions (`@ Name`) and room servers (`Room: Name`); repeaters and sensors are left out (they don't take chat). Room login waits for login success or failure from that room (5 to 30 s). A room post's sender comes from its 4-byte author signature. Remembered passwords are sealed with the T-205 vault in the `room_passwords` setting, never exported, and used once per room after each reconnect (2 s apart). Logins are cleared when the link drops. Fake radio: login command, login pushes and room posts. |

## Decisions for the maintainer
- Delete the stray branch that was created automatically and is identical to main (Branches page; it is the one branch without a task number).
- Settings > Code security: keep CodeQL **default setup** off, or the CodeQL workflow's uploads are rejected. Turning on Dependabot alerts is recommended.
- Optional: make these required checks for main: lint, test (3.11/3.12/3.13), Smoke test (linux/amd64), Dependency audit, Static analysis, Analyze (python).
- Alerts: should a monitor that goes down while the monitor it depends on is already down be folded into the parent (no new mesh message) instead of sent on its own? I suggest folding it, since the cause is already known; this would be part of M2.
- Optional: Settings > General > "Automatically delete head branches", so stacked PRs retarget to main on their own as each one merges.
- Debian 11 is past its end of life and its packages are moving to archive.debian.org. The installer tests fall back to the archive for now. I suggest dropping Debian 11 (and Ubuntu 20.04, out of standard support) from the supported list at 1.0; until then they stay in the matrix.
- Mesh node monitors default to "down if not heard for 180 minutes", but repeaters flood an advert only every 12 hours
  by default. A repeater heard only through its adverts will flap with the default. I suggest a default of 780 minutes
  for repeaters, or counting traffic the repeater relays as "heard" (needs real-firmware testing first).
