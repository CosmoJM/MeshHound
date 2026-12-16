"""T-214: the setup wizard after the first admin account."""

import json
import re
import sqlite3

import httpx
import pytest

from meshhound.web import wizard
from meshhound.web.app import create_app
from tests.fakeradio import FakeCompanion
from tests.test_radio import until
from tests.test_web import client, csrf, setup_admin  # noqa: F401

ROUTE_TABLE = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
wlan0\t00000000\t0102A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0
eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0
eth0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
"""


def setting(c, key):
    with sqlite3.connect(c.app.state.db.path) as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def test_gateway_parser_picks_the_lowest_metric_default_route():
    assert wizard.parse_default_gateway(ROUTE_TABLE) == "192.168.1.1"
    assert wizard.parse_default_gateway(ROUTE_TABLE.splitlines()[0] + "\n" + ROUTE_TABLE.splitlines()[1]) == (
        "192.168.2.1"
    )


@pytest.mark.parametrize(
    "table",
    [
        "",
        ROUTE_TABLE.splitlines()[0] + "\neth0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n",
        ROUTE_TABLE.splitlines()[0] + "\neth0\t00000000\t0101A8C0\t0001\t0\t0\t100\t00000000\t0\t0\t0\n",  # no G flag
        ROUTE_TABLE.splitlines()[0] + "\neth0\t00000000\tZZZZ\t0003\t0\t0\t100\t00000000\n",
        "garbage",
    ],
)
def test_gateway_parser_without_a_default_route(table):
    assert wizard.parse_default_gateway(table) is None


async def test_gateway_read_from_a_file(tmp_path):
    (tmp_path / "route").write_text(ROUTE_TABLE)
    assert await wizard.default_gateway(str(tmp_path / "route")) == "192.168.1.1"
    assert await wizard.default_gateway(str(tmp_path / "missing")) is None


def test_next_urls_stay_inside_the_wizard():
    assert wizard.safe_next("/setup/target", "/alerts") == "/setup/target"
    for bad in ("https://example.com/", "//example.com/setup/radio", "/setup/../alerts", "/setup/nope", "/alerts", 5):
        assert wizard.safe_next(bad, "/alerts") == "/alerts"


def test_progress_only_moves_forward():
    assert wizard.later("radio", "radio") == "channel"
    assert wizard.later("target", "radio") == "target"  # back, then skip: no going backwards
    assert wizard.later("monitors", "monitors") == "done"
    assert wizard.later("done", "radio") == "done" and wizard.later("skipped", "channel") == "skipped"


def test_admin_lands_in_the_wizard_and_can_skip_and_go_back(client):  # noqa: F811
    r = client.post("/setup", data={"username": "admin", "password": "correct horse", "password2": "correct horse"})
    assert str(r.url).endswith("/setup/radio") and "Step 1 of 5" in r.text and "Save &amp; connect" in r.text
    assert 'name="next" value="/setup/radio"' in r.text and setting(client, "setup_step") == "radio"
    t = csrf(r.text)
    r = client.post("/setup/radio", data={"csrf": t}, follow_redirects=False)
    assert r.headers["location"] == "/setup/channel" and setting(client, "setup_step") == "channel"
    page = client.get("/setup/channel").text
    assert "Step 2 of 5" in page and 'href="/setup/radio">Back<' in page
    assert "needs a connected radio" in page and "Create private channel" not in page
    for step, nxt in (("channel", "target"), ("target", "monitors"), ("monitors", "done")):
        r = client.post(f"/setup/{step}", data={"csrf": t}, follow_redirects=False)
        assert r.headers["location"] == f"/setup/{nxt}"
    assert setting(client, "setup_step") == "done"
    done = client.get("/setup/done").text
    assert "Step 5 of 5" in done and "MeshHound is ready" in done
    assert all(f'href="{p}"' in done for p in ("/", "/alerts", "/radio"))
    assert client.get("/setup/nope").status_code == 404


def test_banner_until_done_or_dismissed(client):  # noqa: F811
    setup_admin(client)
    home = client.get("/").text
    assert "Finish setting up MeshHound" in home and 'href="/setup/radio"' in home
    r = client.post("/setup/radio", data={"csrf": csrf(home), "do": "dismiss"}, follow_redirects=False)
    assert r.headers["location"] == "/" and setting(client, "setup_step") == "skipped"
    assert "Finish setting up" not in client.get("/").text
    # run again from Settings: walking through changes nothing on its own
    assert 'href="/setup/radio">Run setup again' in client.get("/settings").text
    client.post("/setup/radio", data={"csrf": csrf(home)})
    assert setting(client, "setup_step") == "skipped"


def test_no_banner_or_wizard_for_plain_users(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/account").text)
    client.post("/users/new", data={"csrf": t, "username": "viewer", "password": "correct horse", "role": "user"})
    client.cookies.clear()
    client.post("/login", data={"username": "viewer", "password": "correct horse"})
    assert "Finish setting up" not in client.get("/").text
    assert client.get("/setup/radio").status_code == 403


def test_upgraded_installs_count_as_done(client):  # noqa: F811
    setup_admin(client)
    with sqlite3.connect(client.app.state.db.path) as con:
        con.execute("DELETE FROM settings WHERE key='setup_step'")
    assert "Finish setting up" not in client.get("/").text


def test_radio_form_returns_to_the_wizard(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/setup/radio").text)
    data = {"csrf": t, "type": "tcp", "host": "", "next": "/setup/radio"}
    assert client.post("/radio/settings", data=data, follow_redirects=False).headers["location"] == "/setup/radio"
    data["next"] = "https://example.com/"
    assert client.post("/radio/settings", data=data, follow_redirects=False).headers["location"] == "/radio"


def test_target_step_saves_and_sends_a_test(client):  # noqa: F811
    setup_admin(client)
    page = client.get("/setup/target").text
    assert "ntfys://ntfy.sh/your-topic" in page and 'value="mesh_channel"' not in page
    t = csrf(page)
    data = {"csrf": t, "kind": "mesh_dm", "name": "Phone", "contact": "ab" * 16, "next": "/setup/target"}
    r = client.post("/targets/new", data=data, follow_redirects=False)
    assert r.headers["location"] == "/setup/target"
    page = client.get("/setup/target").text
    (tid,) = re.findall(r'action="/targets/(\d+)/test"', page)
    assert ">Next<" in page
    r = client.post(f"/targets/{tid}/test", data={"csrf": t, "next": "/setup/target"}, follow_redirects=False)
    assert r.headers["location"] == "/setup/target"
    assert "Latest deliveries" in client.get("/setup/target").text
    r = client.post(f"/targets/{tid}/test", data={"csrf": t, "next": "//example.com"}, follow_redirects=False)
    assert r.headers["location"] == "/alerts"


def test_suggested_monitors_are_added_once(client, monkeypatch):  # noqa: F811
    async def gateway():
        return "192.168.1.1"

    monkeypatch.setattr(wizard, "default_gateway", gateway)
    setup_admin(client)
    page = client.get("/setup/monitors").text
    assert page.count("checked") == 3 and "ping 192.168.1.1" in page
    t = csrf(page)
    r = client.post("/setup/monitors", data={"csrf": t, "do": "monitors", "internet": "on", "gateway": "on"})
    assert str(r.url).endswith("/setup/done") and "Router/gateway" in r.text
    client.post("/setup/monitors", data={"csrf": t, "do": "monitors", "internet": "on", "gateway": "on", "self": "on"})
    with sqlite3.connect(client.app.state.db.path) as con:
        rows = con.execute("SELECT name, type, config FROM monitors ORDER BY id").fetchall()
    assert [(n, ty) for n, ty, _ in rows] == [
        ("Internet reachable", "internet"),
        ("Router/gateway", "ping"),
        ("This MeshHound", "tcp"),
    ]
    assert json.loads(rows[1][2])["host"] == "192.168.1.1"
    assert json.loads(rows[2][2]) == {"host": "127.0.0.1", "port": 80, "family": "Any"}  # the test server's port
    page = client.get("/setup/monitors").text
    assert page.count("Already added") == 3 and "checked" not in page


def test_no_gateway_is_explained(client, monkeypatch):  # noqa: F811
    async def gateway():
        return None

    monkeypatch.setattr(wizard, "default_gateway", gateway)
    setup_admin(client)
    page = client.get("/setup/monitors").text
    assert "couldn't find your router's address" in page and page.count("checked") == 2
    client.post("/setup/monitors", data={"csrf": csrf(page), "do": "monitors", "gateway": "on"})
    with sqlite3.connect(client.app.state.db.path) as con:
        assert con.execute("SELECT COUNT(*) FROM monitors").fetchone() == (0,)


async def test_channel_step_with_the_fake_radio(tmp_path):
    fake = FakeCompanion(name="Test Base")
    await fake.start()
    app = create_app(str(tmp_path / "w.db"), str(tmp_path))
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c,
        ):
            await c.post(
                "/setup", data={"username": "admin", "password": "correct horse", "password2": "correct horse"}
            )
            t = csrf((await c.get("/setup/radio")).text)
            radio = {"csrf": t, "type": "tcp", "host": "127.0.0.1", "port": str(fake.port), "next": "/setup/radio"}
            assert (await c.post("/radio/settings", data=radio)).headers["location"] == "/setup/radio"
            await until(lambda: app.state.hub.radio.connected)
            page = (await c.get("/setup/channel")).text
            assert "slot 1 on your radio" in page
            r = await c.post("/setup/channel", data={"csrf": t, "do": "channel", "name": "#oops"})
            assert r.headers["location"] == "/setup/channel"
            r = await c.post("/setup/channel", data={"csrf": t, "do": "channel", "name": ""})
            secret = re.search(r'class="mono wiz-key">([0-9a-f]{32})<', r.text).group(1)
            assert f'data-copy="{secret}"' in r.text and ">Next<" in r.text
            assert fake.channels[1] == ("MeshHound", bytes.fromhex(secret))
            db = app.state.db
            target = await db.one("SELECT name, kind, config FROM targets")
            assert (target["name"], target["kind"], json.loads(target["config"])) == (
                "MeshHound",
                "mesh_channel",
                {"channel_idx": 1},
            )
            assert await db.get_setting("setup_step") == "target"
            assert secret not in (await c.get("/setup/channel")).text  # shown once
    finally:
        await fake.stop()
