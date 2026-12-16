"""Serving under a sub-path behind a reverse proxy (T-406): every URL the app hands out starts with the root path."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from meshhound.__main__ import main
from meshhound.web.app import COOKIE, create_app
from meshhound.web.rootpath import clean_root_path
from tests.test_route_security import PASSWORD, ROUTES, build_world, csrf_of

ROOT = "/meshhound"
URL_ATTR = re.compile(r'\b(?:href|src|action|formaction)="([^"]*)"')
STATIC = Path(__file__).resolve().parents[1] / "meshhound" / "web" / "static"


@pytest.fixture
def world(tmp_path):
    """An app at /meshhound. The setup requests go without the prefix (a proxy that strips it); the crawl below
    sends it (a proxy that passes it on), so both kinds are covered."""
    with TestClient(create_app(str(tmp_path / "r.db"), str(tmp_path), root_path=ROOT)) as c:
        yield build_world(c, str(tmp_path / "r.db"), plain_users=False)


def bad_urls(html: str) -> list[str]:
    """URLs in a page that would leave the root path: anything but /meshhound/..., #..., ?... or an outside site."""
    out = []
    for u in URL_ATTR.findall(html):
        if u.startswith(("#", "?", "http://", "https://", "mailto:")) and not u.startswith("http://testserver/"):
            continue
        path = urlsplit(u).path if u.startswith("http://testserver/") else u
        if not path.startswith(ROOT + "/") or path.startswith(ROOT + ROOT + "/"):
            out.append(u)
    return out


def check_location(r) -> None:
    loc = r.headers.get("location")
    if loc is not None:
        assert loc.startswith(ROOT + "/") and not loc.startswith(ROOT + ROOT), loc


def test_clean_root_path():
    assert clean_root_path("") == clean_root_path("/") == clean_root_path(None) == ""
    assert clean_root_path(" /meshhound ") == "/meshhound"
    assert clean_root_path("/tools/mesh-hound_2.0~x") == "/tools/mesh-hound_2.0~x"
    for bad in ("meshhound", "/meshhound/", "//x", "/a b", "/a?b", "/a#b", "/../x", "/x/..", "/é", "/a%2f"):
        with pytest.raises(ValueError):
            clean_root_path(bad)


def test_cli_refuses_a_bad_root_path(tmp_path, capsys):
    assert main(["--data", str(tmp_path), "serve", "--root-path", "meshhound/"]) == 2
    assert "root path" in capsys.readouterr().err


def test_every_admin_page_stays_under_the_root(world):
    """Open every page an admin can reach (each GET route, then every link on them), and post every form found with
    a valid CSRF token but no other fields: every link, form action, static file and redirect keeps the prefix."""
    c, (cookie, csrf) = world.client, world.sessions["admin"]
    # start from every GET route the security matrix knows (so a page no link leads to is still checked), plus 404
    starts = [ROOT + s.format(**world.ids) for (m, _), (_, samples) in ROUTES.items() if m == "GET" for s in samples]
    seen, todo, forms, problems = set(), [*starts, f"{ROOT}/no-such-page"], set(), []
    while todo:
        url = todo.pop()
        if url in seen or len(seen) > 300:
            continue
        seen.add(url)
        c.cookies.clear()
        c.cookies.set(COOKIE, cookie)
        r = c.get(url, follow_redirects=False)
        check_location(r)
        assert r.status_code in (200, 303, 404), (url, r.status_code)
        if not r.headers.get("content-type", "").startswith("text/html"):
            continue
        problems += [f"{url}: {u}" for u in bad_urls(r.text)]
        assert f'data-root="{ROOT}"' in r.text, url
        for tag in re.findall(r"<form\b[^>]*>", r.text):
            m = re.search(r'action="([^"]*)"', tag)
            if 'method="post"' in tag and m:
                forms.add(m.group(1))
        forms.update(re.findall(r'formaction="([^"]*)"', r.text))  # a second button posting the same form elsewhere
        for u in URL_ATTR.findall(r.text):
            if u.startswith(ROOT + "/") and "/static/" not in u and u not in forms:
                todo.append(u)
    assert not problems, "links outside the root path:\n" + "\n".join(sorted(set(problems)))
    assert len(seen) > 20 and len(forms) > 20, (len(seen), sorted(forms))

    # forms: the ones that end the session or delete things go last
    last = ("logout", "delete", "password", "/account", "sessions")
    for action in sorted(forms, key=lambda a: any(w in a for w in last)):
        c.cookies.clear()
        c.cookies.set(COOKIE, cookie)
        r = c.post(action, data={"csrf": csrf}, follow_redirects=False)
        check_location(r)
        assert r.status_code < 500, (action, r.status_code)
        if r.headers.get("content-type", "").startswith("text/html"):
            assert not bad_urls(r.text), (action, bad_urls(r.text))


