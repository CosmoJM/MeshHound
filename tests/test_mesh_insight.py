"""T-307: the heard log, node pages, the offline map and repeater neighbour lists. Every position here is made up."""

import json
import time

import pytest
from fastapi.testclient import TestClient

import meshhound.db as dbmod
from meshhound.core import Hub
from meshhound.db import DB
from meshhound.radio.manager import advertised_position
from meshhound.web import nodes
from meshhound.web.app import create_app
from tests.fakeradio import ADV_REPEATER, REQ_NEIGHBOURS, FakeCompanion, fake_key
from tests.test_radio import FAST_BACKOFF, until
from tests.test_web import csrf, setup_admin

HILL = (45.0, -100.0)  # made-up positions in open prairie, nowhere near anyone
BARN = (45.01, -100.02)


@pytest.fixture
async def fake():
    f = FakeCompanion(name="Test Base")
    f.add_contact("Hill Repeater", type=ADV_REPEATER, lat=HILL[0], lon=HILL[1], password="secret")
    f.add_contact("Barn Repeater", type=ADV_REPEATER, lat=BARN[0], lon=BARN[1], password="")
    f.add_contact("Phone A")  # advertises no position
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def hub(tmp_path, fake):
    db = DB(str(tmp_path / "h.db"))
    await db.open()
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    h = Hub(db, str(tmp_path))
    h.radio.BACKOFF = FAST_BACKOFF
    await h.apply_radio_settings()
    await until(lambda: h.radio.connected)
    yield h
    await h.stop()
    await db.close()


def key_of(fake, name):
    return next(k for k, c in fake.contacts.items() if c.name == name)


# --- the heard log -----------------------------------------------------------------------------------------------


async def test_an_rx_advert_logs_signal_hops_and_the_advertised_position(hub, fake):
    key = key_of(fake, "Hill Repeater")
    await fake.push_rx_advert(key, snr=6.5, rssi=-91, hops=2)
    await until(lambda: key in hub.nodes)
    node = await hub.db.one("SELECT * FROM mesh_nodes WHERE pubkey=?", (key,))
    assert (node["lat"], node["lon"]) == HILL and node["snr"] == 6.5 and node["path_len"] == 2
    (row,) = await hub.db.all("SELECT * FROM mesh_heard WHERE pubkey=?", (key,))
    assert (row["kind"], row["snr"], row["rssi"], row["hops"]) == ("advert", 6.5, -91, 2)


async def test_a_node_without_a_position_gets_none(hub, fake):
    key = key_of(fake, "Phone A")  # its contact says 0,0: MeshCore's "no position"
    await fake.push_rx_advert(key)
    await fake.push_advert(key)
    await until(lambda: key in hub.nodes)
    node = await hub.db.one("SELECT lat, lon FROM mesh_nodes WHERE pubkey=?", (key,))
    assert node == {"lat": None, "lon": None}


async def test_an_advert_without_a_position_keeps_none_even_if_the_contact_had_one(hub, fake):
    key = key_of(fake, "Barn Repeater")
    fake.contacts[key].lat = fake.contacts[key].lon = 0.0  # its owner turned the position off
    await hub.radio.refresh()
    await fake.push_rx_advert(key)
    await until(lambda: key in hub.nodes)
    assert hub.nodes[key].get("lat") is None


async def test_the_log_keeps_one_row_a_minute_but_never_drops_the_first_signal(tmp_path):
    db = DB(str(tmp_path / "n.db"))
    await db.open()
    h = Hub(db, str(tmp_path))
    key = "ab" * 32
    try:
        await h._on_node_heard({"public_key": key, "kind": "path"})  # no signal reading
        await h._on_node_heard({"public_key": key, "kind": "advert", "snr": 4.0, "rssi": -100})  # kept: has one
        await h._on_node_heard({"public_key": key, "kind": "advert", "snr": 4.5, "rssi": -99})  # same minute
        rows = await db.all("SELECT kind, snr FROM mesh_heard ORDER BY ts")
        assert rows == [{"kind": "path", "snr": None}, {"kind": "advert", "snr": 4.0}]
        h._heard_logged[key] = (time.time() - 61, True)
        await h._on_node_heard({"public_key": key, "kind": "msg", "snr": 3.0})
        assert len(await db.all("SELECT * FROM mesh_heard")) == 3
        hours = await db.all("SELECT SUM(n) n, SUM(snr_sum) s, SUM(snr_n) sn, SUM(rssi_n) rn FROM mesh_heard_hourly")
        assert hours == [{"n": 3, "s": 7.0, "sn": 2, "rn": 1}]  # the charts' hourly sums count the same rows
        assert h.nodes[key]["snr"] == 3.0  # the node row always has the newest reading
    finally:
        await db.close()


