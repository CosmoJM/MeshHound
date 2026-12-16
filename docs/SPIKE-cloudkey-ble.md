# Spike: Bluetooth (BLE) on UniFi Cloud Key Gen1 (2026-12-15)

Box: UC-CK Gen1 → Debian 11 (kernel 3.10.20-ubnt-mtk), BT chip Qualcomm Atheros AR3012 (USB 0cf3:3004, btusb).

| Path | Result |
|---|---|
| uv + standalone **Python 3.12.16** (armv7) + `meshcore` 2.3.25 + `bleak` 3.1.0 | ✅ installs/imports (185 MB in /srv) |
| **BlueZ 5.55 + bleak** | ❌ bluetoothd: "Failed to create GATT database for adapter / Unable to register new adapter" → bleak sees no adapter. Kernel 3.10 lacks what BlueZ 5.55 needs (kernel can't be upgraded). |
| **Bumble** (Google, pure-Python BT stack) via `hci-socket:0` | ❌ python-build-standalone has no `AF_BLUETOOTH` |
| **Bumble via USB transport** `usb:0CF3:3004` (libusb1; detaches btusb while running) | ✅ **26 BLE devices in 15 s**, RSSI −32…−82. Needs `libusb-1.0-0`; build needed `libffi-dev build-essential` for cffi. |

Takeaways for MeshHound:
- Normal Linux (Pi, PC, VM w/ BT): `meshcore` + bleak/BlueZ as-is.
- Old-kernel boxes (Cloud Key Gen1 & similar): **Bumble USB transport** — a custom meshcore connection class
  (Nordic-UART-style GATT: write RX, notify TX) built on Bumble. Ship as an opt-in "direct BLE" radio mode.
- Next: connect + pair (PIN) to WIO Tracker L1 BLE companion, send/receive DM + channel, reconnect tests, 24 h soak; then T114.

## 2026-12-15 evening: real radio (WIO Tracker L1, BLE companion)
- `spikes/bumble_cx.py` = MeshCore connection class on Bumble (scan by "MeshCore" name prefix, connect, pair with PIN
  via KEYBOARD_INPUT_ONLY delegate, bond saved in a JsonKeyStore, MTU 247, NUS subscribe/write). Drops straight into `MeshCore(cx)`.
- `spikes/ck_hello.py`: ✅ first try. Paired, self info, battery, 3 contacts, 4 channels. 3 more runs reused the bond fine.
  The adapter goes back to btusb after `close()`.
- `spikes/ck_soak.py`: 24 h soak started 21:52 as transient unit `meshhound-soak` on the Cloud Key
  (`journalctl -u meshhound-soak`). Logs RX messages (no content), drops/reconnects, ping every 10 min. Sends nothing.
- To do: a reconnect test (tracker power-cycle / out of range while the soak runs), a DM + private-channel send test, then the T114.
