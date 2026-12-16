"""T-309: response time chart, uptime bars and the incident timeline."""

import time

import pytest
from fastapi.testclient import TestClient

from meshhound import db as dbmod
from meshhound.db import DB
from meshhound.web import charts
from meshhound.web.app import create_app
from meshhound.web.charts import Slot, bar_class, response_chart, swimlanes, uptime_bars
from tests.test_web import setup_admin

H = 3600


def slot(t, ms=None, checks=1, ok=1, span=60):
    return Slot(t, span, checks, ok, ms or 0.0, 1 if ms is not None else 0, ms)


# --- the SVG helpers -----------------------------------------------------------------------------------


def test_no_checks_is_no_chart():
    assert response_chart([], 0, 600, gap=150) is None


def test_a_single_point_is_a_short_dash():
    c = response_chart([slot(300, 42)], 0, 600, gap=150)
    assert c.lines == ["300.0,80.0 360.0,80.0"]  # across its slot, mid-height
    assert response_chart([slot(300, 42, span=1)], 0, 600, gap=150).lines == ["300.0,80.0 303.0,80.0"]  # never 0 wide
    assert (c.lo, c.hi, c.avg, c.mx, c.checks, c.failed) == (42, 42, 42, 42, 1, 0)
    assert c.down == []


def test_gaps_split_the_line_and_failures_are_shaded():
    slots = [slot(0, 10), slot(60, 20), slot(120, 30), slot(400, 20), slot(460, None, ok=0)]
    c = response_chart(slots, 0, 600, gap=150)
    assert len(c.lines) == 2  # 120 -> 400 is a gap; the failed check has no time to plot
    assert c.lines[0].split()[0] == "30.0,152.0" and c.lines[0].split()[-1] == "150.0,8.0"
    assert c.down == [(460.0, 60.0, 1.0)]
    assert (c.lo, c.hi, c.avg, c.checks, c.failed) == (10, 30, 20, 5, 1)


def test_partly_failed_slot_is_shaded_lighter_and_clipped_to_the_range():
    c = response_chart([Slot(500, 200, 10, 9, 100.0, 10, 12.0)], 0, 600, gap=1000)
    (x, w, opacity) = c.down[0]
    assert (x, w) == (500.0, 100.0) and opacity == 0.37


def test_only_failures_draws_shading_without_a_line():
    c = response_chart([slot(0, None, ok=0), slot(60, None, ok=0)], 0, 600, gap=150)
    assert c.lines == [] and len(c.down) == 2 and c.lo is None and c.avg is None