def test_login_redirects_cookies_and_absolute_urls(world):
    c = world.client
    c.cookies.clear()
    r = c.get(f"{ROOT}/monitors/{world.ids['mid']}", follow_redirects=False)
    assert r.headers["location"] == f"{ROOT}/login?next=/monitors/{world.ids['mid']}"
    login = c.get(r.headers["location"])
    assert f'name="next" value="/monitors/{world.ids["mid"]}"' in login.text  # "next" is the app's own path
    r = c.post(
        f"{ROOT}/login",
        data={"username": "admin", "password": PASSWORD, "next": f"/monitors/{world.ids['mid']}"},
        follow_redirects=False,
    )
    assert r.headers["location"] == f"{ROOT}/monitors/{world.ids['mid']}"
    session = next(h for h in r.headers.get_list("set-cookie") if h.startswith(COOKIE + "="))
    assert "Path=/meshhound;" in session
    page = c.get(r.headers["location"]).text
    token = world.ids["token"]
    assert f"http://testserver{ROOT}/api/push/{token}" in page  # the push URL shown to the admin
    assert c.get(f"{ROOT}/api/push/{token}").json()["ok"] is True
    assert f"http://testserver{ROOT}/api/notify" in c.get(f"{ROOT}/settings").text
    out = c.post(f"{ROOT}/logout", data={"csrf": csrf_of(page)}, follow_redirects=False)
    assert out.headers["location"] == f"{ROOT}/login"
    gone = next(h for h in out.headers.get_list("set-cookie") if h.startswith(COOKIE + "="))
    assert "Path=/meshhound" in gone and "Max-Age=0" in gone  # deleted on the same path it was set on


def test_bare_root_static_manifest_and_api_errors(world):
    c = world.client
    r = c.get(f"{ROOT}?x=1", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (307, f"{ROOT}/?x=1")
    for path in (f"{ROOT}/static/app.js", "/static/style.css", f"{ROOT}/healthz", "/healthz"):
        assert c.get(path).status_code == 200, path
    m = c.get(f"{ROOT}/manifest.webmanifest").json()
    assert m["start_url"] == f"{ROOT}/" and m["icons"][0]["src"].startswith(f"{ROOT}/static/")
    r = c.get(f"{ROOT}/api/push/nope")
    assert r.status_code == 404 and r.json()["ok"] is False


def test_service_worker_and_manifest_under_the_root(world):
    """The worker is served from the root path, so its scope is the whole app and nothing outside it (T-315)."""
    sw = world.client.get(f"{ROOT}/sw.js")
    assert sw.headers["service-worker-allowed"] == f"{ROOT}/"
    assert f'const ROOT = "{ROOT}"' in sw.text
    m = world.client.get(f"{ROOT}/manifest.webmanifest").json()
    assert m["scope"] == m["start_url"] == m["id"] == f"{ROOT}/"
    assert {i["src"] for i in m["icons"]} == {f"{ROOT}/static/icon-192.png", f"{ROOT}/static/icon-512.png"}
    assert f'href="{ROOT}/static/style.css' in world.client.get(f"{ROOT}/offline").text


def test_no_root_path_is_unchanged(tmp_path):
    with TestClient(create_app(str(tmp_path / "p.db"), str(tmp_path), start_hub=False)) as c:
        r = c.get("/", follow_redirects=False)
        assert r.headers["location"] == "/setup"
        html = c.get("/setup").text
        assert 'data-root=""' in html and 'href="/static/style.css' in html


def test_javascript_urls_use_the_root():
    """app.js reads the prefix from <html data-root>; a fetch or navigation to a bare "/..." would skip it."""
    bare = re.compile(r"""(\bfetch\(|\blocation(\.href)?\s*=|\.assign\(|location\.replace\()\s*["'`]/""")
    found = [
        f"{f.name}:{n}: {line.strip()}"
        for f in sorted(STATIC.glob("*.js"))
        for n, line in enumerate(f.read_text().splitlines(), 1)
        if bare.search(line)
    ]
    assert not found, "JavaScript URLs without ROOT:\n" + "\n".join(found)
    assert "dataset.root" in (STATIC / "app.js").read_text()


def test_api_docs_and_metrics_under_the_root(world):
    c = world.client
    c.cookies.clear()
    c.cookies.set(COOKIE, world.sessions["admin"][0])
    docs = c.get(f"{ROOT}/api/docs").text
    assert f'href="{ROOT}/metrics"' in docs and f'href="{ROOT}/api/openapi.json"' in docs
    assert f"GET {ROOT}/api/monitors" in docs and not bad_urls(docs)
    assert f"http://testserver{ROOT}/metrics" in c.get(f"{ROOT}/settings").text
    c.cookies.clear()
    token = {"Authorization": f"Bearer {world.api_token}"}
    assert c.get(f"{ROOT}/metrics", headers=token).text.startswith("# HELP meshhound_")
    assert c.get(f"{ROOT}/api/monitors", headers=token).status_code == 200
    assert c.get(f"{ROOT}/api/monitors").status_code == 401
