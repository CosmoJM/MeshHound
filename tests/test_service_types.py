"""T-304c: Docker container, Home Assistant entity and NUT UPS monitors, and the Kuma import of Docker monitors."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from meshhound.kuma import _docker_hosts, convert
from meshhound.monitors import Ctx, clean_config
from meshhound.monitors.services import check_docker, check_homeassistant, check_nut
from tests.test_web import client, csrf, setup_admin  # noqa: F401


class JsonStub:
    """A tiny HTTP/1.1 server, on 127.0.0.1 or on a Unix socket, that answers each path with (status, JSON)."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.seen: list[tuple[str, dict]] = []
        self.port = 0

    async def start(self, unix_path: str | None = None) -> None:
        if unix_path:
            self._server = await asyncio.start_unix_server(self._handle, unix_path)
        else:
            self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
            self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            path = (await r.readline()).split()[1].decode()
            headers = {}
            while (line := await r.readline()) not in (b"\r\n", b""):
                k, _, v = line.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            self.seen.append((path, headers))
            status, doc = self.answers.get(path, (404, {"message": "not found"}))
            body = json.dumps(doc).encode()
            w.write(f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await w.drain()
        finally:
            w.close()


def container(running=True, status="running", code=0, health=None, **more) -> dict:
    state = {"Running": running, "Status": status, "ExitCode": code, **more}
    if health:
        state["Health"] = {"Status": health}
    return {"Id": "3f2a9c1b7d4e", "State": state}


@pytest.fixture
async def docker_sock():
    with tempfile.TemporaryDirectory(dir="/tmp") as d:  # short: a socket path has a 108-byte limit
        stub = JsonStub({})
        await stub.start(str(Path(d) / "docker.sock"))
        try:
            yield stub, str(Path(d) / "docker.sock")
        finally:
            await stub.stop()


@pytest.mark.parametrize(
    ("doc", "require", "ok", "msg"),
    [
        (container(health="healthy"), True, True, "running, healthy"),
        (container(), True, True, "running"),
        (container(health="unhealthy"), True, False, "unhealthy"),
        (container(health="unhealthy"), False, True, "running, unhealthy"),
        (container(health="starting"), True, False, "health check starting"),
        (container(running=False, status="exited", code=137), True, False, "exited (code 137)"),
        (container(running=False, status="created", code=None), True, False, "created"),
        (container(Paused=True), True, False, "paused"),
    ],
)
async def test_docker_container_states(docker_sock, doc, require, ok, msg):
    stub, path = docker_sock
    stub.answers["/containers/nextcloud/json"] = (200, doc)
    cfg = clean_config("docker", {"container": "nextcloud", "docker_host": path, "require_healthy": require})
    res = await check_docker(cfg, 5, Ctx())
    assert (res.ok, res.msg) == (ok, msg)
    assert stub.seen[-1][0] == "/containers/nextcloud/json"


async def test_docker_missing_container_socket_and_tcp(docker_sock):
    _, path = docker_sock
    res = await check_docker(clean_config("docker", {"container": "gone", "docker_host": path}), 5, Ctx())
    assert (res.ok, res.msg) == (False, "no container called gone")
    res = await check_docker(clean_config("docker", {"container": "x", "docker_host": path + ".no"}), 5, Ctx())
    assert not res.ok and res.msg.startswith("can't reach Docker")
    tcp = JsonStub({"/containers/web/json": (200, container(health="healthy"))})
    await tcp.start()
    try:
        cfg = clean_config("docker", {"container": "web", "docker_host": f"tcp://127.0.0.1:{tcp.port}"})
        assert cfg["docker_host"] == f"http://127.0.0.1:{tcp.port}"
        assert (await check_docker(cfg, 5, Ctx())).msg == "running, healthy"
    finally:
        await tcp.stop()


def entity(state: str, unit: str | None = None) -> dict:
    return {"entity_id": "sensor.ups_load", "state": state, "attributes": {"unit_of_measurement": unit} if unit else {}}


@pytest.mark.parametrize(
    ("answer", "op", "expected", "ok", "msg"),
    [
        ((200, entity("23", "%")), "<", "80", True, "sensor.ups_load = 23 %"),
        ((200, entity("93", "%")), "<", "80", False, "sensor.ups_load = 93 %, expected < 80"),
        ((200, entity("on")), "==", "on", True, "sensor.ups_load = on"),
        ((200, entity("off")), "==", "", True, "sensor.ups_load = off"),
        ((200, entity("unavailable")), "!=", "on", False, "unavailable"),
        ((401, {"message": "Unauthorized"}), "==", "", False, "401: check the token"),
        ((404, {"message": "Entity not found."}), "==", "", False, "no entity sensor.ups_load"),
    ],
)
async def test_home_assistant_entity(answer, op, expected, ok, msg):
    stub = JsonStub({"/api/states/sensor.ups_load": answer})
    await stub.start()
    try:
        cfg = clean_config(
            "homeassistant",
            {
                "url": f"http://127.0.0.1:{stub.port}/",
                "token": "test-token",
                "entity_id": "sensor.ups_load",
                "operator": op,
                "expected": expected,
            },
        )
        res = await check_homeassistant(cfg, 5, Ctx())
        assert (res.ok, res.msg) == (ok, msg)
        assert stub.seen[0][1]["authorization"] == "Bearer test-token"
    finally:
        await stub.stop()


class NutStub:
    """upsd's line protocol: USERNAME, PASSWORD, LIST VAR and LOGOUT. Records every line it was sent."""

    def __init__(self, values: dict, login: tuple[str, str] | None = None):
        self.values, self.login = values, login
        self.lines: list[str] = []

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        sent = {}
        try:
            while raw := await r.readline():
                line = raw.decode().strip()
                self.lines.append(line)
                cmd, _, arg = line.partition(" ")
                if cmd in ("USERNAME", "PASSWORD"):
                    sent[cmd] = json.loads(arg)  # the quoting matches JSON's for these tests
                    w.write(b"OK\n")
                elif cmd == "LIST":
                    ups = arg.split()[-1]
                    if ups != "ups":
                        w.write(b"ERR UNKNOWN-UPS\n")
                    elif self.login and (sent.get("USERNAME"), sent.get("PASSWORD")) != self.login:
                        w.write(b"ERR ACCESS-DENIED\n")
                    else:
                        w.write(f"BEGIN LIST VAR {ups}\n".encode())
                        for k, v in self.values.items():
                            w.write(f'VAR {ups} {k} "{v}"\n'.encode())
                        w.write(f"END LIST VAR {ups}\n".encode())
                elif cmd == "LOGOUT":
                    w.write(b"OK Goodbye\n")
                    break
                await w.drain()
        finally:
            w.close()


def ups(status: str, charge="100", runtime="2520", load="18.0") -> dict:
    return {"ups.status": status, "battery.charge": charge, "battery.runtime": runtime, "ups.load": load}


@pytest.mark.parametrize(
    ("values", "form", "ok", "msg"),
    [
        (ups("OL"), {}, True, "on mains, battery 100%, runtime 42 min, load 18%"),
        (ups("OL CHRG", charge="64"), {}, True, "on mains, charging, battery 64%, runtime 42 min, load 18%"),
        (ups("OB DISCHRG", charge="80"), {}, False, "on battery, battery 80%, runtime 42 min, load 18%"),
        (ups("OB", charge="80"), {"on_battery": ""}, True, "on battery, battery 80%, runtime 42 min, load 18%"),
        (ups("OB LB", charge="9", runtime="150"), {"on_battery": ""}, False, "on battery, low battery, battery 9%"),
        (ups("OL", runtime="200"), {"min_runtime": "5"}, False, "on mains, battery 100%, runtime 3 min (below 5 min)"),
        (ups("OL RB"), {}, True, "on mains, replace battery, battery 100%"),
        ({"ups.mfr": 'Example \\"Co\\"'}, {}, False, "the UPS reports no status"),
    ],
)
async def test_nut_ups_status(values, form, ok, msg):
    async with NutStub(values) as nut:
        cfg = clean_config("nut", {"host": "127.0.0.1", "port": nut.port, "on_battery": "on"} | form)
        res = await check_nut(cfg, 5, Ctx())
        assert res.ok == ok and res.msg.startswith(msg)
        assert nut.lines == ["LIST VAR ups", "LOGOUT"]


async def test_nut_login_errors_and_unknown_ups():
    async with NutStub(ups("OL"), login=("monuser", 'pa "ss')) as nut:
        base = {"host": "127.0.0.1", "port": nut.port, "on_battery": "on"}
        res = await check_nut(clean_config("nut", base), 5, Ctx())
        assert (res.ok, res.msg) == (False, "access denied: check the username and password")
        res = await check_nut(clean_config("nut", base | {"username": "monuser", "password": 'pa "ss'}), 5, Ctx())
        assert res.ok and nut.lines[-4:] == ['USERNAME "monuser"', 'PASSWORD "pa \\"ss"', "LIST VAR ups", "LOGOUT"]
        res = await check_nut(clean_config("nut", base | {"ups": "rack"}), 5, Ctx())
        assert (res.ok, res.msg) == (False, "no UPS called rack on this server")


def test_settings_are_checked():
    for mtype, form, why in [
        ("docker", {"container": "a b"}, "Container"),
        ("docker", {"container": "web", "docker_host": "nas.local:2375"}, "socket path"),
        ("homeassistant", {"url": "homeassistant.local", "entity_id": "sensor.x"}, "URL"),
        ("homeassistant", {"url": "http://homeassistant.local:8123", "entity_id": "ups load"}, "Entity ID"),
        ("nut", {"host": "nas.local", "port": "3493", "ups": "my ups"}, "UPS name"),
        ("nut", {"host": "nas.local", "port": "3493", "username": "a\nLOGOUT"}, "line breaks"),
        ("nut", {"host": "nas.local", "port": "70000"}, "Port"),
    ]:
        with pytest.raises(ValueError, match=why):
            clean_config(mtype, form)
    assert clean_config("homeassistant", {"url": "http://ha.local:8123/", "entity_id": "Sensor.X"})["entity_id"] == (
        "sensor.x"
    )


def test_kuma_docker_hosts():
    backup = {
        "dockerHostList": [
            {"id": 1, "name": "local", "dockerType": "socket", "dockerDaemon": "/var/run/docker.sock"},
            {"id": 2, "name": "nas", "dockerType": "tcp", "dockerDaemon": "tcp://192.168.1.20:2375"},
        ]
    }
    hosts = _docker_hosts(backup)
    m, _ = convert({"name": "Web", "type": "docker", "docker_container": "web", "docker_host": 2}, hosts)
    assert m["config"] == {"container": "web", "docker_host": "http://192.168.1.20:2375", "require_healthy": True}
    assert "note" not in m
    m, _ = convert({"name": "DB", "type": "docker", "docker_container": "db", "docker_host": 7}, hosts)
    assert m["config"]["docker_host"] == "/var/run/docker.sock" and "isn't in the backup" in m["note"]
    with pytest.raises(ValueError, match="Container"):  # import_backup lists it as skipped with this reason
        convert({"name": "X", "type": "docker", "docker_host": 1}, hosts)


def test_forms_and_kuma_note(client):  # noqa: F811
    setup_admin(client)
    for t, field in (("docker", "container"), ("homeassistant", "entity_id"), ("nut", "ups")):
        assert f'id="f-{t}-{field}"' in client.get(f"/monitors/new?type={t}").text
    t = csrf(client.get("/settings").text)
    data = json.dumps({"monitorList": [{"name": "Web", "type": "docker", "docker_container": "web", "docker_host": 3}]})
    r = client.post("/settings/import-kuma", data={"csrf": t}, files={"file": ("k.json", data)})
    assert "Added (1)" in r.text and "Check these (1)" in r.text