def test_ranges_fit_in_about_200_points():
    assert charts.hourly_size(7 * 86400) == H
    assert charts.hourly_size(30 * 86400) == 4 * H
    for _, span, _ in charts.RANGES.values():
        assert span / (charts.hourly_size(span) if span > 86400 else span // charts.MAX_POINTS) <= 200
    assert (
        charts.pick_range("30d") == "30d" and charts.pick_range("1y") == "24h" and charts.pick_range(None, "7d") == "7d"
    )


def test_bar_colours():
    assert bar_class(0, 0) == "none"
    assert bar_class(60, 60) == "up"
    assert bar_class(60, 59) == "some" and bar_class(60, 30) == "some"
    assert bar_class(60, 29) == "most" and bar_class(60, 0) == "most"


def test_uptime_bars_have_a_tooltip_each():
    t0 = 1_800_000_000 // 86400 * 86400
    bars = uptime_bars([Slot(t0 + H, H, 60, 57)], t0, H, 3)
    assert [b["cls"] for b in bars] == ["none", "some", "none"]
    assert [b["x"] for b in bars] == [1, 11, 21]
    assert bars[1]["note"] == ": 95% up (60 checks)" and bars[0]["note"] == ": no checks"
    assert bars[1]["title"].endswith(" 01:00 to 2027-01-15 02:00 UTC: 95% up (60 checks)")


def test_swimlanes_clip_to_the_range_and_show_ongoing_outages():
    inc = [
        {"monitor_id": 2, "name": "router", "started": -100, "ended": 60, "cause": "timeout"},
        {"monitor_id": 1, "name": "NAS", "started": 300, "ended": None, "cause": ""},
        {"monitor_id": 2, "name": "router", "started": 500, "ended": 530, "cause": None},
    ]
    lanes = swimlanes(inc, 0, 600)
    assert [lane["name"] for lane in lanes] == ["NAS", "router"]
    nas, router = lanes
    assert (nas["segs"][0]["x"], nas["segs"][0]["w"], nas["down"]) == (300.0, 300.0, 300)
    assert [(s["x"], s["w"]) for s in router["segs"]] == [(0.0, 60.0), (500.0, 30.0)]
    assert router["segs"][0]["note"] == ": down 2m, timeout" and router["down"] == 90


# --- the queries -------------------------------------------------------------------------------------------


@pytest.fixture
async def db(tmp_path):
    d = DB(str(tmp_path / "c.db"))
    await d.open()
    try:
        await d.execute("INSERT INTO monitors(name, type, config, created) VALUES('NAS', 'push', '{}', 0)")
        yield d
    finally:
        await d.close()


async def test_hourly_rows_are_bucketed(db):
    t0 = 1_800_000_000 // H * H
    for h in range(10):
        await db.execute(
            "INSERT INTO results_hourly(monitor_id, hour, checks, ok, ms_sum, ms_n) VALUES(1, ?, 60, ?, ?, 60)",
            (t0 + h * H, 60 - (h == 5), 60.0 * (h + 1)),
        )
    slots = await charts.hourly_slots(db, 1, t0, 4 * H, 50)
    assert [(s.t - t0, s.checks, s.ok) for s in slots] == [(0, 240, 240), (4 * H, 240, 239), (8 * H, 120, 120)]
    assert slots[0].ms == 2.5 and slots[0].mx == 4 and slots[2].mx == 10


async def test_raw_checks_are_bucketed_with_a_p95(db):
    t0 = 1_800_000_000.0
    for i in range(40):
        await db.execute(
            "INSERT INTO results(monitor_id, ts, ok, ms) VALUES(1, ?, ?, ?)", (t0 + i * 30, int(i != 3), i + 1.0)
        )
    slots = await charts.raw_slots(db, 1, t0, 600)
    assert [(s.checks, s.ok, s.mx) for s in slots] == [(20, 19, 20), (20, 20, 40)]
    assert await charts.p95(db, 1, t0, 40) == 39
    assert await charts.p95(db, 1, t0, 5) is None  # too few to say


async def test_upgrade_from_v0_1_1_adds_the_incident_indexes(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        names = {r["name"] for r in await new.all("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"incidents_started", "incidents_ended"} <= names
    finally:
        await new.close()


# --- the pages ---------------------------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path), start_hub=False)
    with TestClient(app) as c:
        setup_admin(c)
        yield c


def sql(c, q, params=()):
    return c.portal.call(c.app.state.db.execute, q, params)


def test_monitor_page_empty_state_and_every_range(web):
    mid = sql(web, "INSERT INTO monitors(name, type, config, created) VALUES('NAS', 'push', '{}', 0)")
    page = web.get(f"/monitors/{mid}").text
    assert "No checks in the last 24 hours yet" in page and "<polyline" not in page
    assert page.count('class="u-none"') == 24 + 1  # bars + legend
    now = time.time()
    for i in range(30):
        sql(
            web,
            "INSERT INTO results(monitor_id, ts, ok, ms) VALUES(?, ?, ?, ?)",
            (mid, now - i * 60, int(i != 4), 20 + i),
        )
        sql(
            web,
            "INSERT INTO results_hourly VALUES(?, ?, 60, ?, 1200, 60)",
            (mid, int(now // H - i) * H, 60 - (i == 2) * 40),
        )
    sql(
        web,
        "INSERT INTO incidents(monitor_id, started, ended, cause) VALUES(?, ?, ?, 'timeout')",
        (mid, now - 300, now - 200),
    )
    page = web.get(f"/monitors/{mid}").text
    assert page.count("<polyline") == 1 and 'class="dn"' in page and "95% under" in page
    assert 'aria-labelledby="rt-title rt-desc"' in page and "1 of 30 checks failed" in page
    assert 'aria-current="page">24h<' in page
    for rng, bars in (("7d", 28), ("30d", 30), ("90d", 90)):
        page = web.get(f"/monitors/{mid}?range={rng}").text
        assert page.count('<rect class="u-') == bars, rng
        assert "Slowest hour" in page and "95% under" not in page and 'class="u-most"' in page
    assert 'aria-current="page">24h<' in web.get(f"/monitors/{mid}?range=bogus").text


def test_incident_timeline(web):
    assert "No incidents in the last 7 days" in web.get("/incidents").text
    now = time.time()
    a = sql(web, "INSERT INTO monitors(name, type, config, created) VALUES('router', 'push', '{}', 0)")
    b = sql(web, "INSERT INTO monitors(name, type, config, created) VALUES('nas.local', 'push', '{}', 0)")
    sql(
        web,
        "INSERT INTO incidents(monitor_id, started, ended, cause) VALUES(?, ?, ?, 'timeout')",
        (a, now - 7200, now - 3600),
    )
    sql(
        web,
        "INSERT INTO incidents(monitor_id, started, cause, acked, acked_by) VALUES(?, ?, 'refused', ?, 'admin')",
        (b, now - 60, now),
    )
    sql(
        web,
        "INSERT INTO incidents(monitor_id, started, ended, cause) VALUES(?, ?, ?, 'old')",
        (a, now - 9 * 86400, now - 8 * 86400),
    )
    page = web.get("/incidents").text
    assert 'class="on">Incidents<' in page
    assert page.count('<div class="lane"><a') == 2 and page.index("nas.local") < page.index("timeout")  # newest first
    assert "ongoing" in page and ">admin<" in page and "old" not in page
    assert "old" in web.get("/incidents?range=30d").text
    assert "No incidents in the last 24 hours" not in web.get("/incidents?range=24h").text


def test_pages_stay_fast_with_90_days_of_history(web):
    """50 monitors x 90 days of hourly rows: a Pi Zero should still render these well under a second."""
    db = web.app.state.db
    hour = int(time.time() // H) * H

    async def fill():
        await db.conn.executemany(
            "INSERT INTO monitors(id, name, type, config, created) VALUES(?, ?, 'push', '{}', 0)",
            [(m, f"host{m}.example.com") for m in range(1, 51)],
        )
        await db.conn.executemany(
            "INSERT INTO results_hourly VALUES(?, ?, 60, ?, 1800, 60)",
            [(m, hour - h * H, 60 - (h % 97 == 0)) for m in range(1, 51) for h in range(90 * 24)],
        )
        await db.conn.executemany(
            "INSERT INTO incidents(monitor_id, started, ended, cause) VALUES(?, ?, ?, 'timeout')",
            [(m, hour - h * H, hour - h * H + 600) for m in range(1, 51) for h in range(0, 90 * 24, 97)],
        )
        await db.conn.commit()

    web.portal.call(fill)
    for path in ("/incidents?range=90d", "/monitors/7?range=90d", "/monitors/7?range=30d", "/monitors/7"):
        start = time.perf_counter()
        r = web.get(path)
        assert r.status_code == 200
        assert time.perf_counter() - start < 2, path
