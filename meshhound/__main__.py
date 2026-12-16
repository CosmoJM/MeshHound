"""Command line: `meshhound serve` (default) and a few admin helpers."""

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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="meshhound", description="Off-grid monitoring & alerts over MeshCore.")
    p.add_argument("--version", action="version", version=f"MeshHound {__version__}")
    p.add_argument("--data", help="data folder (default $MESHHOUND_DATA or ./data)")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("serve", help="run the web app + monitors (default)")
    s.add_argument("--host", default=os.environ.get("MESHHOUND_HOST", "0.0.0.0"))  # nosec B104  # LAN service
    s.add_argument("--port", type=int, default=int(os.environ.get("MESHHOUND_PORT", "8787")))
    s.add_argument("--log-level", default=os.environ.get("MESHHOUND_LOG", "info"))
    r = sub.add_parser("reset-password", help="set a user's password (e.g. a forgotten admin password)")
    r.add_argument("username")
    sub.add_parser("check-ble", help="scan for MeshCore radios over Bluetooth and exit")
    args = p.parse_args(argv)
    data = _data_dir(args)
    os.makedirs(data, mode=0o700, exist_ok=True)
    db_path = os.path.join(data, "meshhound.db")

    if args.cmd in (None, "serve"):
        import uvicorn

        from .web.app import create_app

        level = getattr(args, "log_level", "info")
        logging.basicConfig(level=level.upper(), format="%(asctime)s %(name)s %(levelname)s %(message)s")
        for noisy in ("meshcore", "bumble", "httpx", "aiosqlite"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        host = getattr(args, "host", "0.0.0.0")  # nosec B104  # LAN service by design; --host narrows it
        port = getattr(args, "port", 8787)
        print(f"MeshHound {__version__}: data in {data}; open http://<this-box>:{port}/", flush=True)
        uvicorn.run(create_app(db_path, data), host=host, port=port, log_level="warning", proxy_headers=True)
        return 0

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
                pw = getpass.getpass("New password: ")
                if pw != getpass.getpass("Again: "):
                    print("Passwords don't match.", file=sys.stderr)
                    return 1
                await auth.set_password(db, u["id"], pw)
                await db.log("auth", f"password for '{args.username}' reset from the command line")
                print("Done.")
                return 0
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
            finally:
                await db.close()

        return asyncio.run(go())

    if args.cmd == "check-ble":

        async def scan() -> int:
            try:
                from bleak import BleakScanner
            except ImportError:
                print("bleak isn't installed.", file=sys.stderr)
                return 1
            found = await BleakScanner.discover(timeout=10, return_adv=True)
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
