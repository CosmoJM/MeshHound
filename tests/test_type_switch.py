"""T-206: the monitor form carries every type's fields, so switching type keeps what was typed."""

import re

import yaml

from meshhound.monitors import TYPES
from tests.test_web import client, csrf, setup_admin  # noqa: F401


def groups(html):
    return dict(re.findall(r'<fieldset class="type-fields" data-type-fields="(\w+)"\s*([^>]*)>', html))


def test_new_form_has_every_type_with_only_the_chosen_one_live(client):  # noqa: F811
    setup_admin(client)
    html = client.get("/monitors/new?type=tcp").text
    g = groups(html)
    assert set(g) == set(TYPES)
    assert "hidden" not in g["tcp"] and "disabled" not in g["tcp"]
    for k in TYPES:
        if k != "tcp":
            assert "hidden" in g[k] and "disabled" in g[k], k
    # ids stay unique even where two types share a field name (ping and tcp both have host)
    assert 'id="f-ping-host"' in html and 'id="f-tcp-host"' in html
    assert "data-retype" in html


def test_unknown_type_falls_back_to_http(client):  # noqa: F811
    setup_admin(client)
    g = groups(client.get("/monitors/new?type=bogus").text)
    assert "hidden" not in g["http"]


def test_edit_form_fills_only_the_saved_type(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/monitors/new?type=tcp").text)
    r = client.post("/monitors/new", data={"csrf": t, "type": "tcp", "name": "NAS", "host": "nas.local", "port": "445"})
    mid = re.search(r"/monitors/(\d+)", str(r.url)).group(1)
    html = client.get(f"/monitors/{mid}/edit").text
    assert re.search(r'id="f-tcp-host" name="host" value="nas.local"', html)
    # the ping group shows its own default, not the tcp value
    assert re.search(r'id="f-ping-host" name="host" value=""', html)
    assert re.search(r'id="f-http-url" name="url" value="https://"', html)


def test_save_uses_only_the_chosen_types_fields(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/monitors/new?type=http").text)
    # a browser only sends the live group, but extra fields from another type must not leak in
    r = client.post(
        "/monitors/new",
        data={
            "csrf": t,
            "type": "ping",
            "name": "Router",
            "host": "192.168.1.1",
            "url": "http://nas.local/",
            "port": "22",
        },
    )
    assert r.status_code == 200
    data = yaml.safe_load(client.get("/settings/export").text)
    mon = next(m for m in data["monitors"] if m["name"] == "Router")
    assert mon["type"] == "ping"
    cfg = mon["config"]
    assert cfg == {"host": "192.168.1.1", "family": "Any", "packets": 1, "max_loss": 100, "max_avg_ms": 0}


def test_switching_type_on_a_failed_save_keeps_values(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/monitors/new?type=tcp").text)
    r = client.post("/monitors/new", data={"csrf": t, "type": "tcp", "name": "NAS", "host": "nas.local", "port": "x"})
    assert "whole number" in r.text
    g = groups(r.text)
    assert "hidden" not in g["tcp"]
    assert 'id="f-tcp-host" name="host" value="nas.local"' in r.text
