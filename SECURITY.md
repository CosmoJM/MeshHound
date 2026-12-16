# Security

MeshHound is meant to run on your **home network or VPN**, not on the open internet.

- Accounts use argon2 password hashes; sessions are server-side, with CSRF tokens on every form and SameSite cookies.
  Repeated wrong passwords are slowed down.
- The webhook (`/api/notify`) needs a token; push URLs contain a random token per monitor.
- Your Apprise URLs and the radio's Bluetooth PIN are stored in the SQLite database (`meshhound.db`, file mode 600).
  Protect the data folder and your config exports like a password file.
- If you need remote access, use a VPN (WireGuard, Tailscale) or a reverse proxy with HTTPS and its own login in front.

## Reporting a vulnerability
Please don't open a public issue. Use GitHub's **Security → Report a vulnerability** on this repository
(private advisory). You'll get a reply within a week.
