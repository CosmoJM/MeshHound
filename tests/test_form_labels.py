"""Every form field has a name a screen reader can announce, and ids on a page are unique.

A quick check without a browser; tests/test_browser.py runs the full axe rules in Chromium.
"""

from html.parser import HTMLParser

import pytest

from meshhound.monitors import TYPES
from tests.test_web import client, csrf, setup_admin  # noqa: F401  # fixture

SKIP_TYPES = {"hidden", "submit", "button"}


class Fields(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids: list[str] = []
        self.label_for: set[str] = set()
        self.in_label = 0
        self.fields: list[dict] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids.append(a["id"])
        if tag == "label":
            self.in_label += 1
            if a.get("for"):
                self.label_for.add(a["for"])
        elif tag in ("input", "select", "textarea") and a.get("type") not in SKIP_TYPES:
            self.fields.append({**a, "_tag": tag, "_wrapped": self.in_label > 0})

    def handle_endtag(self, tag):
        if tag == "label" and self.in_label:
            self.in_label -= 1


def unnamed_fields(html: str) -> tuple[list[str], list[str]]:
    p = Fields()
    p.feed(html)
    dupes = sorted({i for i in p.ids if p.ids.count(i) > 1})
    bad = [
        f"<{f['_tag']} name={f.get('name')!r}>"
        for f in p.fields
        if not (f["_wrapped"] or f.get("aria-label") or f.get("id") in p.label_for)
    ]
    return bad, dupes


@pytest.fixture
def admin(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/alerts").text)
    for name in ("Phone push", "Laptop push"):
        r = client.post(
            "/targets/new",
            data={"csrf": t, "kind": "apprise", "name": name, "url": "json://127.0.0.1/", "min_criticality": "normal"},
        )
        assert r.status_code == 200
    client.post("/users/new", data={"csrf": t, "username": "viewer", "password": "viewer-password", "role": "user"})
    r = client.post("/monitors/new", data={"csrf": t, "type": "tcp", "name": "NAS", "host": "nas.local", "port": "445"})
    assert r.status_code == 200
    return client


PAGES = (
    [
        "/",
        "/alerts",
        "/radio",
        "/chat",
        "/settings",
        "/users",
        "/account",
        "/monitors/1",
        "/monitors/1/edit",
    ]
    + [f"/monitors/new?type={t}" for t in TYPES]
    + [f"/setup/{s}" for s in ("radio", "channel", "target", "monitors", "done")]
)


@pytest.mark.parametrize("path", PAGES)
def test_every_field_has_a_name(admin, path):
    r = admin.get(path)
    assert r.status_code == 200
    bad, dupes = unnamed_fields(r.text)
    assert not bad, f"{path}: fields with no label or aria-label: {bad}"
    assert not dupes, f"{path}: duplicate ids: {dupes}"


@pytest.mark.parametrize("path", ["/login", "/setup"])
def test_sign_in_forms(client, path):  # noqa: F811
    if path == "/login":
        setup_admin(client)
        client.post("/logout", data={"csrf": csrf(client.get("/account").text)})
    r = client.get(path)
    assert r.status_code == 200
    assert unnamed_fields(r.text) == ([], [])
