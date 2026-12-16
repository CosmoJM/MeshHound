"""Route security matrix: every route the app registers is classified, and each class behaves as promised.

Adding a route without adding it to ROUTES fails test_every_route_is_classified.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route

from meshhound.web.app import COOKIE, create_app

PUBLIC = "public"  # anyone, no session
TOKEN = "token"  # no session; a secret token in the URL or a header
USER = "user"  # any logged-in account
CHAT = "chat"  # logged in and allowed to chat (admins always are)
ADMIN = "admin"  # admins only
API = "api"  # any logged-in account, or a read-only API token (GET only); anonymous gets 401, not the login page
SESSION = (USER, CHAT, ADMIN, API)

# (method, path template) -> (access, sample paths). {mid} {tid} {uid} {wid} {token} {snap} {tok} {node} are filled from the
# World below.
# The static mount is listed as ("MOUNT", prefix).
ROUTES: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {
    ("MOUNT", "/static"): (PUBLIC, ("/static/style.css",)),
    ("GET", "/healthz"): (PUBLIC, ("/healthz",)),
    ("GET", "/manifest.webmanifest"): (PUBLIC, ("/manifest.webmanifest",)),
    ("GET", "/sw.js"): (PUBLIC, ("/sw.js",)),
    ("GET", "/offline"): (PUBLIC, ("/offline",)),
    ("GET", "/setup"): (PUBLIC, ("/setup",)),
    ("POST", "/setup"): (PUBLIC, ("/setup",)),
    ("GET", "/login"): (PUBLIC, ("/login",)),
    ("POST", "/login"): (PUBLIC, ("/login",)),
    ("GET", "/login/code"): (PUBLIC, ("/login/code",)),  # without a pending login it sends you back to /login
    ("POST", "/login/code"): (PUBLIC, ("/login/code",)),
    ("GET", "/api/push/{token}"): (TOKEN, ("/api/push/{token}",)),
    ("POST", "/api/push/{token}"): (TOKEN, ("/api/push/{token}",)),
    ("POST", "/api/notify"): (TOKEN, ("/api/notify",)),
    ("POST", "/api/local/reload"): (TOKEN, ("/api/local/reload",)),  # loopback + local-api.json token; test_cli.py
    ("POST", "/logout"): (USER, ("/logout",)),
    ("GET", "/"): (USER, ("/",)),
    ("GET", "/api/status"): (API, ("/api/status",)),
    ("GET", "/api/monitors"): (API, ("/api/monitors",)),
    ("GET", "/api/monitors/{mid}"): (API, ("/api/monitors/{mid}",)),
    ("GET", "/api/incidents"): (API, ("/api/incidents", "/api/incidents?since=0&limit=5")),
    ("GET", "/api/radio"): (API, ("/api/radio",)),
    ("GET", "/api/openapi.json"): (API, ("/api/openapi.json",)),
    ("GET", "/metrics"): (API, ("/metrics",)),  # in the default mode; test_api.py covers off and open
    ("GET", "/api/docs"): (USER, ("/api/docs",)),  # a page: a login, never a token
    ("GET", "/monitors/{mid}"): (USER, ("/monitors/{mid}",)),
    ("GET", "/radio"): (USER, ("/radio",)),
    ("GET", "/nodes"): (USER, ("/nodes",)),
    ("GET", "/nodes/map"): (USER, ("/nodes/map",)),
    ("GET", "/nodes/{key}"): (USER, ("/nodes/{node}",)),
    ("GET", "/maintenance"): (USER, ("/maintenance",)),
    ("GET", "/incidents"): (USER, ("/incidents",)),
    ("GET", "/account"): (USER, ("/account",)),
    ("POST", "/account"): (USER, ("/account",)),
    ("POST", "/account/sessions"): (USER, ("/account/sessions",)),
    ("POST", "/account/2fa"): (USER, ("/account/2fa",)),
    ("POST", "/account/notify"): (USER, ("/account/notify",)),
    ("POST", "/account/push"): (USER, ("/account/push",)),
    ("GET", "/chat"): (CHAT, ("/chat",)),
    ("GET", "/api/chat"): (CHAT, ("/api/chat",)),
    ("POST", "/chat/send"): (CHAT, ("/chat/send",)),
    ("POST", "/chat/login"): (CHAT, ("/chat/login",)),
    ("GET", "/monitors/new"): (ADMIN, ("/monitors/new",)),
    ("POST", "/monitors/new"): (ADMIN, ("/monitors/new",)),
    ("POST", "/monitors/order"): (ADMIN, ("/monitors/order",)),
    ("POST", "/monitors/bulk"): (ADMIN, ("/monitors/bulk",)),
    ("GET", "/monitors/{mid}/edit"): (ADMIN, ("/monitors/{mid}/edit",)),
    ("POST", "/monitors/{mid}/edit"): (ADMIN, ("/monitors/{mid}/edit",)),
    ("POST", "/monitors/{mid}/{action}"): (
        ADMIN,
        (
            "/monitors/{mid}/delete",
            "/monitors/{mid}/pause",
            "/monitors/{mid}/resume",
            "/monitors/{mid}/check",
            "/monitors/{mid}/ack",
            "/monitors/{mid}/mute",
            "/monitors/{mid}/unmute",
        ),
    ),
    ("POST", "/maintenance/new"): (ADMIN, ("/maintenance/new",)),
    ("POST", "/maintenance/{wid}/{action}"): (ADMIN, ("/maintenance/{wid}/delete", "/maintenance/{wid}/end")),
    ("GET", "/alerts"): (ADMIN, ("/alerts",)),
    ("POST", "/alerts/settings"): (ADMIN, ("/alerts/settings",)),
    ("POST", "/targets/new"): (ADMIN, ("/targets/new",)),
    ("POST", "/targets/preview"): (ADMIN, ("/targets/preview",)),
    ("POST", "/targets/{tid}/{action}"): (
        ADMIN,
        ("/targets/{tid}/edit", "/targets/{tid}/delete", "/targets/{tid}/test", "/targets/{tid}/reveal"),
    ),
    ("GET", "/setup/{step}"): (ADMIN, tuple(f"/setup/{s}" for s in ("radio", "channel", "target", "monitors", "done"))),
    ("POST", "/setup/{step}"): (
        ADMIN,
        tuple(f"/setup/{s}" for s in ("radio", "channel", "target", "monitors", "done")),
    ),
    ("POST", "/radio/settings"): (ADMIN, ("/radio/settings",)),
    ("POST", "/nodes/map/tiles"): (ADMIN, ("/nodes/map/tiles",)),
    ("POST", "/nodes/{key}/neighbours"): (ADMIN, ("/nodes/{node}/neighbours",)),
    ("POST", "/radio/{action}"): (ADMIN, ("/radio/advert", "/radio/refresh", "/radio/channel", "/radio/unpair")),
    ("POST", "/radio/node/name"): (ADMIN, ("/radio/node/name",)),
    ("POST", "/radio/node/power"): (ADMIN, ("/radio/node/power",)),
    ("POST", "/radio/node/position"): (ADMIN, ("/radio/node/position",)),
    ("POST", "/radio/node/autoadd"): (ADMIN, ("/radio/node/autoadd",)),
    ("POST", "/radio/contacts/{key}/{action}"): (
        ADMIN,
        tuple(f"/radio/contacts/{{node}}/{a}" for a in ("add", "remove", "reset", "discover", "trace")),
    ),
    ("GET", "/events"): (ADMIN, ("/events",)),
    ("GET", "/audit"): (ADMIN, ("/audit",)),
    ("GET", "/audit.csv"): (ADMIN, ("/audit.csv",)),
    ("POST", "/users/two-step"): (ADMIN, ("/users/two-step",)),
    ("GET", "/users"): (ADMIN, ("/users",)),
    ("POST", "/users/new"): (ADMIN, ("/users/new",)),
    ("POST", "/users/{uid}/{action}"): (
        ADMIN,
        ("/users/{uid}/delete", "/users/{uid}/password", "/users/{uid}/logout", "/users/{uid}/reset2fa"),
    ),
    ("GET", "/settings"): (ADMIN, ("/settings",)),
    ("POST", "/settings/general"): (ADMIN, ("/settings/general",)),
    ("POST", "/settings/webhook-token"): (ADMIN, ("/settings/webhook-token",)),
    ("POST", "/settings/mqtt"): (ADMIN, ("/settings/mqtt",)),
    ("POST", "/settings/mqtt/test"): (ADMIN, ("/settings/mqtt/test",)),
    ("POST", "/settings/metrics"): (ADMIN, ("/settings/metrics",)),
    ("POST", "/settings/api-tokens/new"): (ADMIN, ("/settings/api-tokens/new",)),
    ("POST", "/settings/api-tokens/{tid}/revoke"): (ADMIN, ("/settings/api-tokens/{tok}/revoke",)),
    ("POST", "/settings/import-kuma"): (ADMIN, ("/settings/import-kuma",)),
    ("GET", "/settings/export"): (ADMIN, ("/settings/export",)),
    ("POST", "/settings/import"): (ADMIN, ("/settings/import",)),
    ("POST", "/settings/backups"): (ADMIN, ("/settings/backups",)),
    ("POST", "/settings/backups/snapshot"): (ADMIN, ("/settings/backups/snapshot",)),
    ("GET", "/settings/backups/{name}"): (ADMIN, ("/settings/backups/{snap}",)),
    ("POST", "/settings/backups/{name}/restore"): (ADMIN, ("/settings/backups/{snap}/restore",)),
    ("POST", "/settings/backup"): (ADMIN, ("/settings/backup",)),
    ("POST", "/settings/restore"): (ADMIN, ("/settings/restore",)),
}

SAMPLE_ACCESS = {(m if m != "MOUNT" else "GET", s): a for (m, _), (a, samples) in ROUTES.items() for s in samples}
# GET routes that may change state on purpose (push heartbeats are GET-or-POST, as in Uptime Kuma).
GET_MAY_WRITE = {("GET", "/api/push/{token}")}
# Which access classes each logged-in role may use.
ALLOWED = {"viewer": {USER, API}, "chatter": {USER, CHAT, API}, "admin": {USER, CHAT, ADMIN, API}}
# Config tables a read-only request must leave alone (check results and logs are written by the hub on its own).
CONFIG_TABLES = ("users", "sessions", "monitors", "targets", "settings", "outbox", "mesh_messages")
PASSWORD = "correct horse"


# Known app bugs, one sample each, applied where noted. Strict xfail: delete the entry once the app is fixed.
KNOWN_BUGS: dict[tuple[str, str], str] = {}


def cases(*access: str, method: str | None = None, bugs: bool = False) -> list:
    """Concrete (method, sample) params for routes in the given access classes."""
    return [
        pytest.param(
            m if m != "MOUNT" else "GET",
            s,
            id=f"{m} {s}",
            marks=[pytest.mark.xfail(strict=True, reason=KNOWN_BUGS[m, s])] if bugs and (m, s) in KNOWN_BUGS else [],
        )
        for (m, _), (a, samples) in ROUTES.items()
        if a in access and (method is None or m == method)
        for s in samples
    ]


def app_routes(app) -> set[tuple[str, str]]:
    out = set()
    for r in app.routes:
        if isinstance(r, Mount):
            out.add(("MOUNT", r.path))
        elif isinstance(r, Route):
            out |= {(m, r.path) for m in r.methods - {"HEAD"}}
        else:
            raise AssertionError(f"unexpected route type {type(r).__name__} at {r.path}")
    return out


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@dataclass
class World:
    """A running app with one admin, two plain users, a push monitor and an alert target."""

    client: TestClient
    db_path: str
    ids: dict = field(default_factory=dict)
    sessions: dict = field(default_factory=dict)  # role -> (cookie, csrf)
    api_token: str = ""  # a read-only API token, shown once when it was made

    def call(self, method: str, path: str, who: str | None = None, csrf: str | None = None, **kw):
        self.client.cookies.clear()
        if who:
            self.client.cookies.set(COOKIE, self.sessions[who][0])
        if method == "POST":
            kw["data"] = {**kw.get("data", {}), **({"csrf": csrf} if csrf else {})}
        return self.client.request(method, path.format(**self.ids), follow_redirects=False, **kw)

    def login(self, who: str, username: str) -> None:
        self.client.cookies.clear()
        r = self.client.post("/login", data={"username": username, "password": PASSWORD}, follow_redirects=False)
        assert r.status_code == 303, r.text
        cookie = r.cookies[COOKIE]
        self.sessions[who] = (cookie, None)
        self.sessions[who] = (cookie, csrf_of(self.call("GET", "/account", who).text))

    def sql(self, query: str, args: tuple = ()) -> list[tuple]:
        with sqlite3.connect(self.db_path) as con:
            return con.execute(query, args).fetchall()

    def snapshot(self) -> dict[str, list]:
        return {t: sorted(self.sql(f"SELECT * FROM {t}"), key=repr) for t in CONFIG_TABLES}


def build_world(client: TestClient, db_path: str, plain_users: bool = True) -> World:
    w = World(client, db_path)
    r = client.post("/setup", data={"username": "admin", "password": PASSWORD, "password2": PASSWORD})
    assert r.status_code == 200
    w.login("admin", "admin")
    t = w.sessions["admin"][1]
    users = (("viewer", ""), ("chatter", "on")) if plain_users else (("viewer", ""),)
    for name, chat in users:
        w.call(
            "POST",
            "/users/new",
            "admin",
            t,
            data={"username": name, "password": PASSWORD, "role": "user", "can_chat": chat},
        )
    if plain_users:
        w.login("viewer", "viewer")
        w.login("chatter", "chatter")
    w.call("POST", "/monitors/new", "admin", t, data={"type": "push", "name": "Backup job", "interval": "60"})
    w.call("POST", "/targets/new", "admin", t, data={"kind": "mesh_channel", "name": "Ops", "channel_idx": "0"})
    w.call(
        "POST",
        "/maintenance/new",
        "admin",
        t,
        data={"name": "Backups", "kind": "weekly", "day_sun": "on", "start_time": "02:00", "end_time": "03:00"},
    )
    ((mid, token),) = w.sql("SELECT id, push_token FROM monitors")
    ((tid,),) = w.sql("SELECT id FROM targets")
    ((uid,),) = w.sql("SELECT id FROM users WHERE username='viewer'")
    ((wid,),) = w.sql("SELECT id FROM maintenance")
    r = w.call("POST", "/settings/api-tokens/new", "admin", t, data={"name": "Prometheus"})
    w.api_token = re.search(r"data-new-token>(mh_[^<]+)<", r.text).group(1)
    ((tok,),) = w.sql("SELECT id FROM api_tokens")
    w.call("POST", "/settings/backups/snapshot", "admin", t)
    (snap,) = os.listdir(os.path.join(os.path.dirname(db_path), "backups"))
    node = "ab" * 32  # a mesh node heard once, made up
    w.sql("INSERT INTO mesh_nodes(pubkey, name, type, first_heard, last_heard) VALUES(?, 'Hill', 2, 1, 1)", (node,))
    w.ids = {"mid": mid, "tid": tid, "uid": uid, "wid": wid, "token": token, "snap": snap, "tok": tok, "node": node}
    return w


def webhook_token(w: World) -> str:
    ((raw,),) = w.sql("SELECT value FROM settings WHERE key='webhook_token'")
    return json.loads(raw)


def is_csrf_refusal(r) -> bool:
    return r.status_code == 400 and "Form expired" in r.text


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    d = tmp_path_factory.mktemp("matrix")
    with TestClient(create_app(str(d / "m.db"), str(d))) as c:
        yield build_world(c, str(d / "m.db"))


@pytest.fixture
def fresh(tmp_path):
    """A throwaway world for requests that really change things."""
    with TestClient(create_app(str(tmp_path / "f.db"), str(tmp_path))) as c:
        yield build_world(c, str(tmp_path / "f.db"), plain_users=False)


@pytest.fixture(scope="module")
def empty(tmp_path_factory):
    """An app before first-run setup: no accounts at all."""
    d = tmp_path_factory.mktemp("empty")
    with TestClient(create_app(str(d / "e.db"), str(d))) as c:
        yield World(
            c,
            str(d / "e.db"),
            ids={"mid": 1, "tid": 1, "uid": 1, "wid": 1, "token": "x", "snap": "x", "tok": 1, "node": "ab" * 32},
        )


# --- the table matches the app ----------------------------------------------------------------------


def test_every_route_is_classified(world):
    routes = app_routes(world.client.app)
    assert routes - ROUTES.keys() == set(), "new route(s): add them to ROUTES with their access class"
    assert ROUTES.keys() - routes == set(), "ROUTES lists route(s) the app no longer has"


def test_only_get_and_post():
    assert {m for m, _ in ROUTES} <= {"GET", "POST", "MOUNT"}


def test_get_requests_change_nothing(world):
    """State changes go through POST (and so through CSRF); a GET never writes config."""
    before = world.snapshot()
    for (m, _), (access, samples) in ROUTES.items():
        if m in ("GET", "MOUNT") and (m, _) not in GET_MAY_WRITE:
            who = None if access in (PUBLIC, TOKEN) else "admin"
            for s in samples:
                assert world.call("GET", s, who).status_code < 400, s
    assert world.snapshot() == before


# --- anonymous ---------------------------------------------------------------------------------------


def answers_401(path: str) -> bool:
    """Scripts' routes answer 401 to anonymous requests instead of sending them to a login page."""
    return (path.startswith("/api/") and path != "/api/docs") or path == "/metrics"


