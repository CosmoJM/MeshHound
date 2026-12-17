"""T-208: room servers in chat: login, posts with their authors, and logging in again after a reconnect."""

import asyncio
import re
import time

import pytest
import yaml

from meshhound.core import Hub
from meshhound.db import DB
from tests.fakeradio import ADV_REPEATER, ADV_ROOM, FakeCompanion
from tests.test_radio import FAST_BACKOFF, until
from tests.test_web import client, csrf, setup_admin  # noqa: F401


@pytest.fixture
async def fake():
    f = FakeCompanion(name="Test Base")
    f.add_contact("Phone A")
    f.add_contact("Club Room", type=ADV_ROOM, password="hello")
    f.add_contact("Hill Repeater", type=ADV_REPEATER)
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def hub(fake, tmp_path):
    db = DB(str(tmp_path / "rooms.db"))
    await db.open()
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    h = Hub(db, str(tmp_path))
    h.radio.BACKOFF = FAST_BACKOFF
    h.ROOM_LOGIN_GAP = 0.01
    await h.start()
    await until(lambda: h.radio.connected)
    yield h
    await h.stop()
    await db.close()


def key(fake, name):
    return next(k for k, c in fake.contacts.items() if c.name == name)


async def test_login_right_and_wrong_password(hub, fake):
    room = key(fake, "Club Room")
    assert await hub.radio.login(room, "nope") == (False, "wrong password")
    assert room[:12] not in hub.radio.room_logins
    assert await hub.radio.login(room, "hello") == (True, "logged in")
    assert room[:12] in hub.radio.room_logins
    assert await hub.radio.login("abcdef123456", "hello") == (False, "that node isn't saved on the radio")


async def test_room_post_shows_its_author(hub, fake):
    room, phone = key(fake, "Club Room"), key(fake, "Phone A")
    await fake.inject_room_msg(room, phone, "Net tonight at 8")
    await fake.inject_room_msg(room, "deadbeef" + "0" * 56, "hello from afar")

    async def two():
        return len(await hub.db.all("SELECT * FROM mesh_messages WHERE direction='in'")) == 2

    await until_async(two)
    rows = await hub.db.all("SELECT peer, sender, text FROM mesh_messages WHERE direction='in' ORDER BY id")
    assert rows[0] == {"peer": room[:12], "sender": "Phone A", "text": "Net tonight at 8"}
    assert rows[1]["sender"] == "deadbeef" and rows[1]["peer"] == room[:12]


async def test_remembered_password_is_sealed_and_used_after_a_reconnect(hub, fake):
    room = key(fake, "Club Room")
    assert await hub.room_login(room, "hello", True, "admin") == (True, "logged in")
    saved = await hub.db.get_setting("room_passwords")
    assert list(saved) == [room] and saved[room].startswith("enc:v1:") and "hello" not in saved[room]
    events = [e["text"] for e in await hub.db.all("SELECT text FROM events")]
    assert any("admin logged in to room 'Club Room' (password saved)" in m for m in events)
    assert not any("hello" in m for m in events)

    await fake.drop()  # the link drops; the room forgets nothing, but we must log in again
    await until(lambda: hub.radio.connected and fake.connections > 1)
    await until(lambda: len(fake.logins) == 2)
    assert fake.logins == [(room[:12], "hello")] * 2
    await until(lambda: room[:12] in hub.radio.room_logins)


async def test_not_remembering_forgets_a_saved_password(hub, fake):
    room = key(fake, "Club Room")
    await hub.room_login(room, "hello", True, "admin")
    await hub.room_login(room, "hello", False, "admin")
    assert await hub.db.get_setting("room_passwords") == {}
    # a failed login with Remember keeps the old password rather than saving the wrong one
    await hub.room_login(room, "hello", True, "admin")
    ok, info = await hub.room_login(room, "wrong", True, "admin")
    assert (ok, info) == (False, "wrong password")
    assert hub.db.vault.open((await hub.db.get_setting("room_passwords"))[room]) == "hello"


