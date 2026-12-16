"""The Radio page only takes a Bumble adapter moniker it understands (T-219)."""

from tests.test_web import client, csrf, setup_admin  # noqa: F401  (fixture and helpers)


def test_odd_transport_is_refused(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/radio").text)
    r = client.post("/radio/settings", data={"csrf": t, "type": "bumble", "transport": "tcp-client:192.168.1.10:9"})
    assert "Enter the adapter as usb:0" in r.text
    assert client.portal.call(client.app.state.db.get_setting, "radio") in (None, {"type": "none"})


def test_usb_transport_is_saved(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/radio").text)
    r = client.post("/radio/settings", data={"csrf": t, "type": "bumble", "transport": " usb:0CF3:3004 "})
    assert "Saved. Connecting" in r.text
    saved = client.portal.call(client.app.state.db.get_setting, "radio")
    assert saved["type"] == "bumble" and saved["transport"] == "usb:0CF3:3004"
    client.post("/radio/settings", data={"csrf": csrf(r.text), "type": "none"})
