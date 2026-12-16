"""T-310: dashboard groups, custom order and bulk pause/resume."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from meshhound import db as dbmod
from meshhound.db import DB
from meshhound.web.dashboard import first_tag, group_monitors
from tests.test_web import client, csrf, setup_admin  # noqa: F401

APP_JS = Path(__file__).parent.parent / "meshhound" / "web" / "static" / "app.js"


def mon(name, tags="", status="up"):
    return {"name": name, "tags": tags, "status": status}


# --- grouping ------------------------------------------------------------------------------------------------


def test_groups_by_first_tag_with_other_last():
    mons = [
        mon("NAS", "home,storage"),
        mon("Router", " Home "),
        mon("Solar", "", "down"),
        mon("Camera", "garage", "pending"),
        mon("Lights", "home", "down"),
    ]
    groups = group_monitors(mons)
    assert [g["name"] for g in groups] == ["garage", "Home", "home", "Other"]
    assert [m["name"] for m in groups[2]["monitors"]] == ["NAS", "Lights"]  # order kept inside a group
    assert groups[2]["summary"] == "1 up, 1 down"
    assert groups[0]["summary"] == "1 pending"
    assert groups[-1]["counts"] == {"down": 1}
    assert first_tag(" , storage,home") == "storage" and first_tag(None) == ""


def test_grouping_off_or_no_tags_is_one_unnamed_group():
    mons = [mon("A", "x"), mon("B", "", "paused"), mon("C", "", "maint")]
    (only,) = group_monitors(mons, grouped=False)
    assert only["name"] == "" and len(only["monitors"]) == 3
    assert only["summary"] == "1 up, 1 paused, 1 maint"
    (only,) = group_monitors(mons[1:])
    assert only["name"] == ""
    assert group_monitors([]) == []


# --- migration -----------------------------------------------------------------------------------------------


async def test_upgrade_from_v0_1_1_adds_position(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    try:
        await old.execute("INSERT INTO monitors(name, type, created) VALUES('NAS', 'push', 0)")
    finally:
        await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert await new.one("SELECT name, position FROM monitors") == {"name": "NAS", "position": 0}
    finally:
        await new.close()


# --- the page and routes -------------------------------------------------------------------------------------


def add(c, name, tags="", crit="normal"):
    return c.portal.call(
        c.app.state.db.execute,
        "INSERT INTO monitors(name, type, config, tags, criticality, created) VALUES(?, 'push', '{}', ?, ?, 0)",
        (name, tags, crit),
    )


def rows(c, q):
    return c.portal.call(c.app.state.db.all, q)


def as_viewer(c):
    t = csrf(c.get("/account").text)
    c.post("/users/new", data={"csrf": t, "username": "viewer", "password": "0123456789x", "role": "user"})
    c.post("/logout", data={"csrf": t})
    c.post("/login", data={"username": "viewer", "password": "0123456789x"})
    return csrf(c.get("/account").text)


def names_in_order(html):
    return re.findall(r'class="name" href="/monitors/\d+">([^<]+)<', html)


def test_page_shows_groups_counts_and_controls(client):  # noqa: F811
    setup_admin(client)
    add(client, "NAS", "home,storage")
    add(client, "Router", "home")
    add(client, "Solar", "")
    page = client.get("/").text
    assert '<details class="group" open data-group="home">' in page
    assert "<b>home</b> · <span data-counts>2 pending</span>" in page
    assert "<b>Other</b> · <span data-counts>1 pending</span>" in page
    assert page.index('data-group="home"') < page.index('data-group="Other"')
    for control in (
        "data-dash-q",
        "data-dash-sort",
        "data-dash-problems",
        "data-dash-compact",
        'data-dash-mode="arranging"',
    ):
        assert control in page
    assert page.count('class="pick" name="id"') == 3 and 'action="/monitors/bulk"' in page
    assert page.count('data-move="-1"') == 3
    assert 'href="/?groups=off">Ungroup' in page
    # grouping off is remembered per browser
    flat = client.get("/?groups=off")
    assert "<details" not in flat.text and flat.cookies.get("mh_groups") == "off"
    assert "<details" not in client.get("/").text and "Group by tag" in client.get("/").text
    client.get("/?groups=on")
    assert "<details" in client.get("/").text


def test_viewers_get_no_admin_controls(client):  # noqa: F811
    setup_admin(client)
    add(client, "NAS", "home")
    as_viewer(client)
    page = client.get("/").text
    assert "NAS" in page and "data-dash-q" in page
    assert 'class="pick"' not in page and "/monitors/bulk" not in page and "data-move" not in page


def test_order_is_saved_and_shown(client):  # noqa: F811
    setup_admin(client)
    a, b, c_ = add(client, "Alpha"), add(client, "Bravo"), add(client, "Charlie", crit="critical")
    assert names_in_order(client.get("/").text) == ["Charlie", "Alpha", "Bravo"]  # critical first until arranged
    t = csrf(client.get("/").text)
    r = client.post("/monitors/order", data={"csrf": t, "ids": f"{b}, 9999,{a},{b}"})
    assert r.status_code == 200 and r.json() == {"ok": True, "saved": 2}
    assert names_in_order(client.get("/").text) == ["Charlie", "Bravo", "Alpha"]  # unlisted keeps 0
    client.post("/monitors/order", data={"csrf": t, "ids": f"{b},{c_},{a}"})
    assert names_in_order(client.get("/").text) == ["Bravo", "Charlie", "Alpha"]
    # a new monitor goes last once the order is arranged
    tn = csrf(client.get("/monitors/new?type=push").text)
    client.post("/monitors/new", data={"csrf": tn, "type": "push", "name": "Delta", "interval": "60"})
    assert names_in_order(client.get("/").text) == ["Bravo", "Charlie", "Alpha", "Delta"]
    for bad in ("1,x", "-1", "²", "1" * 10):
        assert client.post("/monitors/order", data={"csrf": t, "ids": bad}).status_code == 400
    assert client.post("/monitors/order", data={"ids": f"{a}"}).status_code == 400  # no CSRF
    assert rows(client, "SELECT text FROM events WHERE text LIKE '%rearranged%'")


def test_order_is_admin_only(client):  # noqa: F811
    setup_admin(client)
    a = add(client, "Alpha")
    t = as_viewer(client)
    assert client.post("/monitors/order", data={"csrf": t, "ids": str(a)}).status_code == 403
    assert rows(client, "SELECT position FROM monitors") == [{"position": 0}]


def test_bulk_pause_and_resume(client):  # noqa: F811
    setup_admin(client)
    a, b, c_ = add(client, "Alpha"), add(client, "Bravo"), add(client, "Charlie")
    t = csrf(client.get("/").text)
    r = client.post("/monitors/bulk", data={"csrf": t, "action": "pause", "id": [str(a), str(c_), "9999"]})
    assert "Paused 2 monitors." in r.text
    paused = rows(client, "SELECT m.name, s.status FROM monitors m JOIN monitor_state s ON s.monitor_id=m.id")
    assert {(p["name"], p["status"]) for p in paused} >= {("Alpha", "paused"), ("Charlie", "paused")}
    assert rows(client, "SELECT name FROM monitors WHERE paused=1 ORDER BY name") == [
        {"name": "Alpha"},
        {"name": "Charlie"},
    ]
    (ev,) = rows(client, "SELECT text FROM events WHERE text LIKE '%paused 2%'")
    assert ev["text"] == "admin paused 2 monitors: 'Alpha', 'Charlie'"
    r = client.post("/monitors/bulk", data={"csrf": t, "action": "resume", "id": [str(a), str(b)]})
    assert "Resumed 2 monitors." in r.text
    assert rows(client, "SELECT name FROM monitors WHERE paused=1") == [{"name": "Charlie"}]
    assert rows(client, f"SELECT status FROM monitor_state WHERE monitor_id={a}") == [{"status": "pending"}]
    r = client.post("/monitors/bulk", data={"csrf": t, "action": "pause", "id": ["9999"]})
    assert "Tick at least one monitor first." in r.text
    assert client.post("/monitors/bulk", data={"csrf": t, "action": "delete", "id": [str(b)]}).status_code == 400
    assert client.post("/monitors/bulk", data={"csrf": t, "action": "pause", "id": ["b"]}).status_code == 400
    r = client.post("/monitors/bulk", data={"csrf": "nope", "action": "pause", "id": [str(b)]})
    assert r.status_code == 400 and "Form expired" in r.text
    assert rows(client, "SELECT name FROM monitors WHERE paused=1") == [{"name": "Charlie"}]


def test_bulk_is_admin_only(client):  # noqa: F811
    setup_admin(client)
    a = add(client, "Alpha")
    t = as_viewer(client)
    assert client.post("/monitors/bulk", data={"csrf": t, "action": "pause", "id": [str(a)]}).status_code == 403
    assert rows(client, "SELECT paused FROM monitors") == [{"paused": 0}]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_app_js_parses():
    subprocess.run([shutil.which("node"), "--check", str(APP_JS)], check=True)  # nosec B603


def test_config_round_trip_keeps_the_order(client):  # noqa: F811
    setup_admin(client)
    db = client.app.state.db
    for name, pos in (("A", 2), ("B", 1)):
        client.portal.call(
            db.execute,
            "INSERT INTO monitors(name, type, config, created, position) VALUES(?, 'push', '{}', 0, ?)",
            (name, pos),
        )
    y = client.get("/settings/export").content
    client.portal.call(db.execute, "DELETE FROM monitors")
    t = csrf(client.get("/settings").text)
    client.post("/settings/import", data={"csrf": t}, files={"file": ("c.yaml", y)})
    rows = client.portal.call(db.all, "SELECT name, position FROM monitors ORDER BY position")
    assert [(r["name"], r["position"]) for r in rows] == [("B", 1), ("A", 2)]