def check_401(r, path: str) -> None:
    assert r.status_code == 401, r.text
    assert r.headers["www-authenticate"] == "Bearer"
    if path.startswith("/api/"):
        assert r.json()["detail"]


@pytest.mark.parametrize(("method", "path"), cases(*SESSION))
def test_anonymous_is_sent_to_login(world, method, path):
    """Pages and forms redirect to the login page; JSON routes (/api/*) and /metrics answer 401."""
    r = world.call(method, path)
    if answers_401(path):
        check_401(r, path)
    else:
        assert r.status_code == 303
        assert r.headers["location"] == "/login?next=" + path.format(**world.ids)


@pytest.mark.parametrize(("method", "path"), cases(*SESSION))
def test_anonymous_before_setup_is_sent_to_setup(empty, method, path):
    r = empty.call(method, path)
    if answers_401(path):
        check_401(r, path)
    else:
        assert r.status_code == 303 and r.headers["location"] == "/setup"


@pytest.mark.parametrize(("method", "path"), cases(PUBLIC))
def test_public_routes_answer_anonymously(world, method, path):
    r = world.call(method, path)
    assert r.status_code < 400
    assert "next=" not in r.headers.get("location", "")


def test_setup_is_closed_once_an_admin_exists(world):
    r = world.call("POST", "/setup", data={"username": "intruder", "password": PASSWORD, "password2": PASSWORD})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert world.sql("SELECT id FROM users WHERE username='intruder'") == []


