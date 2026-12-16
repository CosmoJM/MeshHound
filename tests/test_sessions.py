"""T-215: the account page lists your sessions and logs out others; admins can log a user out everywhere."""

import html
import re
import time

import pytest
from fastapi.testclient import TestClient

from meshhound import auth
from meshhound import db as dbmod
from meshhound.db import DB
from meshhound.web.app import COOKIE, create_app
from tests.test_web import csrf, setup_admin

FIREFOX = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"
PHONE = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36"
PASSWORD = "correct horse"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        yield c


def login(c, username="admin", agent=FIREFOX) -> str:
    c.cookies.clear()
    r = c.post("/login", data={"username": username, "password": PASSWORD}, headers={"User-Agent": agent})
    assert r.status_code == 200 and "Wrong username" not in r.text
    return c.cookies[COOKIE]


def use(c, token):
    c.cookies.clear()
    c.cookies.set(COOKIE, token)


def logged_in(c, token) -> bool:
    use(c, token)
    return c.get("/account", follow_redirects=False).status_code == 200


def sids(page: str) -> list[int]:
    return [int(x) for x in re.findall(r'name="end" value="(\d+)"', page)]


def test_describe_agent():
    assert auth.describe_agent(FIREFOX) == "Firefox on Linux"
    assert auth.describe_agent(PHONE) == "Chrome on Android"
    ios = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Safari/604.1"
    assert auth.describe_agent(ios) == "Safari on iPhone"
    assert auth.describe_agent("curl/8.5.0") == "curl/8.5.0"
    assert auth.describe_agent("") == "Unknown browser"


def test_account_lists_sessions_and_logs_out_the_others(client):
    a = login(client, agent=FIREFOX)
    b = login(client, agent=PHONE)
    use(client, a)
    page = client.get("/account").text
    assert "Firefox on Linux" in page and "Chrome on Android" in page and "this one" in page
    assert "testclient" in page  # the address each session came from
    assert len(sids(page)) == 3  # setup's session too
    assert a not in page and b not in page  # tokens never shown
    r = client.post("/account/sessions", data={"csrf": csrf(page), "end": "others"})
    assert "Logged out 2 other session(s)." in r.text
    assert logged_in(client, a) and not logged_in(client, b)
    use(client, a)
    page = client.get("/account").text
    assert len(sids(page)) == 1 and "Log out all others" not in page
    r = client.post("/account/sessions", data={"csrf": csrf(page), "end": "others"})
    assert "No other sessions were open." in r.text


def test_log_out_one_session_or_this_one(client):
    a = login(client)
    b = login(client, agent=PHONE)
    use(client, a)
    page = client.get("/account").text
    mine = sids(page)
    b_sid = mine[0]  # most recently used first: b logged in last
    r = client.post("/account/sessions", data={"csrf": csrf(page), "end": str(b_sid)})
    assert "Session logged out." in r.text and not logged_in(client, b) and logged_in(client, a)
    use(client, a)
    page = client.get("/account").text
    this = re.search(r'value="(\d+)"><button class="ghost" aria-label="Log out Firefox', page)
    r = client.post("/account/sessions", data={"csrf": csrf(page), "end": "junk"})
    assert "Pick a session" in r.text
    r = client.post("/account/sessions", data={"csrf": csrf(page), "end": this.group(1)}, follow_redirects=False)
    assert r.headers["location"] == "/login" and not logged_in(client, a)


def test_cant_end_someone_elses_session(client):
    page = client.get("/users").text
    client.post("/users/new", data={"csrf": csrf(page), "username": "kid", "password": PASSWORD, "role": "user"})
    kid = login(client, "kid", PHONE)
    kid_sid = sids(client.get("/account").text)[0]
    admin = login(client)
    use(client, admin)
    page = client.get("/account").text
    r = client.post("/account/sessions", data={"csrf": csrf(page), "end": str(kid_sid)})
    assert "That session had already ended." in r.text
    assert logged_in(client, kid)


def test_admin_logs_a_user_out_everywhere(client):
    page = client.get("/users").text
    client.post("/users/new", data={"csrf": csrf(page), "username": "kid", "password": PASSWORD, "role": "user"})
    k1, k2 = login(client, "kid", PHONE), login(client, "kid", FIREFOX)
    admin = login(client)
    use(client, admin)
    page = client.get("/users").text
    assert "2 sessions" in page and "Log out everywhere" in page
    uid = re.search(r'action="/users/(\d+)/logout" data-confirm="Log kid out', page).group(1)
    r = client.post(f"/users/{uid}/logout", data={"csrf": csrf(page)})
    assert "Logged kid out of 2 session(s)." in r.text
    assert not logged_in(client, k1) and not logged_in(client, k2) and logged_in(client, admin)
    use(client, admin)
    assert "logged 'kid' out everywhere (2 session(s))" in html.unescape(client.get("/events").text)
    # kid can't do it: admins only
    k3 = login(client, "kid", PHONE)
    use(client, k3)
    me = client.get("/account").text
    assert client.post(f"/users/{uid}/logout", data={"csrf": csrf(me)}).status_code == 403
    # an admin logging themselves out everywhere lands on the login page
    use(client, admin)
    page = client.get("/users").text
    own = re.search(r'action="/users/(\d+)/logout" data-confirm="Log admin out', page).group(1)
    r = client.post(f"/users/{own}/logout", data={"csrf": csrf(page)}, follow_redirects=False)
    assert r.headers["location"] == "/login" and not logged_in(client, admin)


async def test_last_used_is_written_at_most_every_few_minutes(tmp_path):
    db = DB(str(tmp_path / "s.db"))
    await db.open()
    uid = await auth.create_user(db, "a", PASSWORD, "admin")
    token = await auth.new_session(db, uid, "192.168.1.20", FIREFOX)
    row = await db.one("SELECT * FROM sessions WHERE token=?", (token,))
    assert (
        row["ip"] == "192.168.1.20"
        and row["agent"] == FIREFOX
        and row["last_seen"] == pytest.approx(time.time(), abs=5)
    )
    first = row["last_seen"]
    await auth.session_user(db, token)
    assert (await db.one("SELECT last_seen FROM sessions WHERE token=?", (token,)))["last_seen"] == first
    await db.execute("UPDATE sessions SET last_seen=? WHERE token=?", (first - auth.SEEN_EVERY - 1, token))
    await auth.session_user(db, token)
    assert (await db.one("SELECT last_seen FROM sessions WHERE token=?", (token,)))["last_seen"] == pytest.approx(
        time.time(), abs=5
    )
    assert (await auth.list_sessions(db, uid))[0]["browser"] == "Firefox on Linux"
    await db.close()


async def test_upgrade_from_v0_1_1_keeps_sessions(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    uid = await auth.create_user(old, "a", PASSWORD, "admin")
    now = time.time()
    await old.execute(
        "INSERT INTO sessions(token, user_id, csrf, created, expires) VALUES('old-token', ?, 'c', ?, ?)",
        (uid, now, now + 86400),
    )
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
    assert (await auth.session_user(new, "old-token"))["username"] == "a"  # still logged in
    (s,) = await auth.list_sessions(new, uid)
    assert s["ip"] == "" and s["browser"] == "Unknown browser" and s["last_seen"] is not None
    await new.close()
