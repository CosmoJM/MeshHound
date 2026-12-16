"""T-212: the webhook token is masked on the settings page, with copy buttons."""

import html
import re
from pathlib import Path

from fastapi.testclient import TestClient

from meshhound.web.app import create_app, mask_token
from tests.test_web import csrf, setup_admin


def test_mask_token():
    assert mask_token("abcdefghijklmnop") == "abcd••••••••"
    assert mask_token("") == "(none yet)"


def visible_text(page: str) -> str:
    """The page as a person sees it: tags and attribute values removed."""
    return html.unescape(re.sub(r"<[^>]*>", " ", page))


def test_settings_page_masks_the_token_and_offers_copy(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        page = c.get("/settings").text
        copies = [html.unescape(v) for v in re.findall(r'data-copy="([^"]*)"', page)]
        token = copies[0]
        assert len(token) >= 24
        assert token not in visible_text(page)  # only inside the copy buttons
        assert f"{token[:4]}••••••••" in visible_text(page)
        assert copies[1].startswith("curl -X POST http://testserver/api/notify -H 'X-MeshHound-Token: " + token)
        assert '"text":"Garage door open"' in copies[1]
        assert "Copy token" in page and "Copy command" in page
        # the copied command works
        r = c.post("/api/notify", headers={"X-MeshHound-Token": token}, json={"text": "hi"})
        assert r.status_code != 401


def test_new_token_asks_first_and_replaces_the_old_one(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        page = c.get("/settings").text
        assert 'action="/settings/webhook-token" data-confirm="' in page
        old = html.unescape(re.findall(r'data-copy="([^"]*)"', page)[0])
        r = c.post("/settings/webhook-token", data={"csrf": csrf(page)})
        assert "New webhook token made." in r.text
        new = html.unescape(re.findall(r'data-copy="([^"]*)"', c.get("/settings").text)[0])
        assert new != old
        assert c.post("/api/notify", headers={"X-MeshHound-Token": old}, json={"text": "x"}).status_code == 401
        assert "regenerated the webhook token" in c.get("/events").text
        assert old not in c.get("/events").text and new not in c.get("/events").text


def test_copy_script_has_a_fallback_for_plain_http():
    js = (Path(__file__).parents[1] / "meshhound/web/static/app.js").read_text()
    assert 'querySelectorAll("button[data-copy]")' in js
    assert "window.isSecureContext" in js and 'execCommand("copy")' in js
