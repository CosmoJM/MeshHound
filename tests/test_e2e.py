"""End-to-end alert flows: real Hub loops, the fake radio, a local HTTP service and an Apprise capture server.

Everything listens on 127.0.0.1. Monitors check every second and the alert batch is 0.3 s, so each flow takes a few
seconds of real time.
"""

import asyncio
import json
import time

import pytest

import meshhound.core
from meshhound.core import Hub
from meshhound.db import DB
from tests.fakeradio import FakeCompanion

CHANNEL = 1


async def until(pred, timeout=10.0, what="condition"):
    """Wait for a sync or async predicate."""
    deadline = time.monotonic() + timeout
    while True:
        got = pred()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return got
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} not met in {timeout} s")
        await asyncio.sleep(0.05)


class HttpStub:
    """A tiny HTTP/1.1 server: GET answers with `status`; POST bodies are recorded (the Apprise json:// capture)."""

    def __init__(self):
        self.status = 200
        self.status_for = None  # optional path -> status
        self.posts: list[dict] = []
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            request = await r.readline()
            headers = {}
            while (line := await r.readline()) not in (b"\r\n", b""):
                k, _, v = line.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            body = await r.readexactly(int(headers.get("content-length") or 0))
            if request.startswith(b"POST"):
                self.posts.append(json.loads(body))
                status = 200
            else:
                path = request.split()[1].decode()
                status = self.status_for(path) if self.status_for else self.status
            w.write(f"HTTP/1.1 {status} X\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok".encode())
            await w.drain()
        finally:
            w.close()


