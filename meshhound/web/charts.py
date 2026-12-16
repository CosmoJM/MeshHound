"""Tiny server-drawn SVG line charts (no JavaScript, no chart library)."""

from __future__ import annotations

from dataclasses import dataclass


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
