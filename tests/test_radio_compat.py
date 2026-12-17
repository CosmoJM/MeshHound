"""meshcore library versions and companion firmware differences: the compatibility check, old protocol versions,
2- and 3-byte path hashes and repeated ACKs (multi-acks), against the fake companion radio."""

import asyncio
import enum
import sys
import time
import tomllib
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meshhound.radio import compat
from meshhound.radio.manager import RadioManager
from meshhound.web.app import create_app
from tests.fakeradio import ADV_REPEATER, FakeCompanion
from tests.test_radio import FAST_BACKOFF, until


async def connected(fake: FakeCompanion, **kw) -> RadioManager:
    await fake.start()
    r = RadioManager(**kw)
    r.BACKOFF = FAST_BACKOFF
    await r.configure({"type": "tcp", "host": "127.0.0.1", "port": fake.port})
    await until(lambda: r.connected)
    return r


# --- the library ---------------------------------------------------------------


def test_installed_library_has_what_meshhound_uses():
    rep = compat.check()
    assert rep.ok, rep.error()
    assert rep.version and rep.warning == compat.version_warning(rep.version)


def test_pin_matches_the_tested_range():
    deps = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())["project"]["dependencies"]
    pin = next(d for d in deps if d.startswith("meshcore"))
    lo, hi = ".".join(map(str, compat.TESTED_MIN)), ".".join(map(str, compat.TESTED_BELOW))
    assert pin == f"meshcore>={lo},<{hi}" and f'"{pin}"' in compat.INSTALL_HINT


@pytest.mark.parametrize(
    ("version", "side"),
    [
        ("2.3.25", None),
        ("2.3.40", None),
        ("2.3.9.1", "older"),
        ("2.4.0", "newer"),
        ("3.1", "newer"),
        ("3.0.0rc1", "newer"),
    ],
)
def test_version_warning(version, side):
    w = compat.version_warning(version)
    if side is None:
        assert w == ""
    else:
        assert w.startswith(
            f"meshcore {version} is {side} than the versions MeshHound is tested with (2.3.25 to 2.3.x)"
        )
        assert compat.INSTALL_HINT in w


def test_missing_api_is_named():
    class Events(enum.Enum):
        DISCONNECTED = 1

    class MeshCore:
        async def connect(self): ...

    handler = type("CommandHandler", (), {"get_bat": lambda self: None})
    mod = types.SimpleNamespace(
        MeshCore=MeshCore,
        EventType=Events,
        TCPConnection=object,
        commands=types.SimpleNamespace(CommandHandler=handler),
    )
    rep = compat.check(mod, version="3.0.0")
    assert not rep.ok
    assert "MeshCore.subscribe" in rep.missing and "commands.send_msg_with_retry" in rep.missing
    assert "EventType.RX_LOG_DATA" in rep.missing and "SerialConnection" in rep.missing
    assert "commands.get_bat" not in rep.missing and "EventType.DISCONNECTED" not in rep.missing
    assert rep.error().startswith("meshcore 3.0.0 lacks what MeshHound needs") and compat.INSTALL_HINT in rep.error()
    assert "newer than" in rep.warning


def test_no_library_at_all(monkeypatch):
    monkeypatch.setitem(sys.modules, "meshcore", None)  # import fails
    rep = compat.check()
    assert not rep.ok and "meshcore library itself" in rep.error()


async def test_radio_stops_with_a_clear_error_when_the_api_changed(monkeypatch):
    broken = compat.Report(version="3.1.0", warning=compat.version_warning("3.1.0"), missing=["EventType.RX_LOG_DATA"])
    monkeypatch.setattr(compat, "check", lambda mod=None: broken)
    states = []

    async def on_status(state, detail):
        states.append((state, detail))

    fake = FakeCompanion()
    await fake.start()
    r = RadioManager(on_status=on_status)
    try:
        await r.configure({"type": "tcp", "host": "127.0.0.1", "port": fake.port})
        await asyncio.wait_for(r._task, 2)  # gives up at once instead of retrying forever
        st = r.status()
        assert st["state"] == "error" and "EventType.RX_LOG_DATA" in st["error"] and not st["connected"]
        assert st["library_version"] == "3.1.0" and "newer than" in st["library_warning"]
        assert states[-1][0] == "error" and compat.INSTALL_HINT in states[-1][1]
        assert fake.connections == 0
    finally:
        await r.stop()
        await fake.stop()


