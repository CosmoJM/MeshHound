"""Checks, once before the first connect, that the installed meshcore library is one MeshHound can drive.

Two kinds of trouble:

* a version outside the tested range: it may well work, so one warning in the log and on the Radio page;
* a class, command or event type MeshHound uses is gone (the library's API changed): the radio can't work, so the
  Radio page and the event log say what is missing and how to fix it, instead of a traceback on every retry.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from importlib import metadata

log = logging.getLogger("meshhound.radio")

TESTED_MIN = (2, 3, 25)  # oldest meshcore release the test suite has run against
TESTED_BELOW = (2, 4)  # first release line not yet tested; keep in step with pyproject.toml
TESTED_TEXT = "2.3.25 to 2.3.x"
INSTALL_HINT = 'pip install "meshcore>=2.3.25,<2.4"'

# what RadioManager uses: module-level names, CommandHandler methods, MeshCore methods, EventType members
NEEDED_NAMES = ("MeshCore", "EventType", "TCPConnection", "SerialConnection", "BLEConnection")
NEEDED_COMMANDS = (
    "get_bat",
    "get_contacts",
    "send_device_query",
    "get_channel",
    "set_channel",
    "send_chan_msg",
    "send_msg_with_retry",
    "send_login",
    "req_status_sync",
    "req_telemetry_sync",
    "req_neighbours_sync",
    "send_advert",
    "set_name",
    "set_tx_power",
    "set_coords",
    "set_manual_add_contacts",
    "add_contact",
    "remove_contact",
    "reset_path",
    "send_path_discovery_sync",
    "send_trace",
    "get_time",
    "set_time",
    "get_stats_core",
    "get_stats_radio",
    "get_stats_packets",
)
NEEDED_METHODS = ("connect", "disconnect", "subscribe", "start_auto_message_fetching", "pop_pending_contact")
NEEDED_EVENTS = (
    "DISCONNECTED",
    "CHANNEL_MSG_RECV",
    "CONTACT_MSG_RECV",
    "ADVERTISEMENT",
    "NEW_CONTACT",
    "PATH_UPDATE",
    "RX_LOG_DATA",
    "ERROR",
    "LOGIN_SUCCESS",
    "LOGIN_FAILED",
    "TRACE_DATA",
)


@dataclass
class Report:
    version: str | None = None
    warning: str = ""  # version outside the tested range; may still work
    missing: list[str] = field(default_factory=list)  # names MeshHound needs that the library doesn't have

    @property
    def ok(self) -> bool:
        return not self.missing

    def error(self) -> str:
        """One plain-English line for the Radio page and the event log, or "" when nothing is missing."""
        if not self.missing:
            return ""
        what = ", ".join(self.missing[:6]) + (" and more" if len(self.missing) > 6 else "")
        ver = f"meshcore {self.version}" if self.version else "The meshcore library"
        return (
            f"{ver} lacks what MeshHound needs to talk to the radio ({what}). Install a tested version: {INSTALL_HINT}"
        )


def parse_version(v: str) -> tuple[int, ...]:
    """'2.3.9.1' -> (2, 3, 9, 1); stops at the first part that isn't a plain number ('3.0.0rc1' -> (3, 0))."""
    out = []
    for part in (v or "").split("."):
        if not part.isdigit():
            break
        out.append(int(part))
    return tuple(out)


def version_warning(version: str | None) -> str:
    if not version:
        return ""
    v = parse_version(version)
    if not v:
        return ""
    if v >= TESTED_BELOW:
        side = "newer than"
    elif v < TESTED_MIN:
        side = "older than"
    else:
        return ""
    return (
        f"meshcore {version} is {side} the versions MeshHound is tested with ({TESTED_TEXT}). "
        f"If the radio misbehaves, install a tested version: {INSTALL_HINT}"
    )


def check(mod=None, version: str | None = None) -> Report:
    """Look at the installed (or given) meshcore module. Never raises."""
    if mod is None:
        try:
            import meshcore as mod
        except Exception as e:
            return Report(missing=[f"the meshcore library itself ({type(e).__name__})"])
    if version is None:
        try:
            version = metadata.version("meshcore")
        except metadata.PackageNotFoundError:
            version = getattr(mod, "__version__", None)
    rep = Report(version=version, warning=version_warning(version))
    rep.missing = [n for n in NEEDED_NAMES if not hasattr(mod, n)]
    mc_cls = getattr(mod, "MeshCore", None)
    if mc_cls is not None:
        rep.missing += [f"MeshCore.{n}" for n in NEEDED_METHODS if not callable(getattr(mc_cls, n, None))]
    handler = getattr(getattr(mod, "commands", None), "CommandHandler", None)
    if handler is None:
        rep.missing.append("commands.CommandHandler")
    else:
        rep.missing += [f"commands.{n}" for n in NEEDED_COMMANDS if not callable(getattr(handler, n, None))]
    events = getattr(mod, "EventType", None)
    if events is not None:
        rep.missing += [f"EventType.{n}" for n in NEEDED_EVENTS if not hasattr(events, n)]
    return rep


_logged: set[str] = set()


def check_and_log(mod=None) -> Report:
    """check(), logging a version warning or missing names once per process."""
    rep = check(mod)
    for line, level in ((rep.warning, logging.WARNING), (rep.error(), logging.ERROR)):
        if line and line not in _logged:
            _logged.add(line)
            log.log(level, "%s", line)
    return rep