async def test_old_heard_rows_go_with_the_raw_retention_and_hourly_sums_with_history(tmp_path):
    db = DB(str(tmp_path / "p.db"))
    await db.open()
    try:
        now = time.time()
        for age_days in (1, 8, 40):
            await db.execute(
                "INSERT INTO mesh_heard(pubkey, ts, kind) VALUES(?, ?, 'advert')", ("ab" * 32, now - age_days * 86400)
            )
            await db.execute(
                "INSERT INTO mesh_heard_hourly(pubkey, hour, n) VALUES(?, ?, 1)",
                ("ab" * 32, int(now - age_days * 86400) // 3600 * 3600),
            )
        await db.execute(
            "INSERT INTO mesh_neighbours(pubkey, prefix, asked) VALUES(?, 'cd', ?)", ("ab" * 32, now - 100 * 86400)
        )
        await db.prune(30, 7)
        assert len(await db.all("SELECT * FROM mesh_heard")) == 1
        assert len(await db.all("SELECT * FROM mesh_heard_hourly")) == 2  # the hourly sums last as long as history
        assert await db.all("SELECT * FROM mesh_neighbours") == []
    finally:
        await db.close()


def test_only_real_positions_count():
    assert advertised_position(*HILL)
    assert not advertised_position(0, 0) and not advertised_position(0.0, 0.0)
    assert not advertised_position(None, None) and not advertised_position(91, 0) and not advertised_position("1", 2)


# --- neighbours --------------------------------------------------------------------------------------------------


async def test_neighbours_are_asked_once_logged_in_and_counted_in_the_budget(hub, fake):
    hill, barn = key_of(fake, "Hill Repeater"), key_of(fake, "Barn Repeater")
    other = fake_key("Far Repeater")
    fake.contacts[hill].neighbours = [(barn, 30, 7.25), (other, 600, -3.5)]
    sealed = hub.db.vault.seal("secret")
    await hub.db.execute(
        "INSERT INTO monitors(name, type, config, interval, timeout, created) VALUES('Hill', 'mesh_repeater', ?, 900, 30, 1)",
        (json.dumps({"node": "Hill Repeater", "password": sealed}),),
    )
    ok, total = await hub.ask_neighbours(hill, "admin")
    assert ok and total == "2"
    assert fake.logins == [(hill[:12], "secret")]  # with the health monitor's password
    assert (hill[:12], REQ_NEIGHBOURS) in fake.requests
    rows = await hub.db.all(
        "SELECT prefix, snr, secs_ago FROM mesh_neighbours WHERE pubkey=? ORDER BY secs_ago", (hill,)
    )
    assert rows == [
        {"prefix": barn[:8], "snr": 7.25, "secs_ago": 30},
        {"prefix": other[:8], "snr": -3.5, "secs_ago": 600},
    ]
    sent, _ = await hub._mesh_sent_last_hour()
    assert sent == 1
    # chat shows only channel and direct messages, not this request
    assert await hub.db.all("SELECT * FROM mesh_messages WHERE kind IN ('chan', 'dm')") == []


async def test_neighbours_wait_when_the_hourly_budget_is_used(hub, fake):
    await hub.db.set_setting("mesh_budget_per_hour", 1)
    await hub._log_tx("dm", {"contact": "ab"}, "earlier", "sent")
    ok, why = await hub.ask_neighbours(key_of(fake, "Barn Repeater"), "admin")
    assert not ok and why == "budget"
    assert not any(r == REQ_NEIGHBOURS for _, r in fake.requests)


async def test_a_silent_repeater_leaves_the_old_list(hub, fake):
    barn = key_of(fake, "Barn Repeater")
    await hub.db.execute("INSERT INTO mesh_neighbours(pubkey, prefix, asked) VALUES(?, 'cd', 1)", (barn,))
    fake.contacts[barn].answers = False
    ok, why = await hub.ask_neighbours(barn, "admin")
    assert not ok and why == "no answer"
    assert len(await hub.db.all("SELECT * FROM mesh_neighbours")) == 1


# --- the map -----------------------------------------------------------------------------------------------------


def test_the_map_fits_every_node_with_a_scale_and_no_tiles_by_default():
    m = nodes.layout(
        [
            {"key": "a", "name": "Hill", "lat": HILL[0], "lon": HILL[1]},
            {"key": "b", "name": "Barn", "lat": BARN[0], "lon": BARN[1]},
        ]
    )
    assert m["tiles"] == []
    for p in m["nodes"]:
        assert nodes.MAP_PAD - 1 <= p["x"] <= m["w"] - nodes.MAP_PAD + 1
        assert nodes.MAP_PAD - 1 <= p["y"] <= m["h"] - nodes.MAP_PAD + 1
    assert m["scale"]["text"].endswith(" m") or m["scale"]["text"].endswith(" km")
    one = nodes.layout([{"key": "a", "name": "Hill", "lat": HILL[0], "lon": HILL[1]}])
    assert one["zoom"] == nodes.MAX_ZOOM and (one["nodes"][0]["x"], one["nodes"][0]["y"]) == (320.0, 200.0)
    assert nodes.layout([]) is None


def test_tiles_cover_the_map_when_turned_on():
    m = nodes.layout([{"key": "a", "name": "Hill", "lat": HILL[0], "lon": HILL[1]}], nodes.OSM_TILES)
    assert m["tiles"] and all(t["url"].startswith("https://tile.openstreetmap.org/16/") for t in m["tiles"])
    assert min(t["left"] for t in m["tiles"]) <= 0 and max(t["left"] + t["w"] for t in m["tiles"]) >= 100


def test_tile_addresses():
    assert nodes.valid_tile_url("https://tiles.example.com/{z}/{x}/{y}.png")
    assert nodes.valid_tile_url(nodes.OSM_TILES)
    for bad in (
        "http://tiles.example.com/{z}/{x}/{y}.png",
        "https://tiles.example.com/{z}/{x}.png",
        'https://tiles.example.com/{z}/{x}/{y}.png" onerror="x',
        "https://x/{z}/{x}/{y} .png",
        "",
    ):
        assert not nodes.valid_tile_url(bad), bad


def test_neighbour_lines_join_nodes_on_the_map():
    m = nodes.layout(
        [
            {"key": "aa11", "name": "A", "lat": HILL[0], "lon": HILL[1]},
            {"key": "bb22", "name": "B", "lat": BARN[0], "lon": BARN[1]},
        ]
    )
    lines = nodes.links(
        m["nodes"],
        [{"pubkey": "aa11", "prefix": "bb"}, {"pubkey": "bb22", "prefix": "aa"}, {"pubkey": "aa11", "prefix": "ff"}],
    )
    assert len(lines) == 1  # both directions are one line; an unknown neighbour has none


# --- pages -------------------------------------------------------------------------------------------------------


def seed(db_path: str):
    import sqlite3

    now = time.time()
    with sqlite3.connect(db_path) as con:
        con.execute(
            "INSERT INTO mesh_nodes(pubkey, name, type, first_heard, last_heard, snr, lat, lon) VALUES(?,?,?,?,?,?,?,?)",
            ("aa" * 32, "Hill Repeater", 2, now - 86400, now - 60, 6.5, *HILL),
        )
        con.execute(
            "INSERT INTO mesh_nodes(pubkey, name, type, first_heard, last_heard) VALUES(?,?,?,?,?)",
            ("bb" * 32, "Phone A", 1, now - 3600, now - 300),
        )
        for i, snr in enumerate((5.0, 6.0, 6.5)):
            con.execute(
                "INSERT INTO mesh_heard(pubkey, ts, kind, snr, rssi, hops) VALUES(?,?,?,?,?,?)",
                ("aa" * 32, now - 6 * 3600 * (3 - i), "advert", snr, -95, 1),
            )
            con.execute(
                "INSERT INTO mesh_heard_hourly VALUES(?, ?, 1, ?, 1, -95, 1)",
                ("aa" * 32, int(now // 3600 - 6 * (3 - i)) * 3600, snr),
            )
        con.execute(
            "INSERT INTO mesh_neighbours(pubkey, prefix, snr, secs_ago, asked) VALUES(?,?,?,?,?)",
            ("aa" * 32, "bbbbbbbb", 3.25, 90, now),
        )


def test_the_pages_show_nodes_trends_and_only_advertised_positions(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as client:
        setup_admin(client)
        seed(str(tmp_path / "w.db"))
        page = client.get("/nodes").text
        assert "Hill Repeater" in page and "Phone A" in page and "<polyline" in page
        assert page.count("advertised") == 1
        page = client.get("/nodes/map").text
        assert "Hill Repeater" in page and ">Phone A<" not in page
        assert (
            "1 node heard doesn&#39;t advertise a position" in page
            or "1 node heard doesn't advertise a position" in page
        )
        assert "referrerpolicy" not in page and "tile.openstreetmap" not in page  # no tiles until an admin says so
        page = client.get(f"/nodes/{'aa' * 32}").text
        assert "Ask for its neighbours" in page and "Phone A" in page  # its neighbour, by key prefix
        assert "45.0000, -100.0000" in page
        assert client.get(f"/nodes/{'cc' * 32}").status_code == 404
        assert client.get("/nodes/not-a-key").status_code == 404


def test_an_admin_turns_online_tiles_on_and_off(tmp_path):
    with TestClient(create_app(str(tmp_path / "t.db"), str(tmp_path))) as client:
        setup_admin(client)
        seed(str(tmp_path / "t.db"))
        token = csrf(client.get("/nodes/map").text)
        r = client.post(
            "/nodes/map/tiles",
            data={"csrf": token, "tiles": "custom", "url": "http://tiles.example.com/{z}/{x}/{y}.png"},
        )
        assert "tile address MeshHound can use" in r.text and "referrerpolicy" not in r.text
        client.post("/nodes/map/tiles", data={"csrf": token, "tiles": "osm"})
        page = client.get("/nodes/map").text
        assert '<img src="https://tile.openstreetmap.org/16/' in page and 'referrerpolicy="origin"' in page
        assert "OpenStreetMap</a> contributors" in page
        client.post("/nodes/map/tiles", data={"csrf": token, "tiles": "off"})
        assert "referrerpolicy" not in client.get("/nodes/map").text


async def test_upgrade_from_v0_1_1_adds_the_heard_log_positions_and_neighbours(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert await new.all("SELECT * FROM mesh_heard") == []
        assert await new.all("SELECT * FROM mesh_heard_hourly") == []
        assert await new.all("SELECT * FROM mesh_neighbours") == []
        assert {"lat", "lon"} <= {r["name"] for r in await new.all("PRAGMA table_info(mesh_nodes)")}
        assert await new.get_setting("map_tiles") == ""
    finally:
        await new.close()


async def test_upgrade_keeps_nodes_heard_before(tmp_path, monkeypatch):
    path = str(tmp_path / "v16.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:16])
    old = DB(path)
    await old.open()
    await old.execute(
        "INSERT INTO mesh_nodes(pubkey, name, first_heard, last_heard) VALUES(?, 'Hill', 1, 2)", ("ab" * 32,)
    )
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert await new.one("SELECT name, lat FROM mesh_nodes") == {"name": "Hill", "lat": None}
    finally:
        await new.close()
