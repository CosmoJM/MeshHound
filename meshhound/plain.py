"""Plain-language reasons for errors a user can see: on the status page, in alerts, the event log and flash messages.

`explain` turns an exception into a short sentence that says what went wrong in everyday words, never a Python
class name. The technical text belongs in the server log, where whoever runs MeshHound can find it.
"""

from __future__ import annotations

import errno
import socket
import ssl

# errno -> what it means for someone watching a dashboard
OS_REASONS = {
    errno.ECONNREFUSED: "the device answered but refused the connection: nothing is listening on that port",
    errno.EHOSTUNREACH: "no route to that address: the device is off, or the network can't reach it",
    errno.ENETUNREACH: "the network is unreachable: this machine has no way to that address",
    errno.ETIMEDOUT: "no answer: the device didn't respond in time",
    errno.ECONNRESET: "the device dropped the connection",
    errno.ECONNABORTED: "the connection was cut off",
    errno.EPIPE: "the device closed the connection",
    errno.EADDRNOTAVAIL: "this machine can't use that address",
    errno.EACCES: "this machine isn't allowed to do that (permission denied)",
    errno.EPERM: "this machine isn't allowed to do that (blocked by a firewall or the system)",
    errno.ENOENT: "it isn't there (no such file or device)",
    errno.ENODEV: "the device isn't there: is it plugged in?",
    errno.EBUSY: "the device is in use by another program",
    errno.ENOSPC: "the disk is full",
}

GENERIC = "something went wrong"


def _errno(e: BaseException) -> int | None:
    while e is not None:
        n = getattr(e, "errno", None)
        if isinstance(n, int):
            return n
        e = e.__cause__ or e.__context__  # type: ignore[assignment]
    return None


def _message(e: BaseException) -> str:
    text = (getattr(e, "strerror", None) or str(e) or "").strip()
    if text.startswith("[Errno"):  # "[Errno 111] Connection refused" -> "Connection refused"
        text = text.split("]", 1)[-1].strip()
    return text


def explain(e: BaseException, limit: int = 150) -> str:
    """A short, plain reason for `e`, at most `limit` characters."""
    text = _message(e)
    low = f"{type(e).__name__} {text}".lower()
    if isinstance(e, TimeoutError) or "timed out" in low or "timeout" in type(e).__name__.lower():
        out = "no answer: it didn't respond in time"
    elif isinstance(e, socket.gaierror) or "name or service not known" in low or "nodename nor servname" in low:
        out = "can't find that name: check the address, or this machine's DNS"
    elif isinstance(e, ssl.SSLCertVerificationError) or "certificate verify failed" in low:
        out = "the site's security certificate isn't valid (expired, self-signed or for another name)"
    elif isinstance(e, ssl.SSLError) or "ssl" in type(e).__name__.lower():
        out = "the secure (HTTPS/TLS) connection failed"
    elif (n := _errno(e)) in OS_REASONS:
        out = OS_REASONS[n]
    elif isinstance(e, ConnectionRefusedError) or "connection refused" in low:
        out = OS_REASONS[errno.ECONNREFUSED]
    elif isinstance(e, ConnectionResetError) or "connection reset" in low:
        out = OS_REASONS[errno.ECONNRESET]
    elif "all connection attempts failed" in low or "connecterror" in low:
        out = "couldn't connect: the device is off, or the address or port is wrong"
    elif "remoteprotocolerror" in low or "server disconnected" in low:
        out = "the device closed the connection without answering"
    elif isinstance(e, PermissionError):
        out = OS_REASONS[errno.EACCES]
    elif isinstance(e, FileNotFoundError):
        out = OS_REASONS[errno.ENOENT]
    elif isinstance(e, KeyError):
        out = f"a required value is missing: {e.args[0]}" if e.args else "a required value is missing"
    elif isinstance(e, TypeError | AttributeError):
        out = "a value has the wrong type (for example text where a number or a list belongs)"
    elif text and isinstance(e, ValueError | RuntimeError | ConnectionError | OSError):
        out = text  # our own messages are written for people already
    else:
        out = f"{GENERIC} ({text})" if text else GENERIC
    return out[:limit]
