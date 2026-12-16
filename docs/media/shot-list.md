# Shot list: "E-waste Cloud Key → off-grid home watchdog"

Goes with [video-outline.md](video-outline.md). "Page" is the MeshHound page on screen; record pages from a demo
instance (see the checklist below), in the dark theme, at desktop width (1280 px) unless it says phone (390 px).

## Rules for everything on screen
- **No faces.** Hands, phones and devices only. No reflections in screens, windows or the Cloud Key's case.
- **No real names, addresses or places:** no street signs, house numbers, post, maps or GPS positions. Contacts and
  nodes use demo names ("Phone A", "Phone B", "Hill Repeater").
- **No keys or tokens:** blur channel keys (shown once in the wizard), the webhook token, push URLs, API tokens,
  Bluetooth PINs, Apprise URLs and anything in a QR code. Blur public keys on the Radio page and in the MeshCore app.
- **No network details** beyond `192.168.1.x`, `nas.local` and `example.com`. No public IP, no Wi-Fi network names,
  no MAC addresses or serial numbers (the Cloud Key's label is on the bottom: keep it out of shot).
- **No notifications** from other apps: phones in Do Not Disturb with only the MeshCore app allowed.

## Shots
| # | Section | On screen | Page / source | B-roll ideas | Blur / check |
|---|---|---|---|---|---|
| 1 | Cold open | Hand pulls the WAN cable; router's internet light goes off | Router | Slow-motion cable pull | Router label and Wi-Fi name sticker |
| 2 | Cold open | Two phones light up with "Internet down" | MeshCore app | Phone in flight mode, status bar visible | Contact names are demo names |
| 3 | Cold open | Title card | thumbnail.svg | Logo animation from the banner | — |
| 4 | Problem | A phone with no new alerts while the router is offline | Generic phone screen | ISP outage map drawn by hand (no real map) | No carrier name |
| 5 | Problem | Diagram: house → internet → phone, the internet crossed out; then house → LoRa → phone | Drawn graphic | Mesh-node motif from BRAND.md | — |
| 6 | Hardware | Cloud Key Gen1 coming out of a drawer | Desk | Dusty drawer of old network gear | Serial label on the bottom |
| 7 | Hardware | Cloud Key spec overlay (ARM, 2 GB, BT 4.0, PoE, 3 W) | Graphic | PoE switch light coming on | — |
| 8 | Hardware | Companion radio next to the Cloud Key | Desk | Antenna screwed on, close-up | Node name on the radio's screen |
| 9 | Hardware | Two phones, each with its own small radio | Table | Radios in a backpack, on a fridge | Phone lock screens |
| 10 | Hardware | Cost table | Graphic | — | No shop names or prices with links |
| 11 | Install | uck-gen1 upgrade running | Terminal (time-lapse) | Clock spinning | Prompt shows no host or user name |
| 12 | Install | `install.sh --bumble` finishing | Terminal | — | Same |
| 13 | Install | Create the admin account | `/setup` | — | Use a demo password; never show it typed |
| 14 | Install | Wizard: Radio, Bluetooth direct over USB, `usb:0CF3:3004` | Setup wizard, Radio step | Radio's Bluetooth light pairing | **PIN** |
| 15 | Install | Wizard: Private channel made | Setup wizard, Private channel step | — | **Channel key and Copy key button** |
| 16 | Install | Wizard: suggested monitors ticked | Setup wizard, Suggested monitors step | — | Gateway shows 192.168.1.1 |
| 17 | Install | `meshhound doctor`, all ticks | Terminal | — | Data path only, no host name |
| 18 | Demo | Status page, all up | `/` (Status) | Laptop on the kitchen counter | Monitor names are demo names |
| 19 | Demo | WAN cable out again, Status page turns red | `/` | Split screen: router + Status page | — |
| 20 | Demo | Outbox, message sent; the message in the mesh chat | Alerts (outbox), Chat | Radio TX light blinking (macro) | Public keys of contacts |
| 21 | Demo | NAS switched off, second alert | `/` and monitor page | Hand on the NAS power button | NAS model sticker is fine; no serial |
| 22 | Demo | Byte count: message within 130 bytes | Alerts → template preview | — | Target URLs show only `ntfy://…` |
| 23 | Demo | Internet back, recovery message | `/` | Router light back on | — |
| 24 | Demo | Outage summary in a regular notification | Demo ntfy topic on `example.com` | — | **Topic name** |
| 25 | Phones | Alert on the private channel, flight mode on | MeshCore app | Phones side by side | Channel key, other channels' names |
| 26 | Phones | `!ack nas` sent as a DM | MeshCore app | Thumb typing | Contact key |
| 27 | Phones | Monitor page shows "acknowledged" | `/monitors/<id>` | — | — |
| 28 | Phones | `!status` and its one-line answer | MeshCore app + Alerts → Rules | — | — |
| 29 | Phones | Quiet hours setting (only critical alerts) | Alerts | Night-time kitchen, phone face down | — |
| 30 | Wrap-up | Cloud Key on the shelf by the switch, light steady | Shelf | Slow push-in | Rack labels, cable labels |
| 31 | Wrap-up | Repository page and "send a hardware report" | Browser | — | Browser bookmarks, profile picture, tabs |

## Pre-shoot checklist
- [ ] Record pages from a **demo instance**, not the real one: a fresh data folder (`meshhound --data ./demo serve`)
      on a spare machine or VM, with the **fake radio** (`python tests/fakeradio.py --port 5000`, Radio → Wi-Fi
      companion (TCP), `127.0.0.1:5000`) for every page that doesn't need real radio traffic.
- [ ] For shots that need real radios (2, 20, 25, 26, 28), use a **test mesh**: radios with demo names, a fresh
      private channel made only for the video, and contacts named "Phone A", "Phone B", "Hill Repeater".
- [ ] Monitors use demo names and addresses only (`NAS` → `nas.local`, router `192.168.1.1`, `example.com`).
- [ ] Demo admin password and webhook token; make a **new webhook token** and delete the test channel after the shoot.
- [ ] Browser: a clean profile with no bookmarks, extensions, history, account picture or other tabs.
- [ ] Terminal: a plain prompt (`PS1='$ '`), no host name, no shell history on screen.
- [ ] Phones: Do Not Disturb, demo contacts only, lock-screen photos and widgets off.
- [ ] Room: no faces, family photos, post, windows with a view of the street, or anything with an address.
- [ ] Watch the whole edit once just for the blur list above before uploading.
