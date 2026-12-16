"""T-311a: publishing states over MQTT, with Home Assistant discovery, to a small broker run in the test."""

import asyncio
import json
import socket
import sqlite3
import time

import pytest
import yaml

from meshhound import mqtt_out
from meshhound.core import Hub
from meshhound.db import DB, DEFAULT_SETTINGS
from meshhound.monitors import Result, iot
from tests.test_core import FakeRadio, add_monitor, mon
from tests.test_iot_types import _field
from tests.test_web import client, csrf, setup_admin  # noqa: F401

IID = "abcd1234"
CONFIG = f"homeassistant/binary_sensor/meshhound_{IID}"


class Broker:
    """Understands CONNECT, PUBLISH (QoS 0/1), SUBSCRIBE, PINGREQ and DISCONNECT; keeps retained messages."""

    def __init__(self, user="", password=""):
        self.user, self.password = user, password
        self.connects: list[dict] = []
        self.log: list[tuple[str, bytes, bool]] = []
        self.retained: dict[str, bytes] = {}
        self.subs: list[str] = []
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self, port: int = 0) -> "Broker":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        self._server.close()
        for w in self._writers:
            w.close()
        await self._server.wait_closed()

    def tell(self, topic: str, payload: bytes) -> None:
        for w in self._writers:
            w.write(iot.publish_packet(topic, payload))

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self._writers.append(w)
        try:
            _, body = await iot._read_packet(r)
            flags = body[7]
            client_id, pos = _field(body, 10)
            will = None
            if flags & 0x04:
                topic, pos = _field(body, pos)
                n = int.from_bytes(body[pos : pos + 2], "big")
                will = (topic, body[pos + 2 : pos + 2 + n], bool(flags & 0x20), (flags >> 3) & 3)
                pos += 2 + n
            user, pos = _field(body, pos) if flags & 0x80 else ("", pos)
            password, pos = _field(body, pos) if flags & 0x40 else ("", pos)
            self.connects.append({"client_id": client_id, "clean": bool(flags & 2), "will": will, "user": user})
            if (user, password) != (self.user, self.password):
                w.write(b"\x20\x02\x00\x04")
                return
            w.write(b"\x20\x02\x00\x00")
            while True:
                first, body = await iot._read_packet(r)
                kind = first >> 4
                if kind == 3:
                    topic, payload = iot.parse_publish(first, body)
                    self.log.append((topic, payload, bool(first & 1)))
                    if first & 1:
                        self.retained[topic] = payload
                        if not payload:
                            del self.retained[topic]
                    if (first >> 1) & 3:
                        n = int.from_bytes(body[:2], "big")
                        w.write(b"\x40\x02" + body[2 + n : 4 + n])  # PUBACK
                elif kind == 8:
                    self.subs.append(_field(body, 2)[0])
                    w.write(b"\x90\x03" + body[:2] + b"\x00")
                elif kind == 12:
                    w.write(b"\xd0\x00")
                elif kind == 14:
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()


async def until(cond, seconds: float = 3) -> None:
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.02)


@pytest.fixture
async def broker():
    b = await Broker(user="hound", password="s3cret-pw").start()
    try:
        yield b
    finally:
        await b.stop()


@pytest.fixture
async def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(mqtt_out, "BACKOFF", (0.1,))
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    await db.set_setting("instance_id", IID)
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    try:
        yield h
    finally:
        await h.mqtt.stop()
        await db.close()


async def turn_on(h: Hub, b: Broker, password: str = "s3cret-pw") -> None:
    cfg = {"enabled": True, "host": "127.0.0.1", "port": b.port, "username": "hound"}
    await h.db.set_setting("mqtt", DEFAULT_SETTINGS["mqtt"] | cfg | {"password": h.db.vault.seal(password)})
    await h.mqtt.configure()


def count(b: Broker, topic: str, payload: bytes | None = None) -> int:
    return sum(t == topic and (payload is None or p == payload) for t, p, _ in b.log)


async def test_full_sync_will_and_discovery(hub, broker):
    mid = await add_monitor(hub.db, "NAS")
    await hub.record(await mon(hub.db, mid), Result(True, 5.0, "port open"))
    await turn_on(hub, broker)
    await until(lambda: broker.retained.get("meshhound/status") == b"online")
    c = broker.connects[0]
    assert c["will"] == ("meshhound/status", b"offline", True, 1) and c["clean"]
    assert c["client_id"] == f"meshhound-{IID}" and broker.subs == ["homeassistant/status"]
    assert all(retain for _, _, retain in broker.log)
    assert broker.retained[f"meshhound/monitor/{mid}/state"] == b"up"
    attrs = json.loads(broker.retained[f"meshhound/monitor/{mid}/attributes"])
    assert attrs["name"] == "NAS" and attrs["ms"] == 5.0 and attrs["message"] == "port open"
    assert attrs["since"].endswith("+00:00")
    cfg = json.loads(broker.retained[f"{CONFIG}/{mid}/config"])
    assert cfg["unique_id"] == f"meshhound_{IID}_{mid}" and cfg["device_class"] == "connectivity"
    assert cfg["state_topic"] == f"meshhound/monitor/{mid}/state"
    assert cfg["json_attributes_topic"] == f"meshhound/monitor/{mid}/attributes"
    assert cfg["availability_topic"] == "meshhound/status" and cfg["payload_not_available"] == "offline"
    assert cfg["device"]["model"] == "MeshHound" and cfg["device"]["identifiers"] == [f"meshhound_{IID}"]
    assert "configuration_url" not in cfg["device"]
    assert broker.retained["meshhound/radio/state"] == b"connected"
    radio = json.loads(broker.retained[f"{CONFIG}/radio/config"])
    assert radio["state_topic"] == "meshhound/radio/state" and radio["unique_id"] == f"meshhound_{IID}_radio"
    battery = json.loads(broker.retained[f"homeassistant/sensor/meshhound_{IID}/radio_battery/config"])
    assert battery["unit_of_measurement"] == "%" and battery["device_class"] == "battery"
    heard = json.loads(broker.retained[f"homeassistant/sensor/meshhound_{IID}/radio_last_heard/config"])
    assert heard["device_class"] == "timestamp" and heard["state_topic"] == "meshhound/radio/attributes"
    await hub.mqtt.stop()  # a clean stop says offline itself (the will is only for a lost connection)
    await until(lambda: broker.retained.get("meshhound/status") == b"offline")


