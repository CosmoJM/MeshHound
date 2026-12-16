"""Maintenance windows: times when a monitor's changes are not alerted (T-302).

A window is either one-off (`starts` and `ends`, epoch seconds) or weekly (`days` such as "mon,thu" with
`start_time` and `end_time` as "HH:MM" in the alert time zone; an end before the start runs past midnight, and
belongs to the day it starts on). It covers one monitor, every monitor with a tag, or every monitor.
"""

from __future__ import annotations

import datetime as dt
import re

from .i18n import N_, _

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES = (N_("Mon"), N_("Tue"), N_("Wed"), N_("Thu"), N_("Fri"), N_("Sat"), N_("Sun"))  # translated where shown
HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def parse_hhmm(s: str) -> int:
    """Minutes after midnight for "HH:MM"; ValueError otherwise."""
    if not HHMM.fullmatch(s or ""):
        raise ValueError("Times are written as HH:MM, for example 02:00")
    return int(s[:2]) * 60 + int(s[3:])


def days_of(w: dict) -> list[int]:
    return [DAYS.index(d) for d in (w.get("days") or "").split(",") if d in DAYS]


def is_active(w: dict, now: float, tz: dt.tzinfo | None = None) -> bool:
    if w.get("starts") is not None:
        return w["starts"] <= now < (w.get("ends") or 0)
    days = days_of(w)
    if not days:
        return False
    start, end = parse_hhmm(w["start_time"]), parse_hhmm(w["end_time"])
    local = dt.datetime.fromtimestamp(now, tz)
    minute = local.hour * 60 + local.minute
    if start < end:
        return local.weekday() in days and start <= minute < end
    if start == end:  # a whole day
        return local.weekday() in days
    # past midnight: tonight's part belongs to today, the early-morning part to yesterday
    return (local.weekday() in days and minute >= start) or ((local.weekday() - 1) % 7 in days and minute < end)


def covers(w: dict, monitor: dict) -> bool:
    if w.get("monitor_id"):
        return w["monitor_id"] == monitor["id"]
    if w.get("tag"):
        return w["tag"].lower() in {t.strip().lower() for t in (monitor.get("tags") or "").split(",") if t.strip()}
    return True


def is_over(w: dict, now: float) -> bool:
    """A one-off window that has ended (weekly ones never are)."""
    return w.get("starts") is not None and (w.get("ends") or 0) <= now


def describe(w: dict) -> str:
    """When the window is, in words, for lists; one-off times are shown by the page in the viewer's zone."""
    if w.get("starts") is not None:
        return _("once")
    days = days_of(w)
    if len(days) == 7:
        when = _("every day")
    elif days == [0, 1, 2, 3, 4]:
        when = _("weekdays")
    else:
        when = ", ".join(_(DAY_NAMES[d]) for d in days)
    if parse_hhmm(w["end_time"]) <= parse_hhmm(w["start_time"]):
        return _("%(days)s, %(start)s to %(end)s next day", days=when, start=w["start_time"], end=w["end_time"])
    return _("%(days)s, %(start)s to %(end)s", days=when, start=w["start_time"], end=w["end_time"])
