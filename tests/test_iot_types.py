"""T-304d: MQTT topic and SNMP value monitors, and the Kuma import of both."""

import asyncio
import json
import re
import shutil
import ssl

import pytest

from meshhound.db import DB
from meshhound.kuma import convert, import_backup
from meshhound.monitors import Ctx, clean_config, iot
from meshhound.monitors.net import _children, _tlv
from tests.test_web import client, csrf, setup_admin  # noqa: F401


# --- a fake MQTT broker -------------------------------------------------------------------------
def _field(body: bytes, pos: int) -> tuple[str, int]:
    n = int.from_bytes(body[pos : pos + 2], "big")
    return body[pos + 2 : pos + 2 + n].decode(), pos + 2 + n


class Broker:
    """Answers CONNECT and SUBSCRIBE, then sends `messages` (topic, payload, retained); records what it got."""

    def __init__(self, messages=(), user="", password="", retained_first=False, suback=0):
        self.messages, self.user, self.password = list(messages), user, password
        self.retained_first, self.suback = retained_first, suback
        self.got: list[int] = []  # packet types the client sent
        self.connect: dict = {}
        self.topic = ""
        self.port = 0

    async def start(self, tls: ssl.SSLContext | None = None) -> "Broker":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=tls)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    def _publish(self, topic: str, payload: bytes, retain: bool) -> bytes:
        return iot._packet(0x30 | retain, iot._mqtt_str(topic) + payload)

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            first, body = await iot._read_packet(r)
            self.got.append(first >> 4)
            flags = body[7]
            client_id, pos = _field(body, 10)
            user, pos = _field(body, pos) if flags & 0x80 else ("", pos)
            password, pos = _field(body, pos) if flags & 0x40 else ("", pos)
            self.connect = {"client_id": client_id, "clean": bool(flags & 2), "user": user, "password": password}
            if (user, password) != (self.user, self.password):
                w.write(b"\x20\x02\x00\x04")
                return
            w.write(b"\x20\x02\x00\x00\xd0\x00")  # CONNACK, then a stray PINGRESP the client must skip
            first, body = await iot._read_packet(r)
            self.got.append(first >> 4)
            self.topic, _ = _field(body, 2)
            suback = b"\x90\x03" + body[:2] + bytes([self.suback])
            out = [self._publish(t, p, retain) for t, p, retain in self.messages]
            w.write(b"".join(out) + suback if self.retained_first else suback + b"".join(out))
            await w.drain()
            while True:
                first, _ = await iot._read_packet(r)
                self.got.append(first >> 4)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()


@pytest.fixture
async def broker(request):
    b = await Broker(**getattr(request, "param", {})).start()
    try:
        yield b
    finally:
        await b.stop()


def mqtt_cfg(b: Broker, **more) -> dict:
    return clean_config("mqtt", {"host": "127.0.0.1", "port": str(b.port), "topic": "home/ups/status"} | more)


@pytest.mark.parametrize(
    "broker", [{"messages": [("home/ups/status", b"OL", True)], "retained_first": True}], indirect=True
)
async def test_mqtt_retained_message(broker):
    res = await iot.check_mqtt(mqtt_cfg(broker, expected="OL"), 2, Ctx())
    assert res.ok and res.msg == "home/ups/status = OL"
    await asyncio.sleep(0.05)
    assert broker.got == [1, 8, 14]  # CONNECT, SUBSCRIBE, DISCONNECT: never a PUBLISH
    assert re.fullmatch(r"meshhound-[0-9a-f]{4}", broker.connect["client_id"]) and broker.connect["clean"]
    res = await iot.check_mqtt(mqtt_cfg(broker, expected="OB"), 2, Ctx())
    assert not res.ok and res.msg == "home/ups/status = OL, expected OB"
    assert (await iot.check_mqtt(mqtt_cfg(broker), 2, Ctx())).ok  # blank expected: any message is up


BIG = json.dumps({"data": {"temp": 21.5, "pad": "x" * 300}}).encode()  # a two-byte remaining length


@pytest.mark.parametrize("broker", [{"messages": [("home/garage/sensor", BIG, False)]}], indirect=True)
async def test_mqtt_json_path_and_wildcard(broker):
    cfg = mqtt_cfg(broker, topic="home/+/sensor", json_path="data.temp", operator="<", expected="30")
    res = await iot.check_mqtt(cfg, 2, Ctx())
    assert broker.topic == "home/+/sensor"
    assert res.ok and res.msg == "home/garage/sensor data.temp = 21.5"
    res = await iot.check_mqtt(cfg | {"json_path": "data.humidity"}, 2, Ctx())
    assert not res.ok and res.msg == "data.humidity not found in the message on home/garage/sensor"


