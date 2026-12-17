"""T-216: login throttling per address and per username, kept in the database, using the real client address."""

import html
import re
import sqlite3
import time

from fastapi.testclient import TestClient

from meshhound import auth
from meshhound import db as dbmod
from meshhound.db import DB
from meshhound.web.app import create_app
from tests.test_web import csrf, setup_admin

GOOD = "correct horse"


def app(tmp_path):
    # trust X-Forwarded-For from the test client, as from a reverse proxy, to try from many addresses
    return create_app(str(tmp_path / "w.db"), str(tmp_path), forwarded_allow_ips="*")


def try_login(c, user, pw, ip="192.168.1.50"):
    c.cookies.clear()
    return c.post("/login", data={"username": user, "password": pw}, headers={"X-Forwarded-For": ip})


def failures(tmp_path) -> list[tuple[str]]:
    with sqlite3.connect(tmp_path / "w.db") as con:
        return con.execute("SELECT key FROM login_failures ORDER BY ts").fetchall()


def test_one_address_is_slowed_down_whatever_the_username(tmp_path):
    with TestClient(app(tmp_path)) as c:
        setup_admin(c)
        for i in range(auth.IP_LIMIT):
            assert "Wrong username or password." in try_login(c, f"guess{i}", "nope nope").text
        r = try_login(c, "admin", GOOD)
        assert "Too many wrong passwords: wait 5 minutes." in r.text
        assert "Wrong username" not in try_login(c, "admin", GOOD, ip="192.168.1.51").text  # another address is fine
        events = html.unescape(c.get("/events").text)
        assert "failed login for an unknown username from 192.168.1.50" in events  # it may be a password
        assert "guess0" not in events


def test_one_username_is_locked_whatever_the_address(tmp_path):
    with TestClient(app(tmp_path)) as c:
        setup_admin(c)
        admin_cookie = dict(c.cookies)
        for i in range(auth.USER_LIMIT):
            try_login(c, "Admin", "nope nope", ip=f"192.168.1.{100 + i}")  # names are matched without case
        r = try_login(c, "admin", GOOD, ip="192.168.1.200")
        assert "Too many wrong passwords: wait 15 minutes." in r.text
        c.cookies.clear()
        c.cookies.update(admin_cookie)  # sessions that were already open keep working
        events = html.unescape(c.get("/events").text)
        assert "too many wrong passwords for 'Admin': locked for up to 15 minutes" in events
        assert events.count("locked for up to") == 1


def test_counts_survive_a_restart(tmp_path):
    with TestClient(app(tmp_path)) as c:
        setup_admin(c)
        for _ in range(auth.IP_LIMIT):
            try_login(c, "admin", "nope nope")
    with TestClient(app(tmp_path)) as c:
        assert "Too many wrong passwords" in try_login(c, "admin", GOOD).text


def test_a_good_login_clears_the_counts(tmp_path):
    with TestClient(app(tmp_path)) as c:
        setup_admin(c)
        for _ in range(auth.IP_LIMIT - 1):
            try_login(c, "admin", "nope nope")
        assert len(failures(tmp_path)) == 2 * (auth.IP_LIMIT - 1)  # one row per address, one per username
        assert "Wrong username" not in try_login(c, "admin", GOOD).text
        assert failures(tmp_path) == []
        assert "Wrong username or password." in try_login(c, "admin", "nope nope").text  # a fresh start


def test_a_new_password_lifts_the_lock(tmp_path):
    with TestClient(app(tmp_path)) as c:
        setup_admin(c)
        page = c.get("/users").text
        c.post("/users/new", data={"csrf": csrf(page), "username": "kid", "password": GOOD, "role": "user"})
        admin_cookie = dict(c.cookies)
        for i in range(auth.USER_LIMIT):
            try_login(c, "kid", "nope nope", ip=f"192.168.1.{100 + i}")
        assert "Too many" in try_login(c, "kid", GOOD, ip="192.168.1.200").text
        c.cookies.clear()
        c.cookies.update(admin_cookie)
        page = c.get("/users").text
        uid = re.findall(r'action="/users/(\d+)/password"', page)[-1]  # listed by name: kid is last
        assert (
            "Password changed."
            in c.post(f"/users/{uid}/password", data={"csrf": csrf(page), "password": "new horse battery"}).text
        )
        assert "Wrong username" not in try_login(c, "kid", "new horse battery", ip="192.168.1.201").text


async def test_wait_time_and_pruning(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    now = time.time()
    for age in (290, 200, 100, 50, 40, 30, 20, 10):  # 8 failures from one address in the last 5 minutes
        await db.execute("INSERT INTO login_failures(key, ts) VALUES('ip:192.168.1.9', ?)", (now - age,))
    wait = await auth.login_wait(db, "192.168.1.9", "someone")
    assert 9 <= wait <= 12  # the oldest one ages out in about 10 s
    assert await auth.login_wait(db, "192.168.1.10", "someone") == 0
    await db.execute("INSERT INTO login_failures(key, ts) VALUES('ip:192.168.1.9', ?)", (now - 2 * 86400,))
    await db.prune(90)
    assert (await db.one("SELECT COUNT(*) n FROM login_failures"))["n"] == 8
    await db.close()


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
    assert await auth.login_wait(new, "192.168.1.9", "admin") == 0
    await new.close()


def test_guesses_from_elsewhere_dont_lock_out_a_browser_that_logged_in_before(tmp_path):
    with TestClient(app(tmp_path)) as c:
        setup_admin(c)
        device = c.cookies.get("mh_device")
        assert device
        for i in range(auth.USER_LIMIT):
            try_login(c, "admin", "nope nope", ip=f"192.168.1.{100 + i}")
        assert "Too many wrong passwords" in try_login(c, "admin", GOOD, ip="192.168.1.200").text  # a new browser
        c.cookies.clear()
        c.cookies.set("mh_device", "0" * 32)  # a made-up mark doesn't help
        r = c.post("/login", data={"username": "admin", "password": GOOD}, headers={"X-Forwarded-For": "10.0.0.6"})
        assert "Too many wrong passwords" in r.text
        c.cookies.clear()
        c.cookies.set("mh_device", device)
        r = c.post("/login", data={"username": "admin", "password": GOOD}, headers={"X-Forwarded-For": "10.0.0.5"})
        assert "Too many wrong passwords" not in r.text and "Wrong username" not in r.text  # the admin's browser


def test_guessing_the_current_password_ends_the_session(tmp_path):
    with TestClient(app(tmp_path)) as c:
        setup_admin(c)
        for _ in range(auth.CURRENT_LIMIT - 1):
            page = c.get("/account").text
            r = c.post(
                "/account",
                data={"csrf": csrf(page), "current": "nope nope", "password": "x" * 12, "password2": "x" * 12},
            )
            assert "current password is wrong" in r.text
        page = c.get("/account").text
        c.post(
            "/account", data={"csrf": csrf(page), "current": "nope nope", "password": "x" * 12, "password2": "x" * 12}
        )
        r = c.get("/account", follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"]  # logged out
