"""Command line: `meshhound serve` (default), admin helpers (meshhound/cli.py) and `doctor` (meshhound/doctor.py)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys

from . import __version__


def _data_dir(args) -> str:
    return os.path.abspath(args.data or os.environ.get("MESHHOUND_DATA") or "./data")


def _healthcheck() -> int:
    import ssl
    import urllib.request

    tls = os.environ.get("MESHHOUND_TLS", "").lower() in ("1", "true", "yes", "on") or os.environ.get(
        "MESHHOUND_TLS_CERT"
    )
    url = f"{'https' if tls else 'http'}://127.0.0.1:{os.environ.get('MESHHOUND_PORT', '8787')}/healthz"
    # checking our own server on loopback: its certificate is self-signed or names the public host
    ctx = ssl._create_unverified_context() if tls else None  # nosec B323  # loopback self-check only
    try:
        with urllib.request.urlopen(url, timeout=4, context=ctx) as r:  # nosec B310  # fixed local URL
            return 0 if r.status == 200 else 1
    except Exception as e:
        print(f"unhealthy: {e}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="meshhound", description="Off-grid monitoring & alerts over MeshCore.")
    p.add_argument("--version", action="version", version=f"MeshHound {__version__}")
    p.add_argument("--data", help="data folder (default $MESHHOUND_DATA or ./data)")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("serve", help="run the web app + monitors (default)")
    s.add_argument("--host", default=os.environ.get("MESHHOUND_HOST", "0.0.0.0"))  # nosec B104  # LAN service
    s.add_argument("--port", type=int, default=int(os.environ.get("MESHHOUND_PORT", "8787")))
    s.add_argument("--log-level", default=os.environ.get("MESHHOUND_LOG", "info"))
    s.add_argument(
        "--tls",
        action="store_true",
        default=os.environ.get("MESHHOUND_TLS", "").lower() in ("1", "true", "yes", "on"),
        help="serve HTTPS with a self-signed certificate made in the data folder",
    )
    s.add_argument(
        "--cert", default=os.environ.get("MESHHOUND_TLS_CERT"), help="your own certificate (PEM); implies --tls"
    )
    s.add_argument("--key", default=os.environ.get("MESHHOUND_TLS_KEY"), help="the key for --cert (PEM)")
    s.add_argument(
        "--forwarded-allow-ips",
        default=os.environ.get("MESHHOUND_FORWARDED_ALLOW_IPS", "127.0.0.1"),
        help="reverse proxies whose X-Forwarded-For/-Proto headers are trusted (comma separated; default 127.0.0.1)",
    )
    s.add_argument(
        "--root-path",
        default=os.environ.get("MESHHOUND_ROOT_PATH", ""),
        help="serve under a sub-path behind a reverse proxy, e.g. /meshhound (default: the site root); see docs/PROXY.md",
    )
    s.add_argument(
        "--config",
        default=os.environ.get("MESHHOUND_CONFIG"),
        help="meshhound.yaml to apply at start (default $MESHHOUND_CONFIG, else the one in the data folder if any)",
    )
    r = sub.add_parser("reset-password", help="set a user's password (e.g. a forgotten admin password)")
    r.add_argument("username")
    r.add_argument(
        "--reset-2fa",
        action="store_true",
        help="also turn off the user's two-step sign-in (a lost phone); leave the password empty to keep it",
    )
    sub.add_parser("check-ble", help="scan for MeshCore radios over Bluetooth and exit")
    sub.add_parser("healthcheck", help="exit 0 if the web app on this machine answers (Docker's HEALTHCHECK)")
    mon = sub.add_parser("monitor", help="list, add, pause or resume monitors").add_subparsers(dest="action")
    mon.required = True
    mon.add_parser("list", help="every monitor with its state").add_argument("--json", action="store_true")
    a = mon.add_parser("add", help="add a monitor, checked like the web form")
    a.add_argument("--name", required=True)
    a.add_argument("--type", required=True, help="http, ping, tcp, dns, push, ...")
    a.add_argument("--set", action="append", metavar="KEY=VALUE", help="a setting, e.g. url=https://nas.local")
    for action in ("pause", "resume"):
        mon.add_parser(action, help=f"{action} a monitor").add_argument("ref", help="monitor id or exact name")
    sub.add_parser("test-alert", help="queue a test message to an alert target").add_argument(
        "ref", help="target id or exact name"
    )
    e = sub.add_parser("export", help="write the config file (as Settings > Download)")
    e.add_argument("-o", "--output", help="file to write (default: standard output)")
    e.add_argument("--secrets", action="store_true", help="include passwords and Apprise URLs")
    sub.add_parser("import", help="add monitors, targets and settings from a config file").add_argument("file")
    c = sub.add_parser("config", help="config as code: check meshhound.yaml").add_subparsers(dest="action")
    c.required = True
    c.add_parser("check", help="check a config file and print what's wrong (exit 1)").add_argument("path", nargs="?")
    c.add_parser("reload", help="check meshhound.yaml, then have the running server apply it again")
    d = sub.add_parser("doctor", help="check this machine for common problems")
    d.add_argument("--json", action="store_true")
    d.add_argument("--ble", action="store_true", help="also scan for a Bluetooth (BlueZ) radio")
    args = p.parse_args(argv)
    data = _data_dir(args)
    if args.cmd in ("monitor", "test-alert", "export", "import"):
        from . import cli

        return cli.main(args, data)
    if args.cmd == "config":
        from . import cli

        return cli.config_main(args, data)
    if args.cmd == "doctor":
        from . import doctor

        return doctor.main(data, args.json, args.ble)
    os.makedirs(data, mode=0o700, exist_ok=True)
    db_path = os.path.join(data, "meshhound.db")

    if args.cmd in (None, "serve"):
        from .web.rootpath import clean_root_path

        try:
            root = clean_root_path(getattr(args, "root_path", os.environ.get("MESHHOUND_ROOT_PATH", "")))
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        import uvicorn

        from .web.app import create_app

        level = getattr(args, "log_level", "info")
        logging.basicConfig(level=level.upper(), format="%(asctime)s %(name)s %(levelname)s %(message)s")
        for noisy in ("meshcore", "bumble", "httpx", "aiosqlite"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        host = getattr(args, "host", "0.0.0.0")  # nosec B104  # LAN service by design; --host narrows it
        port = getattr(args, "port", 8787)
        cert, key = getattr(args, "cert", None), getattr(args, "key", None)
        tls_kw, print_fp = {}, None
        if cert or key or getattr(args, "tls", False):
            from . import tls

            try:
                if bool(cert) != bool(key):
                    raise tls.TLSError("--cert and --key go together")
                if not cert:
                    cert, key = tls.self_signed(data)
                tls.check_pair(cert, key)
                print_fp = tls.fingerprint(cert)
            except tls.TLSError as e:
                print(f"HTTPS: {e}", file=sys.stderr)
                return 2
            tls_kw = {"ssl_certfile": cert, "ssl_keyfile": key}
        scheme = "https" if tls_kw else "http"
        print(f"MeshHound {__version__}: data in {data}; open {scheme}://<this-box>:{port}{root}/", flush=True)
        if print_fp:
            print(f"Certificate SHA-256 fingerprint: {print_fp}", flush=True)
        from . import cli

        app = create_app(
            db_path,
            data,
            forwarded_allow_ips=getattr(args, "forwarded_allow_ips", "127.0.0.1"),
            tls_fingerprint=print_fp,
            root_path=root,
            local_token=cli.write_local_file(data, scheme, host, port),  # how the command line reaches us
            config_path=getattr(args, "config", None),
        )
        # proxy headers and the root path are handled inside the app (create_app), so both are tested with it; uvicorn's
        # own root_path would break a proxy that passes the prefix on instead of stripping it
        uvicorn.run(app, host=host, port=port, log_level="warning", proxy_headers=False, **tls_kw)
        return 0

    if args.cmd == "healthcheck":
        return _healthcheck()

    if args.cmd == "reset-password":
        from . import auth
        from .db import DB

        async def go() -> int:
            db = DB(db_path)
            await db.open()
            try:
                u = await db.one("SELECT id FROM users WHERE username=?", (args.username,))
                if not u:
                    print("No such user.", file=sys.stderr)
                    return 1
                pw = getpass.getpass("New password" + (" (empty: keep it)" if args.reset_2fa else "") + ": ")
                if pw != getpass.getpass("Again: "):
                    print("Passwords don't match.", file=sys.stderr)
                    return 1
                if pw or not args.reset_2fa:
                    await auth.set_password(db, u["id"], pw)
                    await db.log("auth", f"password for '{args.username}' reset from the command line")
                if args.reset_2fa:
                    await auth.reset_two_step(db, u["id"])
                    await db.log("auth", f"two-step sign-in for '{args.username}' turned off from the command line")
                print("Done.")
                return 0
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
            finally:
                await db.close()

        return asyncio.run(go())

    if args.cmd == "check-ble":
        from .radio import adapters

        usb = adapters.list_usb()
        if usb:
            print("USB Bluetooth adapters (for Bluetooth direct over USB; see docs/HARDWARE.md):")
            for a in usb:
                print("\n".join(adapters.describe(a)))
            print()

        async def scan() -> int:
            try:
                from bleak import BleakScanner
            except ImportError:
                print("bleak isn't installed.", file=sys.stderr)
                return 1
            try:
                found = await BleakScanner.discover(timeout=10, return_adv=True)
            except Exception as e:  # no BlueZ, or it can't use the adapter (e.g. Cloud Key Gen1)
                print(f"Scanning through BlueZ failed: {e}", file=sys.stderr)
                return 1
            n = 0
            for d, adv in found.values():
                if (adv.local_name or d.name or "").startswith("MeshCore"):
                    print(f"{d.address}  {adv.local_name or d.name}  RSSI {adv.rssi}")
                    n += 1
            if not n:
                print("No MeshCore radios found. Is Bluetooth on, and the radio disconnected from your phone?")
            return 0 if n else 1

        return asyncio.run(scan())
    return 0


if __name__ == "__main__":
    sys.exit(main())