def test_radio_page_and_event_log_show_the_library_error(tmp_path, monkeypatch):
    broken = compat.Report(version="3.1.0", missing=["commands.send_msg_with_retry"])
    monkeypatch.setattr(compat, "check", lambda mod=None: broken)
    app = create_app(str(tmp_path / "w.db"), str(tmp_path))
    with TestClient(app) as c:
        c.post("/setup", data={"username": "admin", "password": "correct horse", "password2": "correct horse"})
        radio = app.state.hub.radio
        c.portal.call(radio.configure, {"type": "tcp", "host": "127.0.0.1", "port": 9})
        deadline = time.monotonic() + 5
        while radio.state != "error" and time.monotonic() < deadline:
            time.sleep(0.02)
        page = c.get("/radio").text
        assert "Can't use the radio" in page and "commands.send_msg_with_retry" in page
        assert "Traceback" not in page and "keeps retrying" not in page
        assert "lacks what MeshHound needs" in c.get("/events").text
        c.portal.call(radio.stop)


# --- firmware differences ------------------------------------------------------


async def test_old_protocol_without_device_details_still_connects():
    fake = FakeCompanion(protocol=2)
    r = await connected(fake)
    try:
        st = r.status()
        assert st["protocol"] == 2 and st["firmware"] is None and st["path_hash_bytes"] is None
        assert st["max_channels"] == 8 and {c["name"] for c in st["channels"]} == {"Public"}
        assert "protocol 2" in st["firmware_warning"] and "Update the companion firmware" in st["firmware_warning"]
    finally:
        await r.stop()
        await fake.stop()


async def test_new_protocol_reports_path_hash_mode():
    fake = FakeCompanion(protocol=10, firmware="v1.14.0", path_hash_mode=2, max_channels=40)
    r = await connected(fake)
    try:
        st = r.status()
        assert (st["protocol"], st["firmware"], st["path_hash_bytes"], st["max_channels"]) == (10, "v1.14.0", 3, 40)
        assert st["firmware_warning"] == ""
    finally:
        await r.stop()
        await fake.stop()


@pytest.mark.parametrize("size", [2, 3])
async def test_multibyte_path_hashes_count_hops_not_bytes(size):
    heard = []

    async def on_heard(h):
        heard.append(h)

    fake = FakeCompanion()
    rpt = fake.add_contact("Hilltop", type=ADV_REPEATER, out_path_len=3, path_hash_size=size)
    fake.add_contact("Flooded", out_path_len=-1)
    r = await connected(fake, on_heard=on_heard)
    try:
        c = r.contacts()[rpt.public_key]
        assert c["out_path_len"] == 3 and c["out_path_hash_mode"] == size - 1
        assert len(bytes.fromhex(c["out_path"])) == 3 * size
        await fake.push_new_contact(rpt.public_key)
        await until(lambda: heard)
        assert heard[0]["path_len"] == 3 and heard[0]["name"] == "Hilltop"
        await fake.push_new_contact(next(k for k, v in fake.contacts.items() if v.name == "Flooded"))
        await until(lambda: len(heard) == 2)
        assert heard[1]["path_len"] is None  # no known path, not -1 hops
    finally:
        await r.stop()
        await fake.stop()


async def test_repeated_ack_neither_double_counts_nor_acks_another_message():
    fake = FakeCompanion(ack_copies=3)
    phone = fake.add_contact("Phone A")
    r = await connected(fake)
    try:
        assert await r.send_dm(phone.public_key, "first") == (True, "acked")
        assert len(fake.sent_dms()) == 1  # acked on the first try, so no retry
        fake.set_ack(False)
        second = asyncio.create_task(r.send_dm(phone.public_key, "second", attempts=1))
        await fake.wait_for(lambda: len(fake.sent_dms()) == 2)
        await fake.repeat_ack()  # a late extra ACK of the first message, while the second waits for its own
        assert await second == (False, "no reply: the message may not have arrived")
    finally:
        await r.stop()
        await fake.stop()
