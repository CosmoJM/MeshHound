"""T-313: two-step sign-in (TOTP), the admin requirement and resets, personal alert targets, and the migration."""

import html
import re
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from meshhound import auth, notify, totp
from meshhound import db as dbmod
from meshhound.__main__ import main
from meshhound.db import DB
from meshhound.web.app import COOKIE, create_app
from tests.test_escalation import down, h, outbox  # noqa: F401
from tests.test_web import csrf, setup_admin

PASSWORD = "correct horse"
RFC_KEY = b"12345678901234567890"  # RFC 6238 appendix B, SHA-1


@pytest.mark.parametrize(
    ("t", "code"),
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1111111111, "14050471"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
        (20000000000, "65353130"),
    ],
)
def test_rfc_6238_vectors(t, code):
    assert totp.hotp(RFC_KEY, t // totp.STEP, digits=8) == code


def test_match_allows_one_step_of_drift_and_no_reuse():
    secret = totp.new_secret()
    key, now = totp.key_of(secret), 1_700_000_000.0
    step = int(now // 30)
    assert totp.match(secret, totp.hotp(key, step), now) == step
    assert totp.match(secret, totp.hotp(key, step - 1), now) == step - 1
    assert totp.match(secret, totp.hotp(key, step + 1)[:3] + " " + totp.hotp(key, step + 1)[3:], now) == step + 1
    assert totp.match(secret, totp.hotp(key, step - 2), now) is None
    assert totp.match(secret, totp.hotp(key, step), now, last=step) is None  # used already
    assert totp.match(secret, "12345", now) is None and totp.match(secret, "abcdef", now) is None
    assert totp.key_of(totp.grouped(secret)) == key


def test_uri_and_recovery_codes():
    assert totp.uri("ABCD", "ops admin", "MeshHound") == (
        "otpauth://totp/MeshHound%3Aops%20admin?secret=ABCD&issuer=MeshHound&digits=6&period=30"
    )
    codes = totp.new_recovery_codes()
    assert len(set(codes)) == 10 and all(re.fullmatch(r"[a-z2-7]{5}-[a-z2-7]{5}", c) for c in codes)
    assert totp.hash_recovery(codes[0].upper().replace("-", " ")) == totp.hash_recovery(codes[0])


# --- the web flow -------------------------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        yield c


def now_code(secret: str, ahead: int = 0) -> str:
    return totp.hotp(totp.key_of(secret), int(time.time() // totp.STEP) + ahead)


def turn_on(c) -> tuple[str, list[str]]:
    """Two-step on for whoever is logged in: (the secret, the recovery codes)."""
    t = csrf(c.get("/account").text)
    page = c.post("/account/2fa", data={"csrf": t, "do": "start", "current": PASSWORD}).text
    secret = html.unescape(re.search(r'id="f-key" class="mono" value="([^"]+)"', page).group(1)).replace(" ", "")
    assert "otpauth://totp/MeshHound%3A" in page and "&amp;issuer=MeshHound" in page
    bad = html.unescape(c.post("/account/2fa", data={"csrf": t, "do": "confirm", "code": "000000"}).text)
    assert "That code didn't match" in bad
    page = c.post("/account/2fa", data={"csrf": t, "do": "confirm", "code": now_code(secret)}).text
    codes = re.findall(r"<li>([a-z2-7]{5}-[a-z2-7]{5})</li>", page)
    assert len(codes) == 10
    return secret, codes


def password_step(c, username="admin"):
    c.cookies.clear()
    r = c.post("/login", data={"username": username, "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303
    return r


def code_step(c, code):
    return c.post("/login/code", data={"code": code}, follow_redirects=False)


def events(c) -> str:
    return html.unescape(c.get("/events").text)


def test_login_needs_the_code_once_two_step_is_on(client):
    secret, codes = turn_on(client)
    r = password_step(client)
    assert r.headers["location"] == "/login/code" and COOKIE not in r.cookies
    assert client.get("/", follow_redirects=False).headers["location"] == "/login?next=/"  # half logged in only
    assert "Code from your authenticator app" in client.get("/login/code").text
    assert "isn't right" in html.unescape(code_step(client, "123456").text)
    code = now_code(secret, 1)  # the one used to turn it on can't be used again
    r = code_step(client, code)
    assert r.status_code == 303 and r.headers["location"] == "/" and COOKIE in r.cookies
    password_step(client)
    assert "isn't right, or was already used" in html.unescape(code_step(client, code).text)  # each code works once
    assert code_step(client, codes[0].upper()).status_code == 303  # a recovery code, in any case
    password_step(client)
    assert "already used" in code_step(client, codes[0]).text
    assert code_step(client, codes[1]).status_code == 303
    log = events(client)
    assert "admin turned on two-step sign-in" in log and "logged in with a recovery code (8 left)" in log
    assert "wrong two-step code for 'admin'" in log
    assert secret not in log and not any(c in log for c in codes)


def test_the_half_login_expires(client, tmp_path):
    turn_on(client)
    password_step(client)
    with sqlite3.connect(tmp_path / "w.db") as con:
        con.execute("UPDATE login_pending SET expires=?", (time.time() - 1,))
    r = client.get("/login/code", follow_redirects=False)
    assert r.headers["location"] == "/login"
    assert code_step(client, "123456").headers["location"] == "/login"


def test_wrong_codes_are_throttled_like_passwords(client):
    secret, _ = turn_on(client)
    password_step(client)
    for _ in range(auth.IP_LIMIT - 1):
        code_step(client, "000000")
    password_step(client)  # the right password doesn't clear the count while the code is still to come
    code_step(client, "000000")
    assert "Too many wrong codes: wait 5 minutes." in code_step(client, now_code(secret, 1)).text
    r = client.post("/login", data={"username": "admin", "password": PASSWORD})
    assert "Too many wrong passwords" in r.text  # one count for both steps


def test_turning_off_and_new_codes_need_the_password(client):
    turn_on(client)
    login_with(client)
    t = csrf(client.get("/account").text)
    r = client.post("/account/2fa", data={"csrf": t, "do": "off", "current": "wrong one!"})
    assert "current password is wrong" in r.text
    r = client.post("/account/2fa", data={"csrf": t, "do": "codes", "current": PASSWORD})
    assert len(re.findall(r"<li>[a-z2-7]{5}-[a-z2-7]{5}</li>", r.text)) == 10
    assert (
        "Two-step sign-in is off."
        in client.post("/account/2fa", data={"csrf": t, "do": "off", "current": PASSWORD}).text
    )
    assert password_step(client).headers["location"] == "/"


def login_with(c, username="admin"):
    """Log in through both steps (the code one step ahead, so it is never the one just used)."""
    secret = c.portal.call(c.app.state.db.one, "SELECT totp_secret FROM users WHERE username=?", (username,))
    password_step(c, username)
    plain = c.app.state.db.vault.open(secret["totp_secret"])
    for ahead in (1, 0):
        if code_step(c, now_code(plain, ahead)).status_code == 303:
            return
    raise AssertionError("couldn't log in")


def test_admins_can_be_required_to_use_it(client):
    t = csrf(client.get("/account").text)
    client.post("/users/new", data={"csrf": t, "username": "second", "password": PASSWORD, "role": "admin"})
    r = client.post("/users/two-step", data={"csrf": t, "admin_two_step": "on"})
    assert "for your own account first" in r.text
    _, codes = turn_on(client)
    login_with(client)
    t = csrf(client.get("/account").text)
    client.post("/users/two-step", data={"csrf": t, "admin_two_step": "on"})
    password_step(client, "second")
    r = client.get("/alerts", follow_redirects=False)
    assert r.headers["location"] == "/account#two-step"
    assert "must turn this on" in client.get("/account").text
    t2 = csrf(client.get("/account").text)
    r = client.post("/monitors/new", data={"csrf": t2, "type": "push", "name": "x"}, follow_redirects=False)
    assert r.headers["location"] == "/account#two-step"  # no changes either
    assert client.get("/api/monitors").status_code == 403  # nor reading through the API with that session
    turn_on(client)
    assert client.get("/alerts").status_code == 200
    r = client.post("/account/2fa", data={"csrf": t2, "do": "off", "current": PASSWORD})
    assert "must keep two-step" in r.text
    # the first admin resets the second's (a lost phone); it is logged
    password_step(client)
    code_step(client, codes[0])
    t = csrf(client.get("/account").text)
    uid = client.portal.call(client.app.state.db.one, "SELECT id FROM users WHERE username='second'")["id"]
    assert "Two-step sign-in is off for second" in client.post(f"/users/{uid}/reset2fa", data={"csrf": t}).text
    assert "admin turned off two-step sign-in for 'second'" in events(client)


def test_command_line_reset(tmp_path, monkeypatch, capsys):
    async def setup():
        db = DB(str(tmp_path / "meshhound.db"))
        await db.open()
        try:
            uid = await auth.create_user(db, "admin", PASSWORD, "admin")
            secret = await auth.start_two_step(db, uid)
            assert await auth.confirm_two_step(db, uid, now_code(secret))
        finally:
            await db.close()

    import asyncio

    asyncio.run(setup())
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "")
    assert main(["--data", str(tmp_path), "reset-password", "admin"]) == 1  # without the flag a password is needed
    assert main(["--data", str(tmp_path), "reset-password", "--reset-2fa", "admin"]) == 0
    with sqlite3.connect(tmp_path / "meshhound.db") as con:
        assert con.execute("SELECT totp_on, totp_secret FROM users").fetchone() == (0, "")
        log = [r[0] for r in con.execute("SELECT text FROM events")]
    assert "two-step sign-in for 'admin' turned off from the command line" in log
    assert not any("password for" in x for x in log)  # the password was kept
    capsys.readouterr()


# --- personal alert targets ---------------------------------------------------------------------------------


def test_personal_target_on_the_account_page(client, monkeypatch):
    async def check_url(url):
        return (url.startswith("ntfy://"), notify.UNKNOWN_URL)

    monkeypatch.setattr(notify, "check_url", check_url)
    t = csrf(client.get("/account").text)
    assert "Pick your node" in client.post("/account/notify", data={"csrf": t, "do": "save", "kind": "mesh_dm"}).text
    bad = client.post("/account/notify", data={"csrf": t, "do": "save", "kind": "apprise", "url": "nope"})
    assert "Apprise recognises" in bad.text
    url = "ntfy://ntfy.example.com/secret-topic-123"
    page = client.post("/account/notify", data={"csrf": t, "do": "save", "kind": "apprise", "url": url}).text
    assert "Saved:" in page and "secret-topic-123" not in page
    alerts = client.get("/alerts").text
    assert "admin (their own alerts)" in alerts and "admin (personal)" not in alerts  # an on-call choice only
    assert "secret-topic-123" not in events(client)
    assert "Removed." in client.post("/account/notify", data={"csrf": t, "do": "delete"}).text


async def test_personal_target_hears_only_on_call_reminders(h):  # noqa: F811
    uid = await auth.create_user(h.db, "oncall", PASSWORD)
    shared = await h.db.execute(
        "INSERT INTO targets(name, kind, config, created) VALUES('Ops', 'mesh_channel', '{\"channel_idx\": 1}', 0)"
    )
    mine = await h.db.execute(
        "INSERT INTO targets(name, kind, config, owner, created) VALUES('oncall (personal)', 'mesh_dm', ?, ?, 0)",
        ('{"contact": "' + "ab" * 32 + '"}', uid),
    )
    await h.db.set_setting("escalation_minutes", 30)
    await h.db.set_setting("escalation_targets", [mine])
    _, t0 = await down(h)
    assert await h.escalate(t0 + 31 * 60) == 2
    assert sorted(t for t, _, _ in await outbox(h)) == [shared, mine]
    await h.db.set_setting("escalation_targets", [])
    await h.db.execute("DELETE FROM outbox")
    assert await h.escalate(t0 + 61 * 60) == 1  # not on call: only the shared target
    assert await h.webhook_message("hello") == 1  # webhooks don't reach it either
    assert {t for t, _, _ in await outbox(h)} == {shared}


async def test_the_first_alert_skips_personal_targets(h):  # noqa: F811
    uid = await auth.create_user(h.db, "oncall", PASSWORD)
    await h.db.execute(
        "INSERT INTO targets(name, kind, config, owner, created) VALUES('mine', 'apprise', '{}', ?, 0)", (uid,)
    )
    from meshhound.monitors import Result
    from tests.test_core import add_monitor, add_target, mon

    shared = await add_target(h.db)
    m = await mon(h.db, await add_monitor(h.db, "NAS"))
    await h.record(m, Result(True))
    await h.record(m, Result(False, msg="refused"))
    await h.flush_alerts()
    assert {t for t, _, _ in await outbox(h)} == {shared}


# --- migration ----------------------------------------------------------------------------------------------


async def test_upgrade_from_v0_1_1(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    try:
        await old.execute("INSERT INTO users(username, pw_hash, role, created) VALUES('admin', 'x', 'admin', 0)")
        await old.execute("INSERT INTO targets(name, kind, created) VALUES('Ops', 'mesh_channel', 0)")
    finally:
        await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert await new.one("SELECT totp_on, totp_secret, recovery FROM users") == {
            "totp_on": 0,
            "totp_secret": "",
            "recovery": "[]",
        }
        assert await new.one("SELECT owner FROM targets") == {"owner": None}
        assert await new.all("SELECT * FROM login_pending") == []
        await new.execute("DELETE FROM users")  # personal targets go with their owner
    finally:
        await new.close()


def test_a_non_admin_personal_target_cant_reach_this_network(client, monkeypatch):
    from meshhound import auth

    async def check_url(url):
        return True, ""

    monkeypatch.setattr(notify, "check_url", check_url)
    client.portal.call(auth.create_user, client.app.state.db, "viewer", "correct horse", "user")
    client.cookies.clear()
    client.post("/login", data={"username": "viewer", "password": "correct horse"})
    t = csrf(client.get("/account").text)
    for url in ("json://127.0.0.1:8123/api/services/lock/unlock", "form://192.168.1.1/apply.cgi"):
        r = client.post("/account/notify", data={"csrf": t, "do": "save", "kind": "apprise", "url": url})
        assert "is on this network" in r.text
    assert client.portal.call(client.app.state.db.all, "SELECT * FROM targets") == []
