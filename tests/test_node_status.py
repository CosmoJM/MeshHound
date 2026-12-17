"""T-301a: asking a repeater for its status and telemetry, and monitor settings that hold a password."""

import json

import pytest
import yaml

from meshhound import monitors
from meshhound.core import Hub
from meshhound.db import DB, loads
from meshhound.monitors import Field, Result
from tests.fakeradio import ADV_CHAT, ADV_REPEATER, ADV_SENSOR, FakeCompanion, lpp_voltage
from tests.test_radio import FAST_BACKOFF, until
from tests.test_web import client, csrf, setup_admin  # noqa: F401


@pytest.fixture
async def fake():
    f = FakeCompanion(name="Test Base")
    f.add_contact("Hill Repeater", type=ADV_REPEATER, password="password")
    f.add_contact("Open Repeater", type=ADV_REPEATER, password="")
    f.add_contact("Weather Sensor", type=ADV_SENSOR, password="")
    f.add_contact("Phone A", type=ADV_CHAT)
    f.suggested_timeout_ms = 400
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def hub(fake, tmp_path):
    db = DB(str(tmp_path / "status.db"))
    await db.open()
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    h = Hub(db, str(tmp_path))
    h.radio.BACKOFF = FAST_BACKOFF
    await h.start()
    await until(lambda: h.radio.connected)
    yield h
    await h.stop()
    await db.close()


def key(fake, name):
    return next(k for k, c in fake.contacts.items() if c.name == name)


async def test_status_needs_a_login_first(hub, fake):
    rep = key(fake, "Hill Repeater")
    fake.contacts[rep].status = {"bat": 3710, "noise_floor": -105, "uptime": 7200, "last_snr": 6.25}
    assert await hub.radio.request_status(rep) == (None, "no answer")  # silent until logged in, like a real node
    assert await hub.radio.login(rep, "password") == (True, "logged in")
    st, why = await hub.radio.request_status(rep)
    assert why == "ok"
    assert st["bat"] == 3710 and st["noise_floor"] == -105 and st["uptime"] == 7200
    assert st["last_snr"] == 6.25 and st["airtime"] == 600
    assert fake.requests[-1] == (rep[:12], 0x01)


async def test_repeater_login_with_the_wrong_password(hub, fake):
    assert await hub.radio.login(key(fake, "Hill Repeater"), "hello") == (False, "wrong password")


async def test_node_with_no_password_answers_without_a_login(hub, fake):
    st, why = await hub.radio.request_status(key(fake, "Open Repeater"))
    assert why == "ok" and st["bat"] == 4050


async def test_telemetry_readings(hub, fake):
    sensor = key(fake, "Weather Sensor")
    fake.contacts[sensor].telemetry = lpp_voltage(1, 3.92)
    readings, why = await hub.radio.request_telemetry(sensor)
    assert why == "ok"
    assert readings[0]["channel"] == 1 and readings[0]["value"] == pytest.approx(3.92)


async def test_unknown_node_and_silent_node(hub, fake):
    assert await hub.radio.request_status("abcdef123456") == (None, "that node isn't saved on the radio")
    phone = key(fake, "Phone A")  # a companion never answers status requests
    assert await hub.radio.request_status(phone) == (None, "no answer")
    rep = key(fake, "Open Repeater")
    fake.contacts[rep].answers = False
    assert await hub.radio.request_status(rep) == (None, "no answer")


async def test_requests_when_the_radio_is_off(tmp_path):
    db = DB(str(tmp_path / "off.db"))
    await db.open()
    h = Hub(db, str(tmp_path))
    assert await h.radio.request_status("ab" * 32) == (None, "the radio isn't connected")
    assert await h.radio.request_telemetry("ab" * 32) == (None, "the radio isn't connected")
    await db.close()


async def test_hearing_an_answer_marks_the_node_heard(hub, fake):
    rep = key(fake, "Open Repeater")
    await hub.radio.request_status(rep)
    row = await hub.db.one("SELECT * FROM mesh_nodes WHERE pubkey=?", (rep,))
    assert row is not None


# --- monitor settings that hold a password ---------------------------------------------------------------------

seen: list[dict] = []


async def check_locked(cfg: dict, timeout: float, ctx) -> Result:
    seen.append(dict(cfg))
    return Result(cfg.get("password") == "s3cret door", 1.0, "ok")


