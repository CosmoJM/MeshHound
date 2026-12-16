# Changelog

## Unreleased
### Development
- Lint and format with `ruff` (config in `pyproject.toml`), a `pre-commit` config, and a coverage gate in CI
  (`coverage run -m pytest`; the floor rises as tests land). The codebase was reformatted once; no behaviour changes.

## 0.1.1 (2026-12)
- Docker image now builds on armv7 (compiles the few dependencies without prebuilt ARM wheels).
- Lighter install: plain `uvicorn` instead of `uvicorn[standard]`.

## 0.1.0 (2026-12)
First public release.
- Monitors: ping, TCP port, HTTP(S) (status codes, keyword, TLS expiry), DNS, internet reachable, push/heartbeat,
  MeshCore node last heard. Retries, intervals, importance (critical/normal/info), tags, dependencies, pause.
- Alerts: state changes only, grouped per batch, flap-safe, dependency folding, quiet hours, per-target importance.
- Delivery: MeshCore private channel or direct message (ACK + retry), Apprise (100+ services), a persisted queue,
  an hourly mesh airtime budget, and outage mode (mesh first; regular notifications held until the internet is back).
- Radio: Bluetooth (BlueZ), Bluetooth direct over USB (Bumble, for old kernels like the UniFi Cloud Key Gen1),
  USB serial, Wi-Fi/TCP. Auto-reconnect, private channel creation, adverts, contacts.
- Web GUI: phone-first, dark/light themes, admin + users, mesh chat, log, Uptime Kuma import, YAML backup/restore,
  inbound webhook to the mesh, `!status` replies over DM (opt-in).
- Install: guided one-line installer (systemd), Docker image (amd64/arm64/armv7).
