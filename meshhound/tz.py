"""Time zones: which zone the server runs in, and the one quiet hours and alert text use.

The `time_zone` setting holds an IANA name like "America/New_York". Empty means "whatever the
operating system says", which is the server's local time. Pages don't use either: the browser
shows every time in the viewer's own zone.
"""

from __future__ import annotations

import datetime as dt
import functools
import os
import zoneinfo


def get_zone(name: str) -> zoneinfo.ZoneInfo | None:
    """The zone for an IANA name, or None (server local time) for "" or a name this system lacks."""
    if not name:
        return None
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return None


def valid_zone(name: str) -> bool:
    return get_zone(name) is not None


def server_zone_name() -> str:
    """Best guess at the IANA name of the server's own zone, or "" if it can't be told."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if tz and valid_zone(tz):
        return tz
    try:
        with open("/etc/timezone", encoding="utf-8") as f:
            name = f.read().strip()
        if valid_zone(name):
            return name
    except OSError:
        pass
    path = os.path.realpath("/etc/localtime")
    if "zoneinfo/" in path:
        name = path.split("zoneinfo/", 1)[1]
        if valid_zone(name):
            return name
    return ""


def describe(name: str, now: float | None = None) -> str:
    """ "America/New_York (UTC-05:00, EST)" for a zone; the server's local zone when name is ""."""
    zone = get_zone(name)
    ts = dt.datetime.now().timestamp() if now is None else now
    when = dt.datetime.fromtimestamp(ts, zone) if zone else dt.datetime.fromtimestamp(ts).astimezone()
    off = when.strftime("%z")
    off = f"UTC{off[:3]}:{off[3:]}" if off else "UTC"
    abbr = when.tzname() or ""
    if abbr and abbr[0] not in "+-" and not abbr.startswith("UTC"):
        off += f", {abbr}"
    label = name if zone else (server_zone_name() or "server local time")
    return f"{label} ({off})"


@functools.cache
def zone_names() -> list[str]:
    """Every zone this system knows, for the settings form's suggestions."""
    try:
        return sorted(
            n for n in zoneinfo.available_timezones() if "/" in n and not n.startswith(("Etc/", "posix/", "right/"))
        )
    except Exception:  # an odd tz database layout shouldn't break the page
        return []