def test_static_mount_stays_inside_its_folder(world):
    assert world.call("GET", "/static/%2e%2e/app.py").status_code == 404
    assert world.call("GET", "/static/../app.py").status_code == 404


# --- roles -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["viewer", "chatter", "admin"])
@pytest.mark.parametrize(("method", "path"), cases(*SESSION))
def test_role_matrix(world, who, method, path):
    """Allowed GETs render; anything above the role is 403 (checked before CSRF, so no token is sent)."""
    access = SAMPLE_ACCESS[method, path]
    r = world.call(method, path, who)
    if access not in ALLOWED[who]:
        assert r.status_code == 403, r.text
    elif method == "GET":
        assert r.status_code == 200, r.text
    else:
        assert is_csrf_refusal(r), r.text  # past the role check, stopped by CSRF


@pytest.mark.parametrize(("method", "path"), cases(*SESSION))
def test_api_token_reaches_only_api_gets(world, method, path):
    """A token reads /api/* GETs and /metrics; everywhere else (pages, forms, POSTs) it counts for nothing."""
    bearer = {"Authorization": f"Bearer {world.api_token}"}
    r = world.call(method, path, headers=bearer)
    if SAMPLE_ACCESS[method, path] == API and method == "GET":
        assert r.status_code == 200, r.text
    else:
        anon = world.call(method, path)
        assert (r.status_code, r.headers.get("location")) == (anon.status_code, anon.headers.get("location"))
        assert r.status_code in (303, 401)


