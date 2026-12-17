"""Apprise notifications, sent from a short-lived child process.

Apprise loads about 230 plugin modules (over 20 MB of memory) the first time it reads a URL, and Python can't unload
modules. Sending from a child process that exits keeps that memory out of the long-running server, which matters on a
512 MB Pi Zero 2 W. Notifications only go out when something changes, so the child's start-up time (about a second on
a Pi) is a fair price.

The request goes to the child on stdin, not on the command line, because Apprise URLs carry tokens and passwords.
"""

from __future__ import annotations

import asyncio
import json
import sys
import warnings

from . import plain

TIMEOUT = 120  # seconds for one send, including the child's start-up


async def _run(request: dict, timeout: float = TIMEOUT) -> tuple[bool, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "meshhound.notify",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:
        return False, "couldn't start the notifier: " + plain.explain(e)
    try:
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(request).encode()), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, f"no answer within {timeout:g} s"
    try:
        res = json.loads(out.decode().strip().splitlines()[-1])
        return bool(res["ok"]), str(res["info"])[:200]
    except (ValueError, IndexError, KeyError, TypeError):
        why = err.decode(errors="replace").strip().splitlines()
        return False, f"notifier failed: {why[-1] if why else f'exit code {proc.returncode}'}"[:200]


async def send(url: str, title: str, body: str) -> tuple[bool, str]:
    """Send one notification. Returns (ok, 'sent' or the reason it wasn't)."""
    return await _run({"action": "send", "url": url, "title": title, "body": body})


UNKNOWN_URL = "Apprise doesn't understand that URL"


async def check_url(url: str) -> tuple[bool, str]:
    """Whether Apprise understands the URL, and if not, why. Nothing is sent."""
    return await _run({"action": "check", "url": url}, timeout=60)


def _handle(req: dict) -> dict:
    with warnings.catch_warnings():  # this child is single-threaded, so changing the filters here is safe
        # Apprise 2.x imports imghdr while loading its plugins (to stand in for it on 3.13+, where it was removed).
        # On 3.11 and 3.12 that import warns, which would fail every send under PYTHONWARNINGS=error.
        warnings.filterwarnings("ignore", message="'imghdr' is deprecated", category=DeprecationWarning)
        import apprise

        a = apprise.Apprise()
        if not a.add(str(req.get("url") or "")):
            return {"ok": False, "info": UNKNOWN_URL}
        if req.get("action") == "check":
            return {"ok": True, "info": "ok"}
        ok = bool(a.notify(body=str(req.get("body") or ""), title=str(req.get("title") or "")))
    return {"ok": ok, "info": "sent" if ok else "service refused the message"}


async def private_host(url: str) -> str | None:
    """The host of an Apprise URL when it is this machine or on a private network, else None.

    Personal targets of non-admin accounts may only reach the internet: otherwise any account could make this box
    send requests (json://, form://, mqtt://...) into the LAN. A host that can't be resolved (a bot token in
    tgram://, a service's own API) is left to Apprise."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    for *_, addr in found:
        ip = ipaddress.ip_address(str(addr[0]).split("%")[0])
        if not (getattr(ip, "ipv4_mapped", None) or ip).is_global:
            return host
    return None


def main() -> None:
    try:
        res = _handle(json.load(sys.stdin))
    except Exception as e:  # report anything as a failed send, never a traceback
        res = {"ok": False, "info": plain.explain(e, 200)}
    sys.stdout.write(json.dumps(res) + "\n")


if __name__ == "__main__":
    main()