@pytest.mark.parametrize(
    "broker", [{"messages": [("home/x", b"1", False)], "user": "mon", "password": "pw"}], indirect=True
)
async def test_mqtt_credentials(broker):
    res = await iot.check_mqtt(mqtt_cfg(broker, username="mon", password="wrong"), 2, Ctx())
    assert not res.ok and res.msg == "connection refused by broker (bad username or password)"
    assert (await iot.check_mqtt(mqtt_cfg(broker, username="mon", password="pw"), 2, Ctx())).ok
    assert broker.connect == {"client_id": broker.connect["client_id"], "clean": True, "user": "mon", "password": "pw"}


async def test_mqtt_timeout_and_refused_subscription(broker):
    res = await iot.check_mqtt(mqtt_cfg(broker, topic="home/x"), 0.5, Ctx())
    assert not res.ok and res.msg == "no message on home/x within 0.5 s"
    broker.suback = 0x80
    res = await iot.check_mqtt(mqtt_cfg(broker, topic="home/x"), 2, Ctx())
    assert not res.ok and res.msg == "broker refused the subscription to home/x"


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl command not installed")
async def test_mqtt_over_tls(tmp_path):
    from tests.test_net_types import make_cert, server_ctx

    b = await Broker(messages=[("home/ups/status", b"OL", True)]).start(server_ctx(make_cert(tmp_path, 30)))
    try:
        res = await iot.check_mqtt(mqtt_cfg(b, tls="on"), 2, Ctx())
        assert not res.ok and res.msg.startswith("not trusted")  # self-signed
        assert (await iot.check_mqtt(mqtt_cfg(b, tls="on", ignore_tls="on"), 2, Ctx())).ok
    finally:
        await b.stop()


async def test_remaining_length_encoding():
    for n in (0, 127, 128, 16383, 16384, 200000):
        r = asyncio.StreamReader()
        r.feed_data(iot._packet(0x30, b"\0" * n))
        assert (await iot._read_packet(r)) == (0x30, b"\0" * n)
    assert iot._packet(0x30, b"\0" * 321)[1:3] == b"\xc1\x02"
    r = asyncio.StreamReader()
    r.feed_data(b"\x30\xff\xff\xff\xff\x01")
    with pytest.raises(iot.Refused):
        await iot._read_packet(r)


def test_mqtt_settings_are_checked():
    for topic in ("home/#/x", "home+", ""):
        with pytest.raises(ValueError, match="Topic"):
            iot.validate_mqtt({"topic": topic})
    with pytest.raises(ValueError, match="JSON path"):
        iot.validate_mqtt({"topic": "a/#", "json_path": "$sum(x)"})


# --- a fake SNMP agent ---------------------------------------------------------------------------
def response(request_id: int, tag: int, raw: bytes, oid: str, error: int = 0) -> bytes:
    bind = iot._ber(0x30, iot._ber(0x30, iot.ber_oid(oid) + iot._ber(tag, raw)))
    pdu = iot._ber(0xA2, iot.ber_int(request_id) + iot.ber_int(error) + iot.ber_int(0) + bind)
    return iot._ber(0x30, iot.ber_int(1) + iot._ber(0x04, b"public") + pdu)


class Agent(asyncio.DatagramProtocol):
    """Decodes each GetRequest and answers with `value` (tag, raw), only for the right community."""

    def __init__(self, value=(0x43, b"\x01\xe2\x40"), community="public"):  # TimeTicks 123456
        self.value, self.community = value, community
        self.seen: list[dict] = []
        self.stray_first = False  # answer with a wrong request id before the right one
        self.error = 0

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        _, start, end = _tlv(data, 0)
        version, community, pdu = _children(data, start, end)
        rid, _, _, binds = _children(data, pdu[1], pdu[2])
        bind = _children(data, binds[1], binds[2])[0]
        oid = _children(data, bind[1], bind[2])[0]
        req = {
            "version": data[version[1]],
            "community": data[community[1] : community[2]].decode(),
            "id": int.from_bytes(data[rid[1] : rid[2]], "big"),
            "pdu": pdu[0],
            "oid": iot._oid_text(data[oid[1] : oid[2]]),
        }
        self.seen.append(req)
        if req["community"] != self.community:
            return  # agents ignore a wrong community
        if self.stray_first:
            self.transport.sendto(response(req["id"] + 1, 0x02, b"\x07", req["oid"]), addr)
        self.transport.sendto(response(req["id"], *self.value, req["oid"], self.error), addr)


