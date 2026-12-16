"""T-211: pages show times in the browser's zone; quiet hours and alert text use a configured zone."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from meshhound import tz
from meshhound.core import in_quiet_hours, outage_text
from meshhound.monitors import Result
from meshhound.web.app import clock, create_app
from tests.test_core import add_monitor, add_target, hub, mon  # noqa: F401  (fixture)
from tests.test_web import csrf, setup_admin

NY = ZoneInfo("America/New_York")
UTC = dt.UTC


def utc(*args):
    return dt.datetime(*args, tzinfo=UTC)


# --- pages -----------------------------------------------------------------------------------------


def test_clock_sends_epoch_and_utc_fallback():
    ts = utc(2026, 3, 8, 7, 0, 5).timestamp()
    out = str(clock(ts))
    assert out == f'<time datetime="2026-03-08T07:00:05Z" data-ts="{int(ts)}">2026-03-08 07:00:05 UTC</time>'
    assert clock(None) == "" and clock(0) == ""


def test_pages_render_time_elements(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        page = c.get("/events").text
        assert '<time datetime="' in page and 'data-ts="' in page and " UTC</time>" in page


def test_app_js_formats_times_locally():
    from pathlib import Path

    js = (Path(__file__).parents[1] / "meshhound/web/static/app.js").read_text()
    assert 'querySelectorAll("time[data-ts]")' in js
    assert "toLocaleTimeString" not in js  # chat uses the same local format as the tables


# --- quiet hours across DST --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "when, spec, quiet",
    [
        # spring forward, 2026-03-08: 02:00 EST jumps to 03:00 EDT (07:00Z)
        (utc(2026, 3, 8, 3, 30), "22:00-07:00", True),  # 22:30 EST the night before
        (utc(2026, 3, 8, 10, 30), "22:00-07:00", True),  # 06:30 EDT
        (utc(2026, 3, 8, 11, 0), "22:00-07:00", False),  # 07:00 EDT: the window ends on the local clock
        (utc(2026, 3, 8, 11, 30), "22:00-07:00", False),  # would be 06:30 on a fixed EST offset
        (utc(2026, 3, 8, 6, 45), "01:30-02:30", True),  # 01:45 EST
        (utc(2026, 3, 8, 7, 0), "01:30-02:30", False),  # 03:00 EDT: 02:00-03:00 never happens
        # fall back, 2026-11-01: 02:00 EDT goes back to 01:00 EST (06:00Z), so 01:xx happens twice
        (utc(2026, 11, 1, 5, 30), "01:00-02:00", True),  # 01:30 EDT
        (utc(2026, 11, 1, 6, 30), "01:00-02:00", True),  # 01:30 EST, the second time round
        (utc(2026, 11, 1, 7, 0), "01:00-02:00", False),  # 02:00 EST
        (utc(2026, 11, 1, 11, 30), "22:00-07:00", True),  # 06:30 EST
        (utc(2026, 11, 1, 12, 0), "22:00-07:00", False),  # 07:00 EST
    ],
)
def test_quiet_hours_follow_the_local_clock_across_dst(when, spec, quiet):
    assert in_quiet_hours(spec, when, tz=NY) is quiet


def test_quiet_hours_other_zone_and_defaults():
    london = ZoneInfo("Europe/London")  # BST starts 2026-03-29 01:00Z
    assert in_quiet_hours("00:00-01:00", utc(2026, 3, 29, 0, 30), tz=london)
    assert not in_quiet_hours("00:00-01:00", utc(2026, 3, 29, 1, 0), tz=london)  # 02:00 BST
    # no zone and a naive time: the server's wall clock, as before
    assert in_quiet_hours("22:00-07:00", dt.datetime(2026, 1, 1, 23))
    # no time given: works without raising
    assert isinstance(in_quiet_hours("22:00-07:00", tz=NY), bool)


async def test_hub_uses_the_configured_zone(hub):  # noqa: F811
    db = hub.db
    await add_target(db)
    far = ZoneInfo("Pacific/Kiritimati")  # UTC+14: its wall clock is 13-14 hours off London's
    now = dt.datetime.now(far)
    spec = f"{(now - dt.timedelta(hours=1)):%H:%M}-{(now + dt.timedelta(hours=1)):%H:%M}"
    await db.set_setting("quiet_hours", spec)

    async def flap(zone):
        await db.execute("DELETE FROM outbox")
        await db.set_setting("time_zone", zone)
        a = await add_monitor(db, "Normal")
        await hub.record(await mon(db, a), Result(True))  # pending to up: no alert
        await hub.record(await mon(db, a), Result(False, None, "x"))
        await hub.flush_alerts()
        return [r["body"] for r in await db.all("SELECT body FROM outbox")]

    assert await flap("Pacific/Kiritimati") == []  # quiet there: a normal alert is held back
    assert await flap("Europe/London") == ["MH DOWN: Normal"]


# --- alert text ------------------------------------------------------------------------------------


def test_outage_text_uses_the_zone():
    start, end = utc(2026, 11, 1, 5, 30).timestamp(), utc(2026, 11, 1, 6, 45).timestamp()
    assert "from 01:30 to 01:45." in outage_text(start, end, [], tz=NY)[1]  # EDT, then EST
    assert "from 06:30 to 07:45." in outage_text(start, end, [], tz=ZoneInfo("Europe/Berlin"))[1]


# --- helpers ---------------------------------------------------------------------------------------


def test_zone_helpers(monkeypatch):
    assert tz.get_zone("") is None and tz.get_zone("Not/AZone") is None and tz.get_zone("../etc") is None
    assert tz.valid_zone("America/New_York") and not tz.valid_zone("EST5EDT-ish")
    summer = utc(2026, 7, 1, 12).timestamp()
    assert tz.describe("America/New_York", summer) == "America/New_York (UTC-04:00, EDT)"
    assert tz.describe("Asia/Kolkata", summer) == "Asia/Kolkata (UTC+05:30, IST)"
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert tz.server_zone_name() == "Asia/Tokyo"
    assert tz.describe("").startswith("Asia/Tokyo (")
    monkeypatch.setenv("TZ", "Nowhere/Special")
    assert tz.server_zone_name() != "Nowhere/Special"
    names = tz.zone_names()
    assert "America/New_York" in names and not any(n.startswith("Etc/") for n in names)


# --- settings ----------------------------------------------------------------------------------------


def test_time_zone_setting_is_validated_and_shown(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        page = c.get("/alerts").text
        assert 'name="time_zone"' in page and '<option value="America/Chicago">' in page
        form = {"csrf": csrf(page), "batch_seconds": "20", "mesh_budget_per_hour": "10", "mesh_max_bytes": "130"}
        r = c.post("/alerts/settings", data={**form, "time_zone": "Mars/Olympus"})
        assert "Unknown time zone" in r.text
        assert 'name="time_zone" value=""' in c.get("/alerts").text
        r = c.post("/alerts/settings", data={**form, "time_zone": "America/Chicago", "quiet_hours": "22:00-07:00"})
        assert "Alert settings saved." in r.text
        assert 'value="America/Chicago"' in c.get("/alerts").text
        settings = c.get("/settings").text
        assert "Server time zone:" in settings and "America/Chicago (UTC-0" in settings
        export = c.get("/settings/export").text
        assert "time_zone: America/Chicago" in export
