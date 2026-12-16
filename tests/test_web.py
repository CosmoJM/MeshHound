import json
import re

import pytest
from fastapi.testclient import TestClient

from meshhound.web.app import create_app


def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture
def client(tmp_path):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path))
    with TestClient(app) as c:
        yield c


def setup_admin(c):
    r = c.post("/setup", data={"username": "admin", "password": "correct horse", "password2": "correct horse"})
    assert r.status_code == 200 and "Radio" in r.text
    return c


def test_first_run_redirects_to_setup(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    r = client.post("/setup", data={"username": "a", "password": "short", "password2": "short"})
    assert "at least 10" in r.text
    setup_admin(client)
    # setup is closed once an admin exists
    assert client.get("/setup", follow_redirects=False).headers["location"] == "/login"


def test_login_logout_and_csrf(client):
    setup_admin(client)
    page = client.get("/account").text
    token = csrf(page)
    # a POST without the CSRF token is refused
    assert client.post("/logout", data={}).status_code == 400
    client.post("/logout", data={"csrf": token})
    assert client.get("/", follow_redirects=False).headers["location"].startswith("/login")
    r = client.post("/login", data={"username": "admin", "password": "wrong password"})
    assert "Wrong username" in r.text
    r = client.post(
        "/login", data={"username": "ADMIN", "password": "correct horse", "next": "//evil.com"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_monitor_crud_and_status_api(client):
    setup_admin(client)
    t = csrf(client.get("/monitors/new?type=tcp").text)
    r = client.post(
        "/monitors/new",
        data={
            "csrf": t,
            "type": "tcp",
            "name": "Local",
            "host": "127.0.0.1",
            "port": "9",
            "interval": "20",
            "retries": "0",
            "timeout": "1",
            "criticality": "critical",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Local" in client.get(f"/monitors/{mid}").text
    # validation error is shown, not a crash
    r = client.post("/monitors/new", data={"csrf": t, "type": "tcp", "name": "Bad", "host": "x", "port": "abc"})
    assert "whole number" in r.text
    st = client.get("/api/status").json()
    assert st["monitors"][0]["name"] == "Local" and st["monitors"][0]["criticality"] == "critical"
    r = client.post(f"/monitors/{mid}/pause", data={"csrf": t}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/api/status").json()["monitors"][0]["paused"] == 1
    client.post(f"/monitors/{mid}/delete", data={"csrf": t})
    assert client.get("/api/status").json()["monitors"] == []


def test_push_monitor(client):
    setup_admin(client)
    t = csrf(client.get("/monitors/new?type=push").text)
    r = client.post(
        "/monitors/new",
        data={"csrf": t, "type": "push", "name": "Backup job", "interval": "60", "retries": "0", "timeout": "5"},
        follow_redirects=False,
    )
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    html = client.get(f"/monitors/{mid}").text
    url = re.search(r"(http://testserver/api/push/[\w-]+)", html).group(1)
    assert client.get(url.replace("http://testserver", "")).json() == {"ok": True}
    assert client.get("/api/push/nope").status_code == 404
    r = client.get(url.replace("http://testserver", "") + "?status=down&msg=disk%20full")
    assert r.json()["ok"]


def test_webhook_notify(client):
    setup_admin(client)
    html = client.get("/settings").text
    token = re.search(r"data-copy=\"([\w-]+)\"", html).group(1)
    assert client.post("/api/notify", json={"text": "hi"}).status_code == 401
    assert client.post("/api/notify", json={"text": "hi"}, headers={"X-MeshHound-Token": "bad"}).status_code == 401
    r = client.post("/api/notify", json={"text": "hi"}, headers={"X-MeshHound-Token": token})
    assert r.json() == {"ok": True, "targets": 0}
    assert client.post("/api/notify", json={"text": " "}, headers={"X-MeshHound-Token": token}).status_code == 400


def test_targets_and_users(client):
    setup_admin(client)
    t = csrf(client.get("/alerts").text)
    r = client.post("/targets/new", data={"csrf": t, "kind": "apprise", "name": "Phone", "url": "not a url"})
    assert "doesn" in r.text  # Apprise rejected it
    client.post(
        "/targets/new",
        data={
            "csrf": t,
            "kind": "apprise",
            "name": "Phone",
            "url": "json://localhost:9/x",
            "min_criticality": "normal",
            "mode": "always",
        },
    )
    assert "Phone" in client.get("/alerts").text
    client.post("/targets/1/test", data={"csrf": t})
    assert "MeshHound test message" in client.get("/alerts").text
    # add a normal user; they can't open admin pages
    client.post("/users/new", data={"csrf": t, "username": "kid", "password": "0123456789x", "role": "user"})
    client.post("/logout", data={"csrf": t})
    client.post("/login", data={"username": "kid", "password": "0123456789x"})
    assert client.get("/").status_code == 200
    assert client.get("/alerts").status_code == 403
    assert client.get("/chat").status_code == 403  # chat box was unticked


def test_export_import_roundtrip(client, tmp_path):
    setup_admin(client)
    t = csrf(client.get("/settings").text)
    client.post(
        "/monitors/new",
        data={
            "csrf": t,
            "type": "ping",
            "name": "GW",
            "host": "10.0.0.1",
            "interval": "60",
            "retries": "1",
            "timeout": "2",
        },
    )
    y = client.get("/settings/export")
    assert y.status_code == 200 and b"GW" in y.content and b"webhook_token" not in y.content
    client.post("/monitors/1/delete", data={"csrf": t})
    client.post("/settings/import", data={"csrf": t}, files={"file": ("c.yaml", y.content)})
    assert client.get("/api/status").json()["monitors"][0]["name"] == "GW"


def test_kuma_upload(client):
    setup_admin(client)
    t = csrf(client.get("/settings").text)
    data = json.dumps({"monitorList": [{"name": "K", "type": "port", "hostname": "h", "port": 1, "interval": 60}]})
    r = client.post("/settings/import-kuma", data={"csrf": t}, files={"file": ("k.json", data)})
    assert "Added (1)" in r.text


def test_pages_render(client):
    setup_admin(client)
    for p in (
        "/",
        "/radio",
        "/alerts",
        "/chat",
        "/events",
        "/users",
        "/settings",
        "/account",
        "/monitors/new",
        "/manifest.webmanifest",
        "/healthz",
        "/static/style.css",
    ):
        assert client.get(p).status_code == 200, p


def test_webhook_bad_input_and_login_throttle(client):
    setup_admin(client)
    token = re.search(r"data-copy=\"([\w-]+)\"", client.get("/settings").text).group(1)
    h = {"X-MeshHound-Token": token}
    assert (
        client.post("/api/notify", content=b"{bad json", headers={**h, "Content-Type": "application/json"}).status_code
        == 400
    )
    assert client.post("/api/notify", json=[1, 2], headers=h).status_code == 400
    assert client.post("/api/notify", json={"text": "x", "target": "abc"}, headers=h).status_code == 400
    assert client.post("/api/notify", content=b"plain text works", headers={**h, "Content-Type": "text/plain"}).json()[
        "ok"
    ]
    t = csrf(client.get("/account").text)
    assert client.post("/chat/send", data={"csrf": t, "c": "chan:abc", "text": "x"}).status_code == 400
    assert client.get("/api/chat?c=chan:abc").json() == {"messages": []}
    client.post("/logout", data={"csrf": t})
    for _ in range(8):
        client.post("/login", data={"username": "admin", "password": "nope nope nope"})
    r = client.post("/login", data={"username": "admin", "password": "correct horse"})
    assert "Too many" in r.text


def test_flash_messages_with_unicode(client):
    """Flash text travels in a cookie; '…' and emoji in names must survive the round trip."""
    setup_admin(client)
    t = csrf(client.get("/monitors/new?type=tcp").text)
    form = {"csrf": t, "type": "tcp", "name": "NAS 🐕", "host": "127.0.0.1", "port": "9", "interval": "20"}
    r = client.post("/monitors/new", data=form, follow_redirects=False)
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    r = client.post(f"/monitors/{mid}/check", data={"csrf": t})
    assert r.status_code == 200 and "Checking now…" in r.text
    r = client.post(f"/monitors/{mid}/delete", data={"csrf": t})
    assert r.status_code == 200 and "Deleted NAS 🐕." in r.text


def test_private_channel_created_page(client, monkeypatch):
    setup_admin(client)
    calls = []

    async def set_channel(idx, name, secret):
        calls.append((idx, name, len(secret)))
        return True, ""

    monkeypatch.setattr(client.app.state.hub.radio, "set_channel", set_channel)
    t = csrf(client.get("/radio").text)
    r = client.post("/radio/channel", data={"csrf": t, "idx": "2", "name": "Family"})
    assert r.status_code == 200
    assert "Private channel “Family” created" in r.text
    assert re.search(r'<p class="mono"[^>]*>[0-9a-f]{32}</p>', r.text)
    assert calls == [(2, "Family", 16)]


def test_login_and_setup_refuse_forms_sent_from_another_website(client):
    """Login CSRF: a page on another site must not be able to sign the browser in (or create the first admin)."""
    other = {"Sec-Fetch-Site": "cross-site"}
    r = client.post(
        "/setup", data={"username": "evil", "password": "correct horse", "password2": "correct horse"}, headers=other
    )
    assert r.status_code == 403
    setup_admin(client)
    client.post("/logout", data={"csrf": csrf(client.get("/").text)})
    creds = {"username": "admin", "password": "correct horse"}
    for headers in (
        other,
        {"Sec-Fetch-Site": "same-site"},  # a neighbouring subdomain is another site too
        {"Origin": "https://evil.example"},  # older browsers send only Origin
        {"Origin": "null"},
    ):
        r = client.post("/login", data=creds, headers=headers, follow_redirects=False)
        assert r.status_code == 403 and "another website" in r.text, headers
        assert client.post("/login/code", data={"code": "123456"}, headers=headers).status_code == 403
    for headers in ({"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {"Origin": "http://testserver"}, {}):
        client.cookies.clear()
        r = client.post("/login", data=creds, headers=headers, follow_redirects=False)
        assert r.status_code == 303, headers