@pytest.fixture
async def agent():
    transport, proto = await asyncio.get_running_loop().create_datagram_endpoint(Agent, local_addr=("127.0.0.1", 0))
    proto.port = transport.get_extra_info("sockname")[1]
    try:
        yield proto
    finally:
        transport.close()


def snmp_cfg(agent, **more) -> dict:
    return clean_config("snmp", {"host": "127.0.0.1", "port": str(agent.port), "oid": "1.3.6.1.2.1.1.3.0"} | more)


async def test_snmp_get_uptime(agent):
    res = await iot.check_snmp(snmp_cfg(agent), 2, Ctx())
    assert res.ok and res.msg == "1.3.6.1.2.1.1.3.0 = 123456 (up 20 min)"
    assert agent.seen[0] | {"id": 0} == {
        "version": 1, "community": "public", "id": 0, "pdu": 0xA0, "oid": "1.3.6.1.2.1.1.3.0",
    }  # fmt: skip
    res = await iot.check_snmp(snmp_cfg(agent, version="v1", operator=">", expected="200000"), 2, Ctx())
    assert agent.seen[-1]["version"] == 0
    assert not res.ok and res.msg == "1.3.6.1.2.1.1.3.0 = 123456 (up 20 min), expected > 200000"


async def test_snmp_ignores_a_wrong_request_id_and_community(agent):
    agent.stray_first = True
    assert (await iot.check_snmp(snmp_cfg(agent, expected="123456"), 2, Ctx())).ok
    agent.community = "s3cret"
    res = await iot.check_snmp(snmp_cfg(agent), 0.6, Ctx())
    assert not res.ok and res.msg == "no answer (check the community string)"
    assert len(agent.seen) == 3  # sent again halfway through the timeout
    res = await iot.check_snmp(snmp_cfg(agent, community="s3cret"), 2, Ctx())
    assert res.ok and agent.seen[-1]["community"] == "s3cret"


async def test_snmp_missing_values(agent):
    for tag, why in ((0x80, "no such object"), (0x81, "no such instance"), (0x82, "end of MIB view")):
        agent.value = (tag, b"")
        res = await iot.check_snmp(snmp_cfg(agent), 2, Ctx())
        assert not res.ok and res.msg == f"1.3.6.1.2.1.1.3.0: {why}"
    agent.value, agent.error = (0x05, b""), 2  # SNMPv1 says noSuchName with an error status
    res = await iot.check_snmp(snmp_cfg(agent, version="v1"), 2, Ctx())
    assert not res.ok and res.msg == "1.3.6.1.2.1.1.3.0: no such name"


async def test_snmp_closed_port():
    res = await iot.check_snmp(
        clean_config("snmp", {"host": "127.0.0.1", "port": "9", "oid": "1.3.6.1.2.1.1.5.0"}), 1, Ctx()
    )
    assert not res.ok and ("refused the connection" in res.msg or res.msg == "no answer (check the community string)")


@pytest.mark.parametrize(
    "tag, raw, value",
    [
        (0x02, b"\xff\x38", -200),
        (0x02, b"\x00\x80", 128),
        (0x04, b"nas.local\x00", "nas.local"),
        (0x04, b"\x00\x11\x22\xaa", "00:11:22:aa"),
        (0x06, iot.ber_oid("1.3.6.1.4.1.8072.3.2.10")[2:], "1.3.6.1.4.1.8072.3.2.10"),
        (0x40, bytes([192, 168, 1, 20]), "192.168.1.20"),
        (0x41, b"\xff\xff\xff\xff", 4294967295),
        (0x42, b"\x2a", 42),
        (0x43, b"\x01\x00", 256),
        (0x46, (2**63).to_bytes(9, "big"), 2**63),
        (0x05, b"", None),
    ],
)
def test_snmp_value_decoding(tag, raw, value):
    assert iot.decode_value(tag, raw) == value
    assert iot.parse_response(response(5, tag, raw, "1.3.6.1.2.1.1.1.0"))[1:] == (0, "1.3.6.1.2.1.1.1.0", tag, raw)


def test_snmp_settings_and_wording():
    for bad in ("1.3.x", "3.1.2", "1.40.1", "1", "1.3.6.99999999999"):
        with pytest.raises(ValueError, match="OID"):
            iot.validate_oid(bad)
    assert iot.validate_oid(" .1.3.6.1.2.1.1.3.0 ") == "1.3.6.1.2.1.1.3.0"
    assert iot.validate_oid("2.999.1") == "2.999.1" and iot.ber_oid("2.999.1")[2:] == b"\x88\x37\x01"
    with pytest.raises(iot.Missing):
        iot.decode_value(0x80, b"")
    with pytest.raises(ValueError):
        iot.parse_response(b"\x30\x03\x02\x01")
    assert iot.uptime_text(100 * (2 * 86400 + 3 * 3600 + 25 * 60)) == "2 d 3 h 25 min"