@pytest.fixture
def locked_type(monkeypatch):
    seen.clear()
    spec = {
        "label": "Locked thing",
        "check": check_locked,
        "fields": [
            Field("host", "Host", required=True),
            Field("password", "Password", kind="secret", required=True),
        ],
    }
    monkeypatch.setitem(monitors.TYPES, "locked", spec)
    monkeypatch.setitem(monitors.CHECKS, "locked", check_locked)
    return spec


def add_locked(c, password="s3cret door", name="Door"):
    h = csrf(c.get("/monitors/new?type=locked").text)
    return c.post(
        "/monitors/new",
        data={"csrf": h, "type": "locked", "name": name, "host": "nas.local", "password": password},
        follow_redirects=False,
    )


def stored(c, name="Door"):
    db = c.app.state.db
    return c.portal.call(db.one, "SELECT * FROM monitors WHERE name=?", (name,))


def test_secret_is_sealed_never_shown_and_kept_when_left_blank(client, locked_type):  # noqa: F811
    setup_admin(client)
    r = add_locked(client)
    assert r.status_code == 303
    m = stored(client)
    cfg = loads(m["config"])
    assert cfg["password"] and "s3cret" not in m["config"]
    assert client.app.state.db.vault.open(cfg["password"]) == "s3cret door"
    page = client.get(f"/monitors/{m['id']}/edit").text
    assert "s3cret" not in page and cfg["password"] not in page
    assert 'type="password"' in page and "Leave blank to keep it" in page
    h = csrf(page)
    client.post(
        f"/monitors/{m['id']}/edit",
        data={"csrf": h, "type": "locked", "name": "Door", "host": "nas.local", "password": ""},
        follow_redirects=False,
    )
    assert loads(stored(client)["config"])["password"] == cfg["password"]
    client.post(
        f"/monitors/{m['id']}/edit",
        data={"csrf": h, "type": "locked", "name": "Door", "host": "nas.local", "password": "new one"},
        follow_redirects=False,
    )
    assert client.app.state.db.vault.open(loads(stored(client)["config"])["password"]) == "new one"


def test_secret_required_on_a_new_monitor_and_not_echoed(client, locked_type):  # noqa: F811
    setup_admin(client)
    h = csrf(client.get("/monitors/new?type=locked").text)
    r = client.post("/monitors/new", data={"csrf": h, "type": "locked", "name": "", "password": "typed pw"})
    assert "Name is required" in r.text and "typed pw" not in r.text
    r = client.post("/monitors/new", data={"csrf": h, "type": "locked", "name": "Door", "host": "nas.local"})
    assert "Password is required" in r.text
    assert stored(client) is None


def test_export_and_import_round_trip(client, locked_type):  # noqa: F811
    setup_admin(client)
    add_locked(client)
    plain = yaml.safe_load(client.get("/settings/export").content)
    assert next(m for m in plain["monitors"] if m["name"] == "Door")["config"]["password"] == ""
    full = yaml.safe_load(client.get("/settings/export?secrets=on").content)
    door = next(m for m in full["monitors"] if m["name"] == "Door")
    assert door["config"]["password"] == "s3cret door"
    door["name"] = "Door 2"
    full["monitors"] = [door]
    h = csrf(client.get("/settings").text)
    client.post(
        "/settings/import",
        data={"csrf": h},
        files={"file": ("c.yaml", yaml.safe_dump(full).encode(), "application/x-yaml")},
        follow_redirects=False,
    )
    m = stored(client, "Door 2")
    sealed = loads(m["config"])["password"]
    assert "s3cret" not in m["config"] and client.app.state.db.vault.open(sealed) == "s3cret door"


async def test_check_gets_the_opened_password(tmp_path, locked_type):
    db = DB(str(tmp_path / "hub.db"))
    await db.open()
    try:
        h = Hub(db, str(tmp_path))
        cfg = {"host": "nas.local", "password": db.vault.seal("s3cret door")}
        m = {"id": 1, "type": "locked", "config": json.dumps(cfg), "interval": 60, "timeout": 5}
        assert (await h.run_check(m)).ok
        assert seen[-1]["password"] == "s3cret door"
        m["config"] = json.dumps({"host": "nas.local", "password": "enc:v1:" + "A" * 48})
        res = await h.run_check(m)
        assert not res.ok and "can't be read" in res.msg
        m["config"] = json.dumps({"host": "nas.local", "password": ""})
        assert not (await h.run_check(m)).ok and seen[-1]["password"] == ""
    finally:
        await db.close()
