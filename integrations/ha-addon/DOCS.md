# MeshHound

MeshHound watches your home network (websites, ping, ports, Home Assistant entities and more) and sends alerts over
a MeshCore LoRa radio as well as regular notifications, so they still reach you when the internet is down.

## First start

1. Start the add-on, then press **Open web UI** (or open `http://homeassistant.local:8787/`).
2. Create the admin account. The setup wizard then connects the radio, makes a private alert channel and adds your
   first monitors.

The page is on its own port, 8787. It does not appear in the Home Assistant sidebar yet.

## Connecting the radio

- **USB cable:** plug the companion radio into the Home Assistant machine and restart the add-on. In the wizard pick
  *USB serial*. Prefer the `/dev/serial/by-id/…` name, which stays the same after a reboot; `/dev/ttyUSB0` or
  `/dev/ttyACM0` also work.
- **Wi-Fi:** pick *Wi-Fi companion (TCP)* and enter the radio's address and port, for example `192.168.1.50` and
  `5000`.
- **Bluetooth** is not supported in the add-on. Home Assistant's own Bluetooth integration uses the adapter, and
  sharing it is unreliable. Use a USB or Wi-Fi radio.

## Things to know

- **Router monitor:** the wizard's suggested *Router/gateway* monitor sees the add-on network's gateway
  (`172.30.32.1`), not your router. Change it to your router's address, for example `192.168.1.1`.
- **Time zone:** the add-on uses Home Assistant's time zone.
- **Backups:** MeshHound's data, including `secret.key`, is in the add-on's own folder, so Home Assistant backups
  include it.
- **Option `log_level`:** how much goes to the add-on's **Log** tab (`debug`, `info`, `warning`, `error`).
- **Watching Home Assistant itself:** add a *Home Assistant entity* monitor with the URL `http://homeassistant:8123`
  and a long-lived access token from your Home Assistant profile (under Security).
