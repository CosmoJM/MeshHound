"""Tiny server-drawn SVG line charts (no JavaScript, no chart library)."""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..core import human_duration
from ..i18n import N_, _


@dataclass
class Spark:
    label: str
    unit: str
    points: str  # SVG polyline points
    lo: float
    hi: float
    last: float
    count: int


def sparkline(
    rows: list[dict], key: str, label: str, unit: str, scale: float = 1.0, w: int = 300, h: int = 56
) -> Spark | None:
    """A line of `key` over time from rows with a `ts`, oldest first. None when there are fewer than two readings."""
    pts = [(r["ts"], r[key] * scale) for r in rows if r.get(key) is not None]
    if len(pts) < 2:
        return None
    t0, t1 = pts[0][0], pts[-1][0]
    vals = [v for _, v in pts]
    lo, hi = min(vals), max(vals)
    span_t, span_v = (t1 - t0) or 1, (hi - lo) or 1
    pad = 4
    xy = (
        f"{(t - t0) / span_t * (w - 2 * pad) + pad:.1f},{h - pad - (v - lo) / span_v * (h - 2 * pad):.1f}"
        for t, v in pts
    )
    return Spark(label, unit, " ".join(xy), round(lo, 2), round(hi, 2), round(vals[-1], 2), len(pts))


# --- response time, uptime bars and incident lanes (T-309) ------------------------------------------------------
# Drawn server-side as SVG in a fixed viewBox stretched to the box (preserveAspectRatio="none"), with colours from
# CSS classes so both colour schemes work. Text (axis labels, times) is HTML next to the SVG, so it never stretches
# and times go through the same `clock` filter as the rest of the UI.

W, H, PAD = 600, 160, 8
MAX_POINTS = 200
# range key -> (label, seconds, uptime bar size in seconds)
RANGES = {
    "24h": (N_("24 hours"), 86400, 3600),
    "7d": (N_("7 days"), 7 * 86400, 6 * 3600),
    "30d": (N_("30 days"), 30 * 86400, 86400),
    "90d": (N_("90 days"), 90 * 86400, 86400),
}


def pick_range(value: str | None, default: str = "24h") -> str:
    return value if value in RANGES else default


@dataclass
class Slot:
    """Checks summed over [t, t + span)."""

    t: float
    span: float
    checks: int
    ok: int
    ms_sum: float = 0.0
    ms_n: int = 0
    mx: float | None = None

    @property
    def ms(self) -> float | None:
        return self.ms_sum / self.ms_n if self.ms_n else None