# --- Uptime Kuma import and the forms ------------------------------------------------------------
KUMA_MQTT = {
    "name": "UPS",
    "type": "mqtt",
    "hostname": "mqtts://nas.local",
    "port": 8883,
    "mqttTopic": "home/ups/status",
    "mqttUsername": "mon",
    "mqttPassword": "s3cret",
    "mqttSuccessMessage": "OL",
}
KUMA_SNMP = {
    "name": "Switch",
    "type": "snmp",
    "hostname": "192.168.1.2",
    "port": 161,
    "snmpOid": "1.3.6.1.2.1.1.3.0",
    "snmpVersion": "2c",
    "radiusPassword": "c0mmunity",
    "jsonPathOperator": ">",
    "expectedValue": "1000",
}


def test_kuma_mqtt():
    m, _ = convert(KUMA_MQTT)
    c = m["config"]
    assert (m["type"], c["host"], c["port"], c["tls"], c["topic"]) == (
        "mqtt",
        "nas.local",
        8883,
        True,
        "home/ups/status",
    )
    assert (c["operator"], c["expected"], c["username"], c["password"]) == ("contains", "OL", "mon", "s3cret")
    plain, _ = convert({**KUMA_MQTT, "hostname": "mqtt://192.168.1.5:1883/", "port": None})
    assert (plain["config"]["host"], plain["config"]["port"], plain["config"]["tls"]) == ("192.168.1.5", None, False)
    j, _ = convert({**KUMA_MQTT, "mqttCheckType": "json-query", "jsonPath": "data.state", "expectedValue": "on"})
    assert (j["config"]["json_path"], j["config"]["operator"], j["config"]["expected"]) == ("data.state", "==", "on")
    assert convert({**KUMA_MQTT, "hostname": "wss://nas.local"}) == (None, "MQTT over WebSocket isn't supported")
    with pytest.raises(ValueError, match="Topic"):
        convert({**KUMA_MQTT, "mqttTopic": ""})


def test_kuma_snmp():
    m, _ = convert(KUMA_SNMP)
    c = m["config"]
    assert (m["type"], c["version"], c["community"], c["oid"], c["operator"], c["expected"]) == (
        "snmp", "v2c", "c0mmunity", "1.3.6.1.2.1.1.3.0", ">", "1000",
    )  # fmt: skip
    assert "note" not in m
    v1, _ = convert({**KUMA_SNMP, "snmpVersion": "1", "radiusPassword": None})
    assert v1["config"]["version"] == "v1" and v1["config"]["community"] == "" and "public" in v1["note"]
    assert convert({**KUMA_SNMP, "snmpVersion": "3"}) == (None, "SNMPv3 isn't supported (only v1 and v2c)")
    with pytest.raises(ValueError, match="OID"):
        convert({**KUMA_SNMP, "snmpOid": "sysUpTime.0"})


async def test_kuma_import_seals_mqtt_and_snmp_secrets(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    await db.open()
    try:
        res = await import_backup(db, json.dumps({"monitorList": [KUMA_MQTT, KUMA_SNMP]}))
        assert res["added"] == ["UPS", "Switch"]
        rows = {r["type"]: json.loads(r["config"]) for r in await db.all("SELECT type, config FROM monitors")}
        assert rows["mqtt"]["password"].startswith("enc:v1:") and db.vault.open(rows["mqtt"]["password"]) == "s3cret"
        assert db.vault.open(rows["snmp"]["community"]) == "c0mmunity"
    finally:
        await db.close()


def test_mqtt_and_snmp_forms(client):  # noqa: F811
    setup_admin(client)
    page = client.get("/monitors/new?type=mqtt").text
    assert 'id="f-mqtt-topic"' in page and 'id="f-snmp-community" name="community" type="password"' in page
    form = {"csrf": csrf(page), "type": "snmp", "name": "Switch", "host": "192.168.1.2", "port": "161"}
    assert "OID: use dotted numbers" in client.post("/monitors/new", data=form | {"oid": "sysUpTime"}).text
    r = client.post("/monitors/new", data=form | {"oid": "1.3.6.1.2.1.1.3.0", "community": "c0mmunity"})
    assert re.search(r"/monitors/\d+", str(r.url))
