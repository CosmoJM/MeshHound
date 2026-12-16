# Contributing to MeshHound

Thanks for helping. MeshHound is small on purpose: it has to run on a 512 MB Pi Zero 2 W and an old Cloud Key, and
it shares a radio channel with other people. This page says how to set up, what a pull request needs and the few
rules that keep it that way.

Please read the [Code of Conduct](CODE_OF_CONDUCT.md) first. Security problems go through
[SECURITY.md](SECURITY.md), never a public issue.

## Set up
Python 3.11 or newer on Linux (macOS works for everything except the Bluetooth parts).

```bash
git clone https://github.com/CosmoJM/meshhound.git && cd meshhound
python3 -m venv .venv && . .venv/bin/activate
pip install -c constraints.txt -e ".[dev]"        # app + tests + ruff
pip install -e ".[bumble]"                        # optional: Bluetooth direct over USB, and its tests
pip install -e ".[e2e]" && python -m playwright install chromium   # optional: the browser tests
pre-commit install                                # optional: ruff and a few file checks on every commit
```

Run it against the fake radio, no hardware needed:

```bash
python tests/fakeradio.py --port 5000 &          # a fake MeshCore companion radio on 127.0.0.1
meshhound --data ./data serve                     # then open http://127.0.0.1:8787
```

On the **Radio** page choose *Wi-Fi companion (TCP)*, host `127.0.0.1`, port `5000`.

## Tests and checks
Everything runs offline: tests talk to `127.0.0.1` only and never need a radio, Bluetooth or the internet.

```bash
pytest -q                                         # the whole suite, about 3 minutes
pytest -q tests/test_web.py -k webhook            # one area while you work
ruff format . && ruff check .
pip install -r .github/security-tools/requirements.txt
bandit -c pyproject.toml -r meshhound -q --severity-level medium --confidence-level medium
SCREENSHOT_DIR=/tmp/shots pytest tests/test_browser.py -v   # browser suite (needs the e2e extra)
```

Without Playwright the browser tests are skipped locally; CI always runs them and uploads screenshots.
[docs/TESTING.md](docs/TESTING.md) explains the fake radio, the end-to-end flows, property tests and what each CI
workflow does. A false positive from bandit gets `# nosec BXXX  # reason` on the line, with the reason.

## Branches and pull requests
- Branch from `main`, one task per branch: `feat/short-name`, `fix/short-name`, `docs/short-name`.
- Keep a pull request reviewable: about 600 changed lines or fewer, tests included. Split bigger work.
- If an idea turns out bigger or different than it looked, open an issue (label `needs-decision`) before writing
  lots of code.
- Fill in the pull request template: **what**, **why**, **how you tested it** and **what you could not verify**
  (often: real radio behaviour).

Every pull request needs:
- **Tests** for the change. A bug fix gets a test that failed before the fix.
- **A changelog line** in [CHANGELOG.md](CHANGELOG.md) under `## Unreleased`, in the `### Added`, `### Fixed` or
  `### Security` part, written for someone running MeshHound, not for developers.
- **Docs** updated when behaviour or a page changes: the README for users, `docs/` for details. Items that only a
  real device can confirm go on [docs/HARDWARE-CHECKLIST.md](docs/HARDWARE-CHECKLIST.md).
- **Screenshots** for page changes: a phone (390 px) and a desktop, dark theme.
- **Green CI**: lint, tests on every supported Python, browser tests and the security checks.

## House rules
**No personal data.** No real names, home addresses or IPs, node names, public keys or tokens in code, tests, docs,
screenshots or logs you paste. Use `192.168.1.x`, `example.com`, `nas.local` and names like "Phone A" or
"Hill Repeater".

**Mesh etiquette is a feature.** MeshCore channels are shared airtime. New features must:
- never send periodic or heartbeat traffic on a shared channel;
- respect the hourly message budget and go through the outbox (never send to the radio directly);
- keep every message within the configured byte limit (`mesh_max_bytes`, 130 by default), counted as UTF-8;
- be off by default when they could get chatty, with a clear setting to turn them on.

Pull requests that touch what goes over the air get the `mesh etiquette` label and a second look.

**Small footprint.** Idle RAM under 80 MB and an install under 250 MB. A new dependency needs a reason in the pull
request; pure Python or one with armv7 wheels is best, and it must still build in the Dockerfile's build stage.
Optional features go under an extra in `pyproject.toml` with a guarded import. No Node and no JavaScript build step:
pages are Jinja with small vanilla JS.

**Async all the way.** Never block the event loop: network checks use asyncio or `httpx.AsyncClient`, anything
blocking goes through `asyncio.to_thread`.

**Database migrations are append-only.** Add a new entry at the end of `MIGRATIONS` in `meshhound/db.py`; never edit
or reorder an existing one. Every schema change gets an upgrade test that starts from a v0.1.1 database (open a `DB`
with `MIGRATIONS[:1]`, close it, then open it with all of them; see `tests/test_charts.py` for an example).

**Every route is classified.** `tests/test_route_security.py` lists each route with its access class (`public`,
`token`, `user`, `chat`, `admin`, `api`). A new route without a row there fails the build, on purpose. State-changing
routes are POST with a CSRF check, every route checks the role, and secrets never go into logs or the event log.

**New monitor types and forms.** Check functions live in `meshhound/monitors/` and are registered in `TYPES`; extend
the Uptime Kuma importer (`meshhound/kuma.py`) when Kuma has the same kind of monitor. A new or changed form needs a
look at `PAGES` in `tests/test_browser.py`.

**Words on pages are translatable.** Wrap every string a user sees in a template with `{% trans %}` or `_()`, and
flash and error messages in Python with `_()` from `meshhound/i18n.py`; `tests/test_i18n.py` fails on any that
isn't. Then run `scripts/update-translations.sh` to refresh `meshhound/locale/meshhound.pot`. Alert texts, the event
log and the CLI stay in English. See "Translating MeshHound" in the README to add a language.

**Branding.** Follow [docs/BRAND.md](docs/BRAND.md): the colour tokens in `style.css`, rounded cards and the mesh
motif.

## Issues and labels
Use the issue forms: bug report (include `meshhound doctor` output), feature request or hardware report. Labels are
defined in [.github/labels.yml](.github/labels.yml); a maintainer applies them with `scripts/sync-labels.sh`.

Good places to start are issues labelled `good first issue` and `help wanted`.

## License
MeshHound is MIT licensed. By sending a pull request you agree that your change is released under the same license.