async def test_state_change_is_published_once(hub, broker):
    mid = await add_monitor(hub.db, "Router")
    await turn_on(hub, broker)
    await until(lambda: broker.retained.get("meshhound/status") == b"online")
    attrs = f"meshhound/monitor/{mid}/attributes"
    before = count(broker, attrs)
    for _ in range(3):  # three failed checks in a row: one change to down
        await hub.record(await mon(hub.db, mid), Result(False, None, "refused"))
    await until(lambda: broker.retained.get(f"meshhound/monitor/{mid}/state") == b"down")
    await asyncio.sleep(0.2)
    assert count(broker, f"meshhound/monitor/{mid}/state", b"down") == 1
    assert count(broker, attrs) == before + 1  # the 2nd and 3rd check are within the attribute interval


async def test_paused_and_deleted_monitors(hub, broker):
    mid = await add_monitor(hub.db, "Printer")
    await turn_on(hub, broker)
    await until(lambda: f"{CONFIG}/{mid}/config" in broker.retained)
    await hub.db.execute("UPDATE monitors SET paused=1 WHERE id=?", (mid,))
    await hub.reload_monitor(mid)
    await until(lambda: broker.retained.get(f"meshhound/monitor/{mid}/state") == b"paused")
    await hub.db.execute("DELETE FROM monitors WHERE id=?", (mid,))
    await hub.reload_monitor(mid)
    gone = [f"meshhound/monitor/{mid}/state", f"meshhound/monitor/{mid}/attributes", f"{CONFIG}/{mid}/config"]
    await until(lambda: not any(t in broker.retained for t in gone))
    assert all(count(broker, t, b"") == 1 for t in gone)


async def test_broker_restart_reconnects_and_resyncs(hub, broker):
    mid = await add_monitor(hub.db, "Camera")
    await turn_on(hub, broker)
    await until(lambda: broker.retained.get("meshhound/status") == b"online")
    await broker.stop()
    await until(lambda: hub.mqtt.state == "error")
    again = await Broker(user="hound", password="s3cret-pw").start(broker.port)  # an empty broker, same port
    try:
        await until(lambda: again.retained.get("meshhound/status") == b"online")
        assert again.retained[f"meshhound/monitor/{mid}/state"] == b"pending"
        assert f"{CONFIG}/{mid}/config" in again.retained and hub.mqtt.state == "connected"
    finally:
        await again.stop()


async def test_home_assistant_restart_gets_discovery_again(hub, broker):
    await turn_on(hub, broker)
    await until(lambda: broker.retained.get("meshhound/status") == b"online")
    before = count(broker, f"{CONFIG}/radio/config")
    broker.tell("homeassistant/status", b"online")
    await until(lambda: count(broker, f"{CONFIG}/radio/config") == before + 1)


async def test_wrong_password_is_plain_backs_off_and_never_logged(hub, broker, caplog):
    await turn_on(hub, broker, password="wrong-pw-123")
    await until(lambda: len(broker.connects) >= 3)
    assert hub.mqtt.state == "error" and hub.mqtt.error == "connection refused by broker (bad username or password)"
    assert hub.mqtt.retry_at and hub.mqtt.attempt >= 2
    events = await hub.db.all("SELECT text FROM events WHERE source='mqtt'")
    assert [e["text"] for e in events] == [hub.mqtt.error]  # once, not once per try
    assert "wrong-pw-123" not in caplog.text and "wrong-pw-123" not in json.dumps(events)
    assert not broker.log


def test_settings_page_test_button_and_export(client, tmp_path):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/settings").text)
    form = {"csrf": t, "host": "192.168.1.10", "port": "1883", "username": "hound", "password": "s3cret-pw"}
    r = client.post("/settings/mqtt", data=form | {"discovery": "on"})
    assert "MQTT is off" in r.text and "s3cret-pw" not in r.text and "saved; leave blank" in r.text
    with sqlite3.connect(tmp_path / "w.db") as con:
        (raw,) = con.execute("SELECT value FROM settings WHERE key='mqtt'").fetchone()
    assert json.loads(raw)["password"].startswith("enc:v1:")
    assert "s3cret-pw" not in client.get("/settings/export").text
    exported = yaml.safe_load(client.get("/settings/export?secrets=on").text)
    assert exported["settings"]["mqtt"]["password"] == "s3cret-pw" and "instance_id" not in exported["settings"]
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    r = client.post("/settings/mqtt/test", data=form | {"host": "127.0.0.1", "port": str(port), "password": ""})
    assert f"connect to 127.0.0.1:{port}: " in r.text and "Couldn" in r.text
    r = client.post("/settings/mqtt", data=form | {"port": "70000"})
    assert "Port: use 1 to 65535" in r.text


async def test_try_connect(broker):
    cfg = {"host": "127.0.0.1", "port": broker.port, "username": "hound", "password": "s3cret-pw"}
    assert await mqtt_out.try_connect(cfg) == ""
    assert "bad username or password" in await mqtt_out.try_connect(cfg | {"password": "nope"})