# --- CSRF --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), cases(*SESSION, method="POST"))
def test_post_without_csrf_is_refused(world, method, path):
    assert is_csrf_refusal(world.call(method, path, "admin"))
    assert is_csrf_refusal(world.call(method, path, "admin", csrf="not-the-token"))
    # another session's token doesn't count either
    assert is_csrf_refusal(world.call(method, path, "admin", csrf=world.sessions["viewer"][1]))


@pytest.mark.parametrize(("method", "path"), cases(*SESSION, method="POST", bugs=True))
def test_post_with_csrf_gets_past_the_checks(fresh, method, path):
    """The sample ids resolve and the right token is accepted, so the refusals above aren't 404s in disguise."""
    r = fresh.call(method, path, "admin", fresh.sessions["admin"][1])
    assert r.status_code not in (401, 403, 404, 405, 422), r.text
    assert not is_csrf_refusal(r)
    location = r.headers.get("location", "")
    assert not location.startswith("/login?next=") and location != "/setup"  # /setup/<step> is the wizard


# --- token endpoints ---------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_push_accepts_only_its_token(world, method):
    assert world.call(method, "/api/push/").status_code == 404
    for bad in ("nope", world.ids["token"][:-1], webhook_token(world)):
        r = world.call(method, f"/api/push/{bad}", "admin")  # a session doesn't stand in for the token
        assert r.status_code == 404 and r.json()["ok"] is False
    assert world.call(method, "/api/push/{token}").json() == {"ok": True}


