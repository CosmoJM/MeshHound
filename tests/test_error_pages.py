"""T-217: HTML error pages for people, JSON only under /api/."""

import html

import pytest
from fastapi.testclient import TestClient

from meshhound.web.app import create_app
from tests.test_web import csrf, setup_admin


@pytest.fixture
def app(tmp_path):
    a = create_app(str(tmp_path / "w.db"), str(tmp_path))

    @a.get("/boom")
    async def boom():
        raise RuntimeError("secret detail 192.168.1.5")

    @a.get("/api/boom")
    async def api_boom():
        raise RuntimeError("secret detail 192.168.1.5")

    @a.get("/api/count/{n}")
    async def api_count(n: int):
        return {"n": n}

    return a


@pytest.fixture
def client(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def is_page(r, status, *texts):
    assert r.status_code == status, r.text
    assert r.headers["content-type"].startswith("text/html")
    assert f"Error {status}" in r.text and "MeshHound" in r.text
    text = html.unescape(r.text)
    for t in texts:
        assert t in text, t
    return True


def test_not_found_page(client):
    is_page(client.get("/no-such-page"), 404, "Page not found", 'href="/login">Log in')
    setup_admin(client)
    r = client.get("/no-such-page")
    is_page(r, 404, "There's nothing here", 'href="/">Go to Status', 'href="/alerts"')  # menu for the logged in
    is_page(client.get("/monitors/9999"), 404, "Page not found")


def test_api_errors_stay_json(client):
    r = client.get("/api/no-such-thing")
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    r = client.get("/api/notify")
    assert r.status_code == 405 and r.json() == {"detail": "Method Not Allowed"} and "POST" in r.headers["allow"]
    r = client.get("/api/count/abc")
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["path", "n"]
    r = client.get("/api/boom")
    assert r.status_code == 500 and r.json() == {"detail": "Internal Server Error"}


def test_forbidden_and_expired_form(client):
    setup_admin(client)
    page = client.get("/users").text
    client.post("/users/new", data={"csrf": csrf(page), "username": "kid", "password": "correct horse", "role": "user"})
    client.cookies.clear()
    client.post("/login", data={"username": "kid", "password": "correct horse"})
    is_page(client.get("/alerts"), 403, "Admins only")
    is_page(client.post("/logout", data={"csrf": "stale"}), 400, "Form expired: reload the page and try again")


def test_bad_path_and_wrong_method(client):
    setup_admin(client)
    is_page(client.get("/monitors/abc"), 400, "isn't valid")
    r = client.get("/logout")
    is_page(r, 405, "can't be used that way")
    assert "POST" in r.headers["allow"]


def test_crash_page_hides_the_details(client, caplog):
    setup_admin(client)
    r = client.get("/boom")
    is_page(r, 500, "Something went wrong")
    assert "secret detail" not in r.text and "Traceback" not in r.text
    assert "error on GET /boom" in caplog.text
