# Running MeshHound behind a reverse proxy

A reverse proxy (Caddy, nginx, Traefik, Nginx Proxy Manager) sits in front of MeshHound and handles HTTPS. You can
give MeshHound its own name (`https://meshhound.example.com/`) or put it under a path on a site you already have
(`https://example.com/meshhound/`).

**What was actually run:** none of the proxy configs below has been run against a real proxy yet; no proxy was
installed where this was written. They follow each proxy's documentation. What *was* run: MeshHound itself with
`--root-path /meshhound`, with requests both with and without the `/meshhound` prefix (the two ways a proxy can
pass a sub-path on), and the test suite, which opens every page under `/meshhound` and checks every link, form,
redirect and cookie. If you try one of these, please report what worked.

## The short version
- Point the proxy at `http://<meshhound-box>:8787`.
- Keep the `Host` header (most proxies do by default; nginx needs `proxy_set_header Host $host`).
- Send `X-Forwarded-Proto` and `X-Forwarded-For`, and tell MeshHound to trust them from the proxy's address
  (below).
- Under a sub-path only: start MeshHound with `--root-path /meshhound`.
- Allow uploads up to 20 MB (the Uptime Kuma import). nginx's default is 1 MB.
- Nothing else: MeshHound uses no WebSockets and no long polling. Pages refresh with a plain request every 5 to 10
  seconds, so default timeouts are fine.

## Serving under a sub-path
Start MeshHound with `--root-path /meshhound`, or set `MESHHOUND_ROOT_PATH=/meshhound`:
- systemd: `sudo systemctl edit meshhound` and add `Environment=MESHHOUND_ROOT_PATH=/meshhound` under
  `[Service]`, or re-run the installer with `--root-path /meshhound` (it keeps the setting on upgrades).
- Docker: add `- MESHHOUND_ROOT_PATH=/meshhound` under `environment:` in `compose.yml`.

The path starts with `/`, has no `/` at the end, and uses only letters, digits and `. _ ~ -`. MeshHound refuses to
start with anything else.

Every link, form, redirect, script request, cookie and the push and webhook URLs shown in the app then start with
`/meshhound/`. It doesn't matter whether the proxy strips the prefix before passing the request on or keeps it:
MeshHound accepts both. Opening `http://<meshhound-box>:8787/meshhound/` directly, without the proxy, works too.

Cookies are set for `Path=/meshhound`, so they don't go to other apps on the same site.

## Forwarded headers: what MeshHound trusts
MeshHound reads `X-Forwarded-For` (the real client address) and `X-Forwarded-Proto` (http or https) **only** from
the addresses in `--forwarded-allow-ips` (`MESHHOUND_FORWARDED_ALLOW_IPS`), `127.0.0.1` by default. From anyone
else they are ignored. Give a comma-separated list of addresses or networks, for example `192.168.1.5` or
`172.16.0.0/12` for a proxy in Docker. `*` trusts everyone: only use it if nothing but the proxy can reach
MeshHound.

They are used for:
- the login cookie's `Secure` flag (set when the request came in over HTTPS),
- counting wrong passwords per real client address, and the address shown for each session on the **Account** page,
- the scheme of the push and webhook URLs shown in the app.

MeshHound does not read `X-Forwarded-Host` or `X-Forwarded-Prefix`. The host comes from the `Host` header and the
prefix from `--root-path`.

**To check it works:** log in through the proxy. **Settings → Connection** should say you reached MeshHound over
HTTPS, and **Account** should show your own address for the session, not the proxy's. If it shows the proxy's
address, add that address to `--forwarded-allow-ips`.

## HTTPS and cookies
Let the proxy do HTTPS and talk plain HTTP to MeshHound on your network (or keep MeshHound's own `--tls` and point
the proxy at `https://`, if the proxy is on another machine and you want that hop encrypted too). MeshHound sets its
cookies `HttpOnly` and `SameSite=Lax`, and `Secure` when the request came in over HTTPS. It does not send HSTS; set
that on the proxy if you want it.

If the proxy runs on the same machine, start MeshHound with `--host 127.0.0.1` so nobody can go around the proxy.

