"""T-308: managing the radio from its page. The fake radio stands in for the companion; every position is made up."""

import re
import time

import httpx
import pytest

from meshhound.core import Hub
from meshhound.db import DB
from meshhound.radio import admin
from meshhound.radio.admin import CLOCK_SKEW, SANE_EPOCH
from meshhound.web.app import create_app
from meshhound.web.radio_manage import trace_text
from tests.fakeradio import ADV_REPEATER, CMD_SEND_SELF_ADVERT, FakeCompanion
from tests.test_radio import FAST_BACKOFF, until
from tests.test_web import csrf

HILL = (45.0, -100.0)  # made up, in open prairie


@pytest.fixture
async def fake():
    f = FakeCompanion(name="Test Base")
    f.add_contact("Hill Repeater", type=ADV_REPEATER, out_path_len=2)
    f.add_contact("Phone A", out_path_len=-1)
    await f.start()
    yield f
    await f.stop()


async def connect(tmp_path, fake) -> Hub:
    db = DB(str(tmp_path / "h.db"))
    await db.open()
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    h = Hub(db, str(tmp_path))
    h.radio.BACKOFF = FAST_BACKOFF
    await h.apply_radio_settings()
    await until(lambda: h.radio.connected)
    return h


@pytest.fixture
async def hub(tmp_path, fake):
    h = await connect(tmp_path, fake)
    yield h
    await h.stop()
    await h.db.close()


def key_of(fake, name):
    return next(k for k, c in fake.contacts.items() if c.name == name)


async def radio_rows(hub) -> list[dict]:
    return await hub.db.all("SELECT text, status FROM mesh_messages WHERE kind='radio' ORDER BY id")


# --- the node's own settings -------------------------------------------------------------------------------------


async def test_name_power_and_position_reach_the_radio(hub, fake):
    radio = hub.radio
    assert await radio.set_node_name("Base Two") == (True, "ok") and fake.name == "Base Two"
    assert (await radio.set_node_name("x" * 32))[0] is False  # 31 bytes at most
    assert radio.status()["max_tx_power"] == 22
    assert await radio.set_node_tx_power(17) == (True, "ok") and fake.tx_power == 17
    assert await radio.set_node_tx_power(30) == (False, "this radio allows 1 to 22 dBm") and fake.tx_power == 17
    assert await radio.set_node_position(*HILL) == (True, "ok") and (fake.lat, fake.lon) == HILL
    assert await radio.set_node_position(0, 0) == (True, "ok") and (fake.lat, fake.lon) == (0, 0)
    assert (await radio.set_node_position(95, 0))[0] is False
    assert not any(c in fake.commands for c in (CMD_SEND_SELF_ADVERT,))  # none of these transmit


async def test_tx_power_is_refused_when_the_radio_reports_no_maximum(hub, fake):
    hub.radio.self_info["max_tx_power"] = 0
    assert (await hub.radio.set_node_tx_power(10))[0] is False and fake.tx_power == 20


# --- contacts ----------------------------------------------------------------------------------------------------


async def test_new_nodes_wait_to_be_added_by_hand(hub, fake):
    assert await hub.radio.set_auto_add(False) == (True, "ok") and fake.manual_add
    assert hub.radio.status()["auto_add"] is False
    stranger = fake.add_contact("Stranger")
    await fake.push_new_contact(stranger.public_key)
    await until(lambda: hub.radio.pending_contacts())
    fake.contacts.pop(stranger.public_key)  # not on the radio until it is added
    assert hub.radio.pending_contacts()[0]["name"] == "Stranger"
    assert await hub.radio.add_pending_contact(stranger.public_key) == (True, "ok")
    assert fake.contacts[stranger.public_key].name == "Stranger" and not hub.radio.pending_contacts()
    assert (await hub.radio.add_pending_contact(stranger.public_key))[0] is False


async def test_remove_and_reset_a_contact(hub, fake):
    key = key_of(fake, "Hill Repeater")
    assert await hub.radio.reset_path(key) == (True, "ok") and fake.contacts[key].out_path_len == -1
    assert await hub.radio.remove_contact(key) == (True, "ok")
    assert key not in fake.contacts and key not in hub.radio.contacts()


# --- path discovery and traces -----------------------------------------------------------------------------------


async def test_a_trace_goes_there_and_back_along_the_stored_route(hub, fake):
    key = key_of(fake, "Hill Repeater")
    assert hub.radio.trace_route(key) == ["01", "02", key[:2], "02", "01"]
    assert hub.radio.trace_route(key_of(fake, "Phone A")) is None  # flood: no route to trace
    hops, why = await hub.radio.trace(key)
    assert why == "ok" and fake.traces == [bytes([1, 2, int(key[:2], 16), 2, 1])]
    assert [h["snr"] for h in hops] == [6.25, 4.5, 3.0, 6.25, 4.5, 7.0]
    assert trace_text(hops) == "6.25 → 4.5 → 3 → 6.25 → 4.5 → 7 dB"


async def test_path_discovery_learns_the_route(hub, fake):
    key = key_of(fake, "Phone A")
    res, why = await hub.radio.discover_path(key)
    assert why == "ok" and res == {"out": 2, "back": 2}
    assert hub.radio.trace_route(key) is not None