def test_notify_accepts_only_its_token(world):
    good = webhook_token(world)
    for headers in ({}, {"X-MeshHound-Token": "bad"}, {"X-MeshHound-Token": world.ids["token"]}):
        assert world.call("POST", "/api/notify", json={"text": "hi"}, headers=headers).status_code == 401
    assert world.call("POST", "/api/notify", "admin", json={"text": "hi"}).status_code == 401
    r = world.call("POST", "/api/notify", json={"text": "hi"}, headers={"X-MeshHound-Token": good})
    assert r.status_code == 200 and r.json()["ok"]
    # a token in the address ends up in logs: refused, even the right one, with a hint
    r = world.call("POST", f"/api/notify?token={good}", json={"text": "hi"})
    assert r.status_code == 401 and "X-MeshHound-Token" in r.json()["msg"]


def test_notify_refuses_everything_without_a_configured_token(fresh):
    fresh.sql("UPDATE settings SET value='\"\"' WHERE key='webhook_token'")
    assert webhook_token(fresh) == ""
    r = fresh.call("POST", "/api/notify", json={"text": "hi"}, headers={"X-MeshHound-Token": ""})
    assert r.status_code == 401


def test_regenerated_webhook_token_retires_the_old_one(fresh):
    old = webhook_token(fresh)
    fresh.call("POST", "/settings/webhook-token", "admin", fresh.sessions["admin"][1])
    new = webhook_token(fresh)
    assert new != old
    h = {"X-MeshHound-Token": old}
    assert fresh.call("POST", "/api/notify", json={"text": "hi"}, headers=h).status_code == 401
    h = {"X-MeshHound-Token": new}
    assert fresh.call("POST", "/api/notify", json={"text": "hi"}, headers=h).status_code == 200


def test_local_reload_refuses_without_its_token(world):
    """The matrix app has no local token (as under TestClient): nothing gets in, a session included."""
    for who in (None, "admin"):
        r = world.call("POST", "/api/local/reload", who, json={}, headers={"X-MeshHound-Local": ""})
        assert r.status_code == 403


def test_push_token_is_admin_only(world):
    assert world.ids["token"] in world.call("GET", "/monitors/{mid}", "admin").text
    assert world.ids["token"] not in world.call("GET", "/monitors/{mid}", "viewer").text