## Don't put it on the internet without a lock
MeshHound has its own login, but it isn't built to face the internet directly. For access from away, a VPN
(WireGuard, Tailscale) is the simplest safe choice. If you publish it through a proxy anyway, add a second lock on
the proxy (basic auth, or single sign-on such as Authelia or Authentik), keep MeshHound updated, and use long
passwords. Push monitors (`/api/push/...`) and the webhook (`/api/notify`) carry their own tokens; if something
outside needs them, let only those paths through the extra lock.

---

## Caddy
Caddy keeps the `Host` header and sends `X-Forwarded-For` and `X-Forwarded-Proto` by default, and gets certificates
by itself.

Own name:
```
meshhound.example.com {
    reverse_proxy 127.0.0.1:8787
}
```

Sub-path (MeshHound started with `--root-path /meshhound`):
```
example.com {
    redir /meshhound /meshhound/
    handle /meshhound/* {
        reverse_proxy 127.0.0.1:8787
    }
    # ... the rest of your site
}
```
`handle_path` instead of `handle` strips the prefix; that works too.

## nginx
Own name:
```nginx
server {
    listen 443 ssl;
    server_name meshhound.example.com;
    ssl_certificate     /etc/letsencrypt/live/meshhound.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/meshhound.example.com/privkey.pem;
    client_max_body_size 20m;

    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Sub-path, inside the `server` block of `example.com` (MeshHound started with `--root-path /meshhound`):
```nginx
    location /meshhound/ {
        proxy_pass http://127.0.0.1:8787;   # no path after the port: the /meshhound prefix is passed on
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 20m;
    }
```
`proxy_pass http://127.0.0.1:8787/;` (with a `/` at the end) strips the prefix instead; MeshHound works either way.
nginx sends `/meshhound` on to `/meshhound/` by itself.

## Traefik (Docker Compose labels)
Traefik keeps the `Host` header and sends the `X-Forwarded-*` headers by default. MeshHound sees the Traefik
container's address, so trust the Docker network.

Own name:
```yaml
services:
  meshhound:
    image: ghcr.io/cosmojm/meshhound:latest
    volumes:
      - ./data:/data
    environment:
      - MESHHOUND_FORWARDED_ALLOW_IPS=172.16.0.0/12
    labels:
      - traefik.enable=true
      - traefik.http.routers.meshhound.rule=Host(`meshhound.example.com`)
      - traefik.http.routers.meshhound.entrypoints=websecure
      - traefik.http.routers.meshhound.tls.certresolver=letsencrypt
      - traefik.http.services.meshhound.loadbalancer.server.port=8787
```
`websecure` and `letsencrypt` are the entry point and certificate resolver names from your Traefik setup.
Remove the `ports:` section from MeshHound's own `compose.yml` if Traefik should be the only way in.

Sub-path: add `- MESHHOUND_ROOT_PATH=/meshhound` under `environment:` and use this rule instead:
```yaml
      - traefik.http.routers.meshhound.rule=Host(`example.com`) && PathPrefix(`/meshhound`)
```
No `stripprefix` middleware is needed (adding one also works). Traefik's own upload limit is off by default.

## Nginx Proxy Manager
Own name: **Hosts → Proxy Hosts → Add Proxy Host**.
- Domain names: `meshhound.example.com`
- Scheme `http`, forward hostname `192.168.1.10` (the MeshHound box), port `8787`
- **SSL** tab: request a certificate, tick **Force SSL**.
- **Advanced** tab: `client_max_body_size 20m;`
- **Websockets Support** isn't needed (leaving it on does no harm).

Sub-path: open the proxy host for `example.com`, **Custom locations → Add location**: location `/meshhound/`,
scheme `http`, forward hostname `192.168.1.10`, port `8787`. Start MeshHound with `--root-path /meshhound`.

Nginx Proxy Manager usually runs in Docker, so MeshHound sees the Docker host's or the container's address. Check
**Account** after logging in, and put the address shown there in `MESHHOUND_FORWARDED_ALLOW_IPS`.