async def test_an_unanswered_trace_says_so(hub, fake, monkeypatch):
    fake.path_answers = False
    monkeypatch.setattr(admin, "TRACE_WAIT", (0.2, 0.2))
    assert await hub.radio.trace(key_of(fake, "Hill Repeater")) == (None, "no answer")


async def test_transmitting_actions_count_against_the_hourly_budget(hub, fake):
    await hub.db.set_setting("mesh_budget_per_hour", 2)
    key = key_of(fake, "Hill Repeater")
    res, _ = await hub.radio_transmit("trace Hill Repeater", "admin", lambda: hub.radio.trace(key))
    assert res is not None
    res, _ = await hub.radio_transmit(
        "route? Phone A", "admin", lambda: hub.radio.discover_path(key_of(fake, "Phone A"))
    )
    assert res is not None and await hub.mesh_budget_left() == 0
    sent = len(fake.traces)
    assert await hub.radio_transmit("trace again", "admin", lambda: hub.radio.trace(key)) == (None, "budget")
    assert len(fake.traces) == sent
    assert [r["text"] for r in await radio_rows(hub)] == ["trace Hill Repeater", "route? Phone A"]
    assert await hub.db.all("SELECT * FROM mesh_messages WHERE kind IN ('chan', 'dm')") == []  # not in chat


# --- the clock and the counters ----------------------------------------------------------------------------------


async def test_a_right_clock_is_left_alone(hub, fake):
    assert hub.radio.clock["state"] == "ok" and fake.time_set == []
    fake.clock_offset = CLOCK_SKEW - 60  # a few minutes off is not clearly wrong
    assert (await hub.radio.check_clock())["state"] == "ok" and fake.time_set == []


async def test_a_clock_that_is_clearly_wrong_is_set_on_connect(tmp_path):
    fake = FakeCompanion(name="Old Clock")
    fake.clock_offset = -int(time.time()) + 60  # a radio that lost power counts from 1970
    await fake.start()
    h = await connect(tmp_path, fake)
    try:
        assert h.radio.clock["state"] == "synced" and len(fake.time_set) == 1
        assert abs(fake.time_set[0] - time.time()) < 5
    finally:
        await h.stop()
        await h.db.close()
        await fake.stop()


async def test_a_wrong_clock_is_left_alone_while_this_computers_clock_is_unset(hub, fake):
    fake.clock_offset = 86400
    res = await hub.radio.check_clock(now=SANE_EPOCH - 86400 * 365)
    assert res["state"] == "host_unset" and fake.time_set == []


async def test_the_radio_counters_are_read(hub, fake):
    st = hub.radio.status()["stats"]
    assert st["core"]["uptime_secs"] == 7200 and st["radio"]["noise_floor"] == -115
    assert st["packets"]["recv"] == 1200 and st["packets"]["recv_errors"] == 3


# --- the page ----------------------------------------------------------------------------------------------------


async def test_the_page_confirms_every_transmission_and_counts_it(tmp_path, fake):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c,
    ):
        await c.post("/setup", data={"username": "admin", "password": "correct horse", "password2": "correct horse"})
        t = csrf((await c.get("/radio")).text)
        await c.post("/radio/settings", data={"csrf": t, "type": "tcp", "host": "127.0.0.1", "port": str(fake.port)})
        hub = app.state.hub
        await until(lambda: hub.radio.connected)
        page = (await c.get("/radio")).text
        confirms = re.findall(r'data-confirm="([^"]+)"', page)
        assert (
            sum("hourly mesh budget" in x for x in confirms) == 5
        )  # two adverts, a route search per contact, one trace
        assert "flood advert" in page.lower() and "up to 22 dBm" in page and "Counters" in page
        assert "anyone on the mesh can see where it is" in page
        assert "SNR  dB" not in page and "RSSI  ·" not in page  # contacts never heard show a dash, not empty readings

        key = key_of(fake, "Hill Repeater")
        r = await c.post(f"/radio/contacts/{key}/trace", data={"csrf": t})
        assert "came back" in (await c.get(r.headers["location"])).text
        r = await c.post("/radio/advert", data={"csrf": t, "flood": "1"})
        assert "Advert sent" in (await c.get(r.headers["location"])).text
        assert [x["text"] for x in await radio_rows(hub)] == ["trace Hill Repeater", "advert (flood)"]

        await c.post("/radio/node/power", data={"csrf": t, "tx_power": "40"})
        assert fake.tx_power == 20
        await c.post("/radio/node/power", data={"csrf": t, "tx_power": "14"})
        await c.post("/radio/node/position", data={"csrf": t, "lat": "45.0", "lon": "-100.0"})
        await c.post("/radio/node/name", data={"csrf": t, "name": "Base Two"})
        assert (fake.tx_power, fake.lat, fake.lon, fake.name) == (14, *HILL, "Base Two")
        await c.post("/radio/node/position", data={"csrf": t, "clear": "1"})
        assert (fake.lat, fake.lon) == (0, 0)
        audit = [r["text"] for r in await hub.db.all("SELECT text FROM events WHERE source='admin'")]
        assert any("TX power to 14 dBm" in a for a in audit) and any("trace Hill Repeater" in a for a in audit)

        await hub.db.set_setting("mesh_budget_per_hour", 2)
        r = await c.post(f"/radio/contacts/{key}/trace", data={"csrf": t})
        assert "budget is used up" in (await c.get(r.headers["location"])).text
        assert len(fake.traces) == 1