def hourly_size(seconds: int, points: int = MAX_POINTS) -> int:
    """Whole hours per slot so `seconds` fits in at most `points` slots."""
    return max(1, -(-seconds // 3600 // points)) * 3600


async def raw_slots(db, mid: int, t0: float, size: int) -> list[Slot]:
    """Raw checks since t0, summed per `size` seconds (read through the (monitor_id, ts) index)."""
    rows = await db.all(
        "SELECT CAST((ts - ?) / ? AS INTEGER) b, COUNT(*) n, SUM(ok) ok, COALESCE(SUM(ms), 0) ms_sum, COUNT(ms) ms_n, "
        "MAX(ms) mx FROM results WHERE monitor_id=? AND ts >= ? GROUP BY b ORDER BY b LIMIT ?",
        (t0, size, mid, t0, MAX_POINTS * 2),
    )
    return [Slot(t0 + r["b"] * size, size, r["n"], r["ok"], r["ms_sum"], r["ms_n"], r["mx"]) for r in rows]


async def hourly_slots(db, mid: int, t0: int, size: int, count: int) -> list[Slot]:
    """Hourly summaries since t0 (a whole hour), summed per `size` seconds; mx is the slowest hourly average."""
    rows = await db.all(
        "SELECT (hour - ?) / ? b, SUM(checks) n, SUM(ok) ok, SUM(ms_sum) ms_sum, SUM(ms_n) ms_n, "
        "MAX(ms_sum / NULLIF(ms_n, 0)) mx FROM results_hourly WHERE monitor_id=? AND hour >= ? "
        "GROUP BY b ORDER BY b LIMIT ?",
        (t0, size, mid, t0, count),
    )
    return [Slot(t0 + r["b"] * size, size, r["n"], r["ok"], r["ms_sum"], r["ms_n"], r["mx"]) for r in rows]


async def p95(db, mid: int, t0: float, n: int) -> float | None:
    """95th percentile of the response times of the `n` timed checks since t0."""
    if n < 20:
        return None
    row = await db.one(
        "SELECT ms FROM results WHERE monitor_id=? AND ts >= ? AND ms IS NOT NULL ORDER BY ms LIMIT 1 OFFSET ?",
        (mid, t0, min(n - 1, int(n * 0.95))),
    )
    return row["ms"] if row else None


@dataclass
class Chart:
    lines: list[str]  # polyline points, one per run of slots without a gap
    down: list[tuple[float, float, float]]  # shaded failures: x, width, opacity
    lo: int | None
    hi: int | None
    avg: int | None
    mx: int | None
    checks: int
    failed: int


def response_chart(slots: list[Slot], t0: float, t1: float, gap: float) -> Chart | None:
    """Average ms per slot across [t0, t1]. Slots further apart than `gap` seconds aren't joined; failed checks are
    shaded, darker the larger their share of the slot. None when there are no checks at all."""
    if not slots:
        return None
    span_t = (t1 - t0) or 1

    def sx(t: float) -> float:
        return round(min(max((t - t0) / span_t * W, 0), W), 1)

    down = []
    for s in slots:
        if s.checks and s.ok < s.checks:
            x = sx(s.t)
            down.append((x, round(max(sx(s.t + s.span) - x, 1.5), 1), round(0.3 + 0.7 * (1 - s.ok / s.checks), 2)))
    timed = [s for s in slots if s.ms is not None]
    vals = [s.ms for s in timed]
    lo, hi = (min(vals), max(vals)) if vals else (None, None)

    def sy(v: float) -> float:
        return round(H / 2 if hi == lo else H - PAD - (v - lo) / (hi - lo) * (H - 2 * PAD), 1)

    runs: list[list[Slot]] = []
    for s in timed:
        if runs and s.t - runs[-1][-1].t <= gap:
            runs[-1].append(s)
        else:
            runs.append([s])
    lines = []
    for run in runs:
        if len(run) == 1:  # a lone reading: a short dash across its slot
            s = run[0]
            a, b = sx(s.t), sx(s.t + s.span)
            b = round(max(b, a + 3), 1)
            lines.append(f"{a},{sy(s.ms)} {b},{sy(s.ms)}")
        else:
            lines.append(" ".join(f"{sx(s.t + s.span / 2)},{sy(s.ms)}" for s in run))
    checks = sum(s.checks for s in slots)
    n = sum(s.ms_n for s in slots)
    mxs = [s.mx for s in slots if s.mx is not None]
    return Chart(
        lines,
        down,
        None if lo is None else round(lo),
        None if hi is None else round(hi),
        round(sum(s.ms_sum for s in slots) / n) if n else None,
        round(max(mxs)) if mxs else None,
        checks,
        checks - sum(s.ok for s in slots),
    )


def bar_class(checks: int, ok: int) -> str:
    """Uptime bar colour: all up, some down (at least half up), mostly down, or no checks."""
    if not checks:
        return "none"
    if ok >= checks:
        return "up"
    return "some" if ok * 2 >= checks else "most"


def _when(t: float, span: float) -> str:
    """'from to to' in UTC for a tooltip; app.js rewrites it in the viewer's zone."""

    def f(x: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(x))

    return _("%(start)s to %(end)s UTC", start=f(t), end=f(t + span))


def uptime_bars(slots: list[Slot], t0: int, size: int, count: int) -> list[dict]:
    """One bar per `size` seconds from t0, oldest first: x (in a viewBox count * 10 wide), class and tooltip."""
    by_t = {int(s.t): s for s in slots}
    bars = []
    for i in range(count):
        t = t0 + i * size
        s = by_t.get(t)
        checks, ok = (s.checks, s.ok) if s else (0, 0)
        pct = f"{round(ok * 100 / checks, 2):g}" if checks else ""
        note = ": " + (_("%(pct)s%% up (%(n)s checks)", pct=pct, n=checks) if checks else _("no checks"))
        bars.append(
            {
                "x": i * 10 + 1,
                "cls": bar_class(checks, ok),
                "ts": t,
                "span": size,
                "note": note,
                "title": _when(t, size) + note,
            }
        )
    return bars


def swimlanes(incidents: list[dict], t0: float, t1: float) -> list[dict]:
    """One lane per monitor that was down in [t0, t1], by name: its downtime as segments across a viewBox W wide."""
    lanes: dict[int, dict] = {}
    span_t = (t1 - t0) or 1
    for i in incidents:
        a, b = max(i["started"], t0), min(i["ended"] or t1, t1)
        if b < a:
            continue
        lane = lanes.setdefault(i["monitor_id"], {"id": i["monitor_id"], "name": i["name"], "segs": [], "down": 0.0})
        note = ": " + _("down %(duration)s", duration=human_duration((i["ended"] or t1) - i["started"]))
        note += f", {i['cause']}" if i["cause"] else ""
        lane["segs"].append(
            {
                "x": round((a - t0) / span_t * W, 1),
                "w": max(round((b - a) / span_t * W, 1), 1.5),
                "ts": int(i["started"]),
                "span": int((i["ended"] or t1) - i["started"]),
                "note": note,
                "title": _when(i["started"], (i["ended"] or t1) - i["started"]) + note,
            }
        )
        lane["down"] += b - a
    return sorted(lanes.values(), key=lambda lane: lane["name"].lower())
