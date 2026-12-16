# Security

MeshHound is meant to run on your **home network or VPN**, not on the open internet.

- Accounts use argon2 password hashes; sessions are server-side, with CSRF tokens on every form and SameSite cookies.
  Repeated wrong passwords are slowed down per address and per username, and the counts survive a restart. A
  username with 10 wrong passwords in 15 minutes is locked for up to 15 minutes; sessions already open keep working.
- The webhook (`/api/notify`) needs a token; push URLs contain a random token per monitor.
- Your Apprise URLs and the radio's Bluetooth PIN are stored encrypted (AES-256-GCM) in the database. The key is
  `secret.key` in the data folder (file mode 600), so a copy of `meshhound.db` alone doesn't reveal them; the data
  folder as a whole does. Protect it like a password file. The web pages show only the start of a saved URL
  (`ntfy://…`); admins can show the whole URL, and that is written to the event log.
- Config downloads leave the secrets out unless you tick "Include secrets". Keep a file with secrets private.
- If you need remote access, use a VPN (WireGuard, Tailscale) or a reverse proxy with HTTPS and its own login in front.
- HTTPS is optional: `--tls` makes a self-signed certificate (key readable by MeshHound only), or bring your own. The
  session cookie is marked secure whenever the page was reached over HTTPS, directly or through a proxy listed in
  `--forwarded-allow-ips`. Forwarded headers from any other address are ignored.

## Reporting a vulnerability
Please don't open a public issue. Use GitHub's **Security → Report a vulnerability** on this repository
(private advisory). You'll get a reply within a week.
