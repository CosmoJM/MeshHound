## What
<!-- What this changes, in a sentence or two. Link the issue: "Closes #123". -->

## Why
<!-- The problem it solves or who it helps. -->

## How tested
<!-- Tests added or changed, commands run, the fake radio scenario, screenshots for page changes
     (phone 390 px and desktop, dark theme). -->

## Not verified
<!-- What you could not check, e.g. behaviour on a real radio or a specific board. Say "nothing" if so. -->

## Checklist
- [ ] Tests cover the change, and `pytest -q` passes
- [ ] `ruff format . && ruff check .` and `bandit -c pyproject.toml -r meshhound` are clean
- [ ] `CHANGELOG.md` has a line under `## Unreleased`
- [ ] README or `docs/` updated if behaviour or a page changed; items that need a device are on `docs/HARDWARE-CHECKLIST.md`
- [ ] No personal data in code, tests, docs or screenshots (only `192.168.1.x`, `example.com`, `nas.local`)
- [ ] Mesh etiquette: no periodic traffic on shared channels, messages within the byte limit, chatty features off by default
- [ ] Database changes are a new migration at the end of `MIGRATIONS`, with an upgrade test from v0.1.1
- [ ] New routes have a row in `tests/test_route_security.py`; state-changing routes are POST with a CSRF check
- [ ] New dependencies are explained above (size, armv7 wheels), or there are none
