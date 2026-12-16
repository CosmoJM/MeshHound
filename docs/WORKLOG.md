# Work log

Progress on the v1.0 work plan. One line per task: status, pull request, notes.
Status: `todo`, `wip`, `pr` (open for review), `merged`, `blocked`, `needs-decision`.

PRs are stacked: each branch starts from the one before it, so merging them in order keeps conflicts away.

## M1: test bed
| Task | Status | PR | Notes |
|---|---|---|---|
| T-106 Coverage and lint | pr | #1 | ruff (lint + format) and coverage gate at 55% (branch coverage). One-time reformat of the codebase. Follow-ups: the async `open`/`os.path` calls in `db.open()` are startup-only and marked `noqa`. |
| T-101 Fake MeshCore companion radio | pr | #2 | `tests/fakeradio.py` + `tests/test_radio.py` (12 tests, about 2 s). Fixed: alerts waiting for the radio now go out on reconnect. Coverage 62%, gate 60%. |
| T-102 End-to-end flow tests | todo | | |
| T-104 Route security matrix | pr | #3, fixes in #4 | Every route classified; 262 cases, about 10 s. Two app bugs pinned as strict xfail and fixed in the next PR: non-admins can see a monitor's push URL (a write credential), and flash messages with non-Latin-1 text ("…", emoji names) crash with a 500. |
| T-108 Docker checks on every PR | todo | | |
| T-105 Browser E2E | todo | | |
| T-103 Property and fuzz tests | pr | #5, fixes in #6 | 242 cases, about 8 s, derandomized. Bugs pinned as strict xfail: name lists overflow their room or drop names that fit, UP names cut when the whole message fits, Kuma import crashes on wrong types and stores monitors the form would refuse. None broke the mesh byte limit. |
| T-110 Dependency and security scanning | todo | | |
| T-107 Installer test matrix | todo | | |
| T-109 Performance and soak harness | todo | | |

## Decisions for the maintainer
- None yet.