async def until_async(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while not await pred():
        assert time.monotonic() < end, "condition not met in time"
        await asyncio.sleep(0.02)


# --- the chat page -------------------------------------------------------------------------------


def with_contacts(client, monkeypatch, logins=None):  # noqa: F811
    radio = client.app.state.hub.radio
    contacts = {
        "aa" * 32: {"public_key": "aa" * 32, "adv_name": "Phone A", "type": 1},
        "bb" * 32: {"public_key": "bb" * 32, "adv_name": "Club Room", "type": 3},
        "cc" * 32: {"public_key": "cc" * 32, "adv_name": "Hill Repeater", "type": 2},
    }
    monkeypatch.setattr(radio, "contacts", lambda: contacts)
    monkeypatch.setattr(radio, "room_logins", logins or {})
    return radio


def test_chat_lists_people_and_rooms_not_repeaters(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    with_contacts(client, monkeypatch)
    html = client.get("/chat").text
    assert "@ Phone A" in html and "Room: Club Room" in html
    assert "Hill Repeater" not in html
    assert 'action="/chat/login"' not in html  # not on a room conversation
    room = client.get("/chat?c=dm:" + "bb" * 6).text
    assert 'action="/chat/login"' in room and 'type="password" name="password"' in room
    assert "guest password" in room


def test_room_shows_logged_in(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    with_contacts(client, monkeypatch, {"bb" * 6: time.time() - 120})
    html = client.get("/chat?c=dm:" + "bb" * 6).text
    assert "Logged in to this room 2m ago" in html and "Log in again" in html


def test_login_route(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    with_contacts(client, monkeypatch)
    calls = []

    async def room_login(pk, password, remember, who):
        calls.append((pk, password, remember, who))
        return (password == "hello", "logged in" if password == "hello" else "wrong password")

    monkeypatch.setattr(client.app.state.hub, "room_login", room_login)
    t = csrf(client.get("/chat").text)
    c = "dm:" + "bb" * 6
    r = client.post("/chat/login", data={"csrf": t, "c": c, "password": "hello", "remember": "on"})
    assert "Logged in to Club Room." in r.text
    r = client.post("/chat/login", data={"csrf": t, "c": c, "password": "nope"})
    assert "Couldn&#39;t log in: wrong password." in r.text or "Couldn't log in: wrong password." in r.text
    assert calls == [("bb" * 6, "hello", True, "admin"), ("bb" * 6, "nope", False, "admin")]
    r = client.post("/chat/login", data={"csrf": t, "c": c, "password": "x" * 16})
    assert "at most 15 characters" in r.text
    r = client.post("/chat/login", data={"csrf": t, "c": "dm:" + "cc" * 6, "password": "hello"})
    assert "isn&#39;t a room server" in r.text or "isn't a room server" in r.text
    assert len(calls) == 2


def test_saved_room_passwords_stay_out_of_the_export(client):  # noqa: F811
    setup_admin(client)
    db = client.app.state.hub.db
    client.portal.call(db.set_setting, "room_passwords", {"bb" * 32: db.vault.seal("hello")})
    doc = yaml.safe_load(client.get("/settings/export?secrets=on").text)
    assert "room_passwords" not in doc["settings"]
    assert not re.search(r"enc:v1:", client.get("/settings/export?secrets=on").text)


def test_chat_has_an_hourly_limit(client, monkeypatch):  # noqa: F811
    setup_admin(client)
    radio = with_contacts(client, monkeypatch)
    sent = []

    async def send_channel(idx, text):
        sent.append(text)
        return True, "sent"

    monkeypatch.setattr(radio, "send_channel", send_channel)
    from meshhound.web.app import CHAT_PER_HOUR

    t = csrf(client.get("/chat").text)
    for i in range(CHAT_PER_HOUR):
        client.post("/chat/send", data={"csrf": t, "c": "chan:0", "text": f"hi {i}"})
    r = client.post("/chat/send", data={"csrf": t, "c": "chan:0", "text": "one too many"})
    assert "chat messages went out this hour already" in r.text
    assert len(sent) == CHAT_PER_HOUR and "one too many" not in sent
