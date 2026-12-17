"""T-301b: the repeater health monitor: thresholds, login, history, charts and the budget-friendly schedule."""

import json
import time

import pytest

from meshhound import db as dbmod
from meshhound.core import Hub
from meshhound.db import DB
from meshhound.monitors import Ctx, airtime_pct, check_mesh_repeater, clean_config
from meshhound.web.charts import sparkline
from tests.fakeradio import ADV_REPEATER, FakeCompanion, fake_key, lpp_voltage
from tests.test_radio import FAST_BACKOFF, until
from tests.test_web import client, csrf, setup_admin  # noqa: F401

KEY = "ab" * 32
GOOD = {"bat": 4100, "noise_floor": -112, "tx_queue_len": 0, "uptime": 86400, "airtime": 864, "last_snr": 7.5}


def cfg(**over):
    c = clean_config("mesh_repeater", {"node": KEY[:12]})
    c.update(over)
    return c


def ctx(answer=GOOD, why="ok", last=None, telemetry=None, heard=None):
    calls = []

    async def node_status(pk, password, tele):
        calls.append((pk, password, tele))
        return (dict(answer) if answer else None), telemetry, why

    c = Ctx(
        radio_contacts=lambda: {KEY: {"adv_name": "Hill"}},
        listening_since=time.time() - 3600,
        node_status=node_status,
        last_stats=last,
        mesh_node=lambda pk: {"last_heard": heard} if heard else None,
    )
    c.calls = calls
    return c


async def test_healthy_repeater():
    c = ctx()
    res = await check_mesh_repeater(cfg(password="pw"), 10, c)
    assert res.ok and res.msg == "4.10 V, noise -112 dBm, airtime 1.0%, up 1 d"
    assert c.calls == [(KEY, "pw", False)]
    assert c.stats["battery_mv"] == 4100 and c.stats["airtime_pct"] == 1.0 and c.stats["last_snr"] == 7.5


async def test_each_limit():
    c = ctx(answer={**GOOD, "bat": 3400, "noise_floor": -90, "tx_queue_len": 9, "uptime": 600, "airtime": 300})
    res = await check_mesh_repeater(
        cfg(max_noise_floor=-100, max_airtime_pct=20, max_tx_queue=5, reboot_minutes=60), 10, c
    )
    assert not res.ok
    assert (
        res.msg == "battery 3.40 V, noise floor -90 dBm, airtime 50.0%, 9 packets waiting to send, restarted 10 min ago"
    )
    assert c.stats is not None  # a reading that breaks a limit is still kept for the history


async def test_limits_can_be_turned_off():
    c = ctx(answer={**GOOD, "bat": 3000, "uptime": 60})
    res = await check_mesh_repeater(cfg(min_battery_mv=0, reboot_minutes=0), 10, c)
    assert res.ok


async def test_no_answer_says_when_it_was_last_heard():
    res = await check_mesh_repeater(cfg(), 10, ctx(answer=None, why="no answer", heard=time.time() - 600))
    assert not res.ok and res.msg == "no answer; last heard 10 min ago"
    res = await check_mesh_repeater(cfg(), 10, ctx(answer=None, why="login: wrong password"))
    assert res.msg == "login: wrong password"


async def test_unknown_node_and_radio_off():
    c = ctx()
    c.radio_contacts = lambda: {KEY: {"adv_name": "Other"}}
    assert (await check_mesh_repeater(cfg(node="Hill"), 10, c)).msg == "that node isn't saved on the radio"
    assert (await check_mesh_repeater(cfg(), 10, Ctx())).msg == "the radio isn't connected"


def test_airtime_share_since_the_last_reading():
    assert airtime_pct({"uptime": 1000, "airtime": 50}, None) == 5.0
    last = {"uptime": 1000, "airtime": 50}
    assert airtime_pct({"uptime": 2000, "airtime": 250}, last) == 20.0
    assert airtime_pct({"uptime": 100, "airtime": 10}, last) == 10.0  # restarted: since it started
    assert airtime_pct({"uptime": 0, "airtime": 0}, None) is None


def test_sparkline():
    rows = [{"ts": 0, "v": 3900}, {"ts": 50, "v": None}, {"ts": 100, "v": 4100}]
    s = sparkline(rows, "v", "Battery", "V", scale=0.001)
    assert s.points == "4.0,52.0 296.0,4.0" and (s.lo, s.hi, s.last, s.count) == (3.9, 4.1, 4.1, 2)
    assert sparkline(rows[:1], "v", "Battery", "V") is None
    flat = sparkline([{"ts": 1, "v": 5}, {"ts": 1, "v": 5}], "v", "x", "")
    assert flat.points == "4.0,52.0 4.0,52.0"


# --- against the fake radio ----------------------------------------------------------------------------------


@pytest.fixture
async def fake():
    f = FakeCompanion(name="Test Base")
    f.add_contact("Hill Repeater", type=ADV_REPEATER, password="password")
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def hub(fake, tmp_path):
    db = DB(str(tmp_path / "health.db"))
    await db.open()
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    h = Hub(db, str(tmp_path))
    h.radio.BACKOFF = FAST_BACKOFF
    await h.start()
    await until(lambda: h.radio.connected)
    yield h
    await h.stop()
    await db.close()


async def add_repeater(hub, password="password", **over):
    config = cfg(node=fake_key("Hill Repeater")[:12], password=hub.db.vault.seal(password) if password else "", **over)
    mid = await hub.db.execute(
        "INSERT INTO monitors(name, type, config, interval, retries, timeout, paused, created) VALUES(?,?,?,?,?,?,?,?)",
        ("Hill health", "mesh_repeater", json.dumps(config), 900, 0, 30, 1, time.time()),
    )
    return await hub.db.one("SELECT * FROM monitors WHERE id=?", (mid,))


