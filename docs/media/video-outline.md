# Video outline: "E-waste Cloud Key → off-grid home watchdog"

Target length **7 minutes** (fits 5–8). Timings are the start of each section; trim the install section first if
it runs long. Shot numbers refer to [shot-list.md](shot-list.md). Everything on screen comes from a demo instance
with the fake radio or a test mesh: see the pre-shoot checklist there.

| # | Section | Start | Length |
|---|---|---|---|
| 1 | Cold open: the internet is unplugged, phones still buzz | 0:00 | 0:30 |
| 2 | The problem | 0:30 | 0:45 |
| 3 | The hardware | 1:15 | 1:15 |
| 4 | Install | 2:30 | 1:30 |
| 5 | Alert demo with the internet unplugged | 4:00 | 1:45 |
| 6 | Family phones getting the alert | 5:45 | 1:00 |
| 7 | Wrap-up | 6:45 | 0:15–0:45 |

## 1. Cold open (0:00–0:30) · shots 1–3
- Hands pull the WAN cable out of the router. The router's internet light goes out.
- A few seconds later two phones on the kitchen table light up: a MeshCore message "Internet down" arrives with no
  internet and no mobile data (show flight mode on one of them).
- Line: "My internet is down, and my house just told me. Over radio. From a box that was headed for the bin."
- Title card with the thumbnail art.

## 2. The problem (0:30–1:15) · shots 4–5
- Home lab alerts (Uptime Kuma, ntfy, email) all need the same internet connection they are watching. When the ISP
  or the power goes, the alerts go quiet exactly when you need them.
- A mobile backup link costs money every month and still fails in a wide outage.
- The idea: watch things locally and send alerts over a **LoRa mesh** (MeshCore), which needs no internet, no SIM and
  very little power.
- Keep it honest: LoRa is slow and shared, so alerts are short and few. That is a feature (mesh etiquette), not a bug.

## 3. The hardware (1:15–2:30) · shots 6–10
- **UniFi Cloud Key Gen1** out of a drawer: quad-core ARM, 2 GB RAM, 16 GB storage, built-in Bluetooth 4.0, PoE in,
  about 3 W. Ubiquiti stopped supporting it, so many sit unused.
- **A MeshCore companion radio** (for example a Seeed WIO Tracker L1 or Heltec V3) within a few metres of the Cloud Key.
  The Cloud Key talks to it over Bluetooth.
- **Family phones** each pair with their own small companion radio and use the MeshCore app. A repeater on a high
  point (optional) stretches the range.
- Optional: a small UPS so the Cloud Key and radio outlive a power cut.
- On-screen cost table: Cloud Key (free / e-waste), radios, optional repeater. Use round numbers, no shop links.

## 4. Install (2:30–4:00) · shots 11–17
- Debian 11 on the Cloud Key with the community uck-gen1 project (time-lapse; it takes about an hour). Say clearly:
  Debian 11 no longer gets security updates, so keep the Cloud Key on the LAN only.
- The one-line installer with `--bumble` (Bluetooth direct over USB, because the stock Bluetooth stack can't work on
  the Cloud Key's old kernel). Show the command, not a terminal with a prompt that shows a host or user name.
- First visit: create the admin account, then the setup wizard: **Radio** (Bluetooth direct over USB, transport
  `usb:0CF3:3004`, the radio's PIN), **Private channel** (blur the key), **Alert target**, **Suggested monitors**
  (Internet reachable, Router/gateway, This MeshHound).
- Add two monitors that make sense at home: the NAS (`nas.local`) and a push monitor for the nightly backup.
- `meshhound doctor` output: one line per check, all ticks.

## 5. Alert demo with the internet unplugged (4:00–5:45) · shots 18–24
- Status page on a laptop, all green.
- Pull the WAN cable. *Internet reachable* goes down; MeshHound switches to outage mode and the alert goes out over
  LoRa. Show the radio's light blinking, then the Status page and the outbox on the Alerts page.
- Switch off the NAS too: a second short alert. Mention batching (several changes in one message) and the hourly
  budget so the mesh never gets flooded.
- Plug the internet back in: a recovery message, and regular notifications get one outage summary ("Internet was
  down …, during it: NAS down …").
- Point out the message length: every mesh alert fits in 130 bytes.

## 6. Family phones getting the alert (5:45–6:45) · shots 25–29
- Two phones in flight mode with Bluetooth on, each with its companion radio: the alert arrives on the private
  channel.
- Someone replies `!ack nas` as a direct message; the monitor page shows "acknowledged". `!status` gets a one-line
  answer (turned on under Alerts → Rules; off by default).
- Quiet hours (Alerts page): at night only critical alerts go out, so a printer going offline doesn't wake anyone.
- Each family member can also have their own account on the web page, with their own alerts.

## 7. Wrap-up (6:45–7:30) · shots 30–31
- Recap in one sentence: an old box, a cheap radio and MeshHound give you alerts that work when the internet doesn't.
- Limits, said plainly: the Cloud Key stays on Debian 11 (LAN only); LoRa range depends on terrain; this is a
  watchdog for a home, not a security system.
- Where to get it: the GitHub repository; other hardware works too (Raspberry Pi, old PC, NAS with Docker).
- Ask viewers to send a hardware report through the issue form if they try other boards.