class Anchor:
    """A TCP port for the internet monitor to reach. Closing it is 'the internet went away'."""

    def __init__(self):
        self.port = 0
        self._server: asyncio.Server | None = None

    async def up(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port, reuse_address=True)
        self.port = self._server.sockets[0].getsockname()[1]

    async def down(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    @staticmethod
    async def _handle(r, w) -> None:
        w.close()


class Lab:
    def __init__(self, db: DB, hub: Hub, radio: FakeCompanion, web: HttpStub, capture: HttpStub, anchor: Anchor):
        self.db, self.hub, self.radio, self.web, self.capture, self.anchor = db, hub, radio, web, capture, anchor
        self.monitors: dict[str, int] = {}

    async def add_monitor(self, name: str, mtype: str, config: dict, depends_on: str | None = None) -> int:
        mid = await self.db.execute(
            "INSERT INTO monitors(name, type, config, interval, retries, timeout, depends_on, created) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (name, mtype, json.dumps(config), 1, 0, 2, self.monitors.get(depends_on), time.time()),
        )
        self.monitors[name] = mid
        return mid

    async def add_web_monitor(self, name: str, depends_on: str | None = None) -> int:
        url = f"http://127.0.0.1:{self.web.port}/{name.lower()}"
        cfg = {"url": url, "method": "GET", "status_codes": "200-399", "tls_expiry_days": 0}
        return await self.add_monitor(name, "http", cfg, depends_on)

    async def status(self, name: str) -> str | None:
        row = await self.db.one("SELECT status FROM monitor_state WHERE monitor_id=?", (self.monitors[name],))
        return row and row["status"]

    async def wait_status(self, name: str, status: str) -> None:
        async def ok():
            return await self.status(name) == status

        await until(ok, what=f"{name} {status}")

    def mesh(self) -> list[str]:
        return self.radio.sent_to_channel(CHANNEL)

    def apprise(self) -> list[str]:
        return [p["message"] for p in self.capture.posts]


@pytest.fixture
async def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(meshhound.core.secrets, "randbelow", lambda n: 0)  # no random start-up delay
    radio = FakeCompanion(name="Base")
    radio.set_channel(CHANNEL, "Alerts")
    await radio.start()
    web, capture, anchor = HttpStub(), HttpStub(), Anchor()
    await web.start()
    await capture.start()
    await anchor.up()

    db = DB(str(tmp_path / "e2e.db"))
    await db.open()
    await db.set_setting("batch_seconds", 0.3)
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": radio.port})
    for name, kind, cfg in (
        ("Family", "mesh_channel", {"channel_idx": CHANNEL}),
        ("Phone push", "apprise", {"url": f"json://127.0.0.1:{capture.port}/"}),
    ):
        await db.execute(
            "INSERT INTO targets(name, kind, config, created) VALUES(?,?,?,?)",
            (name, kind, json.dumps(cfg), time.time()),
        )
    hub = Hub(db, str(tmp_path))
    hub.radio.BACKOFF = (0.05, 0.1, 0.2)
    lab = Lab(db, hub, radio, web, capture, anchor)
    yield lab
    await hub.stop()
    await db.close()
    for s in (web, capture):
        await s.stop()
    await radio.stop()


async def start(lab: Lab) -> None:
    await lab.hub.start()
    await until(lambda: lab.hub.radio.connected, what="radio connected")
    for name in lab.monitors:
        await lab.wait_status(name, "up")


async def test_down_and_back_up(lab):
    """Service fails → one batch → mesh + Apprise → recovers → UP on both → incident closed."""
    await lab.add_web_monitor("NAS")
    await start(lab)
    assert lab.mesh() == [] and lab.apprise() == []  # pending → up is not news

    lab.web.status = 503
    await until(lambda: lab.mesh() and lab.apprise(), what="down alerts")
    assert lab.mesh() == ["MH DOWN: NAS"]
    assert lab.capture.posts[0]["title"] == "MeshHound: 1 down"
    assert lab.apprise() == ["DOWN  NAS: HTTP 503"]
    inc = await lab.db.one("SELECT * FROM incidents")
    assert inc["ended"] is None and inc["cause"] == "HTTP 503"

    lab.web.status = 200
    await until(lambda: len(lab.mesh()) == 2 and len(lab.apprise()) == 2, what="up alerts")
    assert lab.mesh()[1] == "MH UP: NAS"
    assert lab.apprise()[1].startswith("UP    NAS after ")
    inc = await lab.db.one("SELECT * FROM incidents")
    assert inc["ended"] is not None and inc["ended"] >= inc["started"]
    sent = await lab.db.all("SELECT status FROM outbox ORDER BY id")
    assert [r["status"] for r in sent] == ["sent"] * 4
    assert len(await lab.db.all("SELECT * FROM mesh_messages WHERE direction='out'")) == 2


async def test_internet_outage_holds_apprise_until_it_is_back(lab):
    """Internet down: mesh alerts go out, Apprise waits; internet back: held notifications are released."""
    await lab.add_monitor("Internet", "internet", {"anchors": f"127.0.0.1:{lab.anchor.port}", "min_ok": 1})
    await lab.add_web_monitor("Camera")
    await start(lab)

    await lab.anchor.down()
    lab.web.status = 503
    await lab.wait_status("Internet", "down")
    await lab.wait_status("Camera", "down")
    await until(lambda: any("Camera" in m for m in lab.mesh()), what="mesh alert for the camera")
    assert all("DOWN:" in m for m in lab.mesh())
    await asyncio.sleep(0.5)
    assert lab.apprise() == []
    held = await lab.db.all("SELECT o.status, t.kind FROM outbox o JOIN targets t ON t.id=o.target_id")
    assert {r["status"] for r in held if r["kind"] == "apprise"} == {"held"}

    await lab.anchor.up()
    await lab.wait_status("Internet", "up")
    await until(lambda: any("Camera" in m for m in lab.apprise()), what="held notifications released")
    released = await lab.db.all(
        "SELECT o.status FROM outbox o JOIN targets t ON t.id=o.target_id WHERE t.kind='apprise' AND o.body LIKE '%Camera%'"
    )
    assert {r["status"] for r in released} == {"sent"}
    log = await lab.db.all("SELECT text FROM events WHERE text LIKE 'internet back%'")
    assert log


async def test_dependency_folding_across_batches(lab):
    """Router and NAS fail together: one line, 'Router+1'. A later child failure is reported on its own."""
    await lab.add_web_monitor("Router")
    await lab.add_web_monitor("NAS", depends_on="Router")
    await lab.add_web_monitor("Printer", depends_on="Router")
    await start(lab)

    # the stub answers per path: fail Router and NAS together and keep Printer up for now
    failing = {"/router", "/nas"}
    lab.web.status_for = lambda path: 503 if path in failing else 200
    # Apprise sends from a worker thread, so it can land a moment after the mesh message
    await until(lambda: lab.mesh() and lab.apprise(), what="first batch")
    assert lab.mesh() == ["MH DOWN: Router+1"]
    assert lab.apprise() == ["DOWN  Router: HTTP 503 (+1 dependent)"]

    failing.add("/printer")
    await until(lambda: len(lab.mesh()) == 2, what="second batch")
    # the parent was already reported down in an earlier batch, so the child stands alone
    assert lab.mesh()[1] == "MH DOWN: Printer"

    failing.clear()
    await until(lambda: len(lab.mesh()) == 3, what="recovery batch")
    assert lab.mesh()[2].startswith("MH UP: ")
    assert {n.strip() for n in lab.mesh()[2].removeprefix("MH UP: ").split(",")} == {"Router", "NAS", "Printer"}
    open_incidents = await lab.db.one("SELECT COUNT(*) n FROM incidents WHERE ended IS NULL")
    assert open_incidents["n"] == 0