async def test_logs_in_reads_and_keeps_the_history(hub, fake):
    m = await add_repeater(hub)
    res = await hub.run_check(m)
    assert res.ok, res.msg
    assert [p for _, p in fake.logins] == ["password"]
    fake.contacts[key(fake)].status = {"airtime": 1500, "uptime": 90000}
    assert (await hub.run_check(m)).ok
    assert len(fake.logins) == 1  # still logged in: no second login
    rows = await hub.db.all("SELECT * FROM node_stats WHERE monitor_id=? ORDER BY ts", (m["id"],))
    assert [r["uptime"] for r in rows] == [86400, 90000]
    assert rows[1]["airtime_pct"] == 25.0 and rows[1]["battery_mv"] == 4050


async def test_logs_in_again_after_the_repeater_restarts(hub, fake):
    m = await add_repeater(hub)
    assert (await hub.run_check(m)).ok
    fake.logged_in.clear()  # the repeater restarted and forgot the login
    fake.contacts[key(fake)].status = {"uptime": 120}
    res = await hub.run_check(m)
    assert not res.ok and res.msg == "restarted 2 min ago"
    assert len(fake.logins) == 2


async def test_wrong_password(hub, fake):
    res = await hub.run_check(await add_repeater(hub, password="nope"))
    assert not res.ok and res.msg == "login: wrong password"
    assert await hub.db.all("SELECT * FROM node_stats") == []


async def test_telemetry_is_kept_when_asked_for(hub, fake):
    fake.contacts[key(fake)].telemetry = lpp_voltage(1, 3.95)
    m = await add_repeater(hub, read_telemetry=True)
    assert (await hub.run_check(m)).ok
    row = await hub.db.one("SELECT telemetry FROM node_stats")
    assert json.loads(row["telemetry"])[0]["value"] == pytest.approx(3.95)


async def test_old_readings_are_pruned(hub):
    m = await add_repeater(hub)
    await hub.db.execute("INSERT INTO node_stats(monitor_id, ts) VALUES(?,?)", (m["id"], time.time() - 100 * 86400))
    await hub.db.execute("INSERT INTO node_stats(monitor_id, ts) VALUES(?,?)", (m["id"], time.time()))
    await hub.db.prune(90, 7)
    assert len(await hub.db.all("SELECT * FROM node_stats")) == 1
    await hub.db.execute("DELETE FROM monitors WHERE id=?", (m["id"],))
    assert await hub.db.all("SELECT * FROM node_stats") == []


def key(fake):
    return next(k for k, c in fake.contacts.items() if c.name == "Hill Repeater")


async def test_upgrade_from_v0_1_1_adds_the_table(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
    assert await new.all("SELECT * FROM node_stats") == []
    await new.close()


# --- the web pages -------------------------------------------------------------------------------------------


def test_form_starts_slow_and_never_goes_fast(client):  # noqa: F811
    setup_admin(client)
    page = client.get("/monitors/new?type=mesh_repeater").text
    assert 'name="interval" inputmode="numeric" value="900"' in page
    r = client.post(
        "/monitors/new",
        data={
            "csrf": csrf(page),
            "type": "mesh_repeater",
            "name": "Hill",
            "node": "Hill Repeater",
            "interval": "20",
            "timeout": "5",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    m = client.portal.call(client.app.state.db.one, "SELECT * FROM monitors WHERE name='Hill'")
    assert m["interval"] == 300 and m["timeout"] == 30


def test_detail_page_shows_the_latest_reading_and_charts(client):  # noqa: F811
    setup_admin(client)
    db = client.app.state.db
    h = csrf(client.get("/monitors/new?type=mesh_repeater").text)
    client.post("/monitors/new", data={"csrf": h, "type": "mesh_repeater", "name": "Hill", "node": "Hill Repeater"})
    m = client.portal.call(db.one, "SELECT * FROM monitors WHERE name='Hill'")
    assert "No reading yet" in client.get(f"/monitors/{m['id']}").text
    now = time.time()
    for i, (bat, noise, air) in enumerate([(4000, -112, 1.0), (3950, -110, 2.5)]):
        client.portal.call(
            db.execute,
            "INSERT INTO node_stats(monitor_id, ts, battery_mv, noise_floor, airtime_pct, tx_queue, uptime, last_snr, "
            "telemetry) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                m["id"],
                now - 900 + i * 900,
                bat,
                noise,
                air,
                0,
                7200,
                6.5,
                json.dumps([{"channel": 1, "type": "voltage", "value": 3.9}]),
            ),
        )
    page = client.get(f"/monitors/{m['id']}").text
    assert "3.95 V" in page and "-110 dBm" in page and "2.5%" in page and "6.5 dB" in page
    assert page.count("<polyline") == 3 and "Battery: 3.95 V" in page
    assert "voltage" in page


async def test_a_password_goes_only_to_a_node_set_by_key():
    c = ctx()
    c.radio_contacts = lambda: {KEY: {"adv_name": "Hill"}, "cd" * 32: {"adv_name": "Hill"}}
    res = await check_mesh_repeater(cfg(node="Hill", password="pw"), 10, c)
    assert not res.ok and "public key" in res.msg  # a name never gets the password, even when it's unique
    res = await check_mesh_repeater(cfg(node="Hill"), 10, c)
    assert not res.ok and res.msg.startswith("2 nodes match")  # two nodes with one name: refused, not guessed
    res = await check_mesh_repeater(cfg(node=KEY[:8], password="pw"), 10, c)
    assert not res.ok and "first 12 characters" in res.msg
