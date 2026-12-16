"""Load and soak harness: run a real MeshHound server with many monitors against local fake targets and record its
footprint over time.

    python -m tests.perf.harness --monitors 200 --minutes 30 --out perf-load
    python -m tests.perf.harness --monitors 200 --minutes 360 --radio-drop-minutes 10 --out perf-soak

Everything runs on 127.0.0.1: the fake MeshCore radio (tests/fakeradio.py), an HTTP service, a TCP port, a DNS server
(only when port 53 can be opened, i.e. as root) and an Apprise json:// receiver. The server is a separate process
(`python -m meshhound serve`), so its memory and CPU are measured on their own.

Every `--sample-seconds` it records the server's RSS and CPU, the database size on disk, how many checks ran, the
latency of an authenticated GET /api/status and of GET /healthz. /healthz does no work, so its latency is a stand-in
for event-loop lag. Results go to `<out>/samples.csv` and `<out>/summary.json`, and a Markdown summary is printed.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from tests.fakeradio import ADV_REPEATER, FakeCompanion
from tests.localservers import HttpStub

PASSWORD = "perf-harness-pw"
CHANNEL = 1
TICKS = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")


# --------------------------------------------------------------------------------------------- local fake targets
class TcpSink:
    """Accepts a connection and closes it: enough for a TCP port check."""

    def __init__(self):
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        async def handle(_r, w):
            w.close()

        self._server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()


class DnsStub(asyncio.DatagramProtocol):
    """Answers every A query with 192.168.1.10."""

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        import dns.message
        import dns.rrset

        q = dns.message.from_wire(data)
        r = dns.message.make_response(q)
        for question in q.question:
            r.answer.append(dns.rrset.from_text(question.name, 60, "IN", "A", "192.168.1.10"))
        self.transport.sendto(r.to_wire(), addr)


async def start_dns() -> asyncio.DatagramTransport | None:
    try:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(DnsStub, local_addr=("127.0.0.1", 53))
        return transport
    except OSError:
        return None  # not root: DNS monitors fail fast against a closed port, which is still load


# --------------------------------------------------------------------------------------------- the server process
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Proc:
    """Memory and CPU of a process, read from /proc (Linux)."""

    def __init__(self, pid: int):
        self.pid = pid
        self.last = (time.monotonic(), self.cpu_seconds())

    def rss_mb(self) -> float:
        with open(f"/proc/{self.pid}/statm") as f:
            return int(f.read().split()[1]) * PAGE / 1048576

    def cpu_seconds(self) -> float:
        with open(f"/proc/{self.pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12]) + int(fields[13]) + int(fields[14])) / TICKS  # incl. children

    def cpu_percent(self) -> float:
        now = (time.monotonic(), self.cpu_seconds())
        pct = 100 * (now[1] - self.last[1]) / max(now[0] - self.last[0], 1e-6)
        self.last = now
        return pct


def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def db_mb(data: Path) -> float:
    return sum(p.stat().st_size for p in data.glob("meshhound.db*")) / 1048576


def checks_done(data: Path) -> int:
    with contextlib.closing(sqlite3.connect(f"file:{data / 'meshhound.db'}?mode=ro", uri=True, timeout=5)) as c:
        return c.execute("SELECT COUNT(*) FROM results").fetchone()[0]


async def timed_get(client: httpx.AsyncClient, path: str) -> float | None:
    t0 = time.perf_counter()
    try:
        r = await client.get(path, timeout=10)
    except httpx.HTTPError:
        return None
    return (time.perf_counter() - t0) * 1000 if r.status_code == 200 else None


def pct(values: list[float], q: float) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, int(q * len(values)))]


# ------------------------------------------------------------------------------------------------------- the run
async def run(args) -> dict:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    data = Path(tempfile.mkdtemp(prefix="meshhound-perf-"))
    radio = FakeCompanion(name="Base")
    radio.add_contact("Example Phone")
    radio.add_contact("Example Repeater", type=ADV_REPEATER, last_advert=int(time.time()))
    radio.set_channel(CHANNEL, "Family")
    await radio.start()
    web, tcp = HttpStub(), TcpSink()
    flapping: set[str] = set()
    web.status_for = lambda path: 503 if path in flapping else 200
    await web.start()
    await tcp.start()
    dns_transport = await start_dns()

    port = free_port()
    log = open(out / "server.log", "w")  # noqa: SIM115  # closed in finally
    proc = subprocess.Popen(
        [sys.executable, "-m", "meshhound", "--data", str(data), "serve", "--host", "127.0.0.1", "--port", str(port)],
        stdout=log,
        stderr=subprocess.STDOUT,
        env={**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
    )
    base = f"http://127.0.0.1:{port}"
    client = httpx.AsyncClient(base_url=base, follow_redirects=True, trust_env=False)
    stats = Proc(proc.pid)
    rows: list[dict] = []
    try:
        for _ in range(150):
            if await timed_get(client, "/healthz") is not None:
                break
            await asyncio.sleep(0.2)
        else:
            raise RuntimeError("server didn't start; see server.log")

        # setup: admin, radio, a mesh and an Apprise target
        await client.post("/setup", data={"username": "admin", "password": PASSWORD, "password2": PASSWORD})
        t = csrf((await client.get("/radio")).text)
        await client.post("/radio/settings", data={"csrf": t, "type": "tcp", "host": "127.0.0.1", "port": radio.port})
        for _ in range(100):
            if "pill connected" in (await client.get("/radio")).text:
                break
            await asyncio.sleep(0.2)
        await client.post(
            "/targets/new",
            data={
                "csrf": t,
                "kind": "mesh_channel",
                "name": "Family",
                "channel_idx": CHANNEL,
                "min_criticality": "normal",
            },
        )
        await client.post(
            "/targets/new",
            data={"csrf": t, "kind": "apprise", "name": "Phone", "url": f"json://127.0.0.1:{web.port}/"},
        )

        # idle footprint: radio connected, no monitors
        await asyncio.sleep(args.idle_seconds)
        idle_rss = stats.rss_mb()
        stats.cpu_percent()

        # monitors: a mix of every type, spread over the interval
        kinds = ["http"] * 8 + ["tcp"] * 4 + ["ping"] * 3 + ["dns"] * 2 + ["push"] * 2 + ["internet", "mesh_node"]
        if not shutil.which("ping"):
            kinds = [k for k in kinds if k != "ping"]
        push_paths: list[str] = []
        http_paths: list[str] = []
        for i in range(args.monitors):
            kind = kinds[i % len(kinds)]
            form = {
                "csrf": t,
                "type": kind,
                "name": f"{kind} {i}",
                "interval": args.interval,
                "retries": 1,
                "timeout": 5,
            }
            if kind == "http":
                path = f"/svc/{i}"
                http_paths.append(path)
                form["url"] = f"http://127.0.0.1:{web.port}{path}"
            elif kind == "tcp":
                form |= {"host": "127.0.0.1", "port": tcp.port}
            elif kind == "ping":
                form["host"] = "127.0.0.1"
            elif kind == "dns":
                form |= {"hostname": "nas.local", "server": "127.0.0.1"}
            elif kind == "internet":
                form["anchors"] = f"127.0.0.1:{tcp.port}"
            elif kind == "mesh_node":
                form["node"] = "Example Repeater"
            r = await client.post("/monitors/new", data=form)
            if kind == "push":
                m = re.search(r"/api/push/([A-Za-z0-9_-]+)", r.text)
                if m:
                    push_paths.append(f"/api/push/{m.group(1)}")
        print(f"{args.monitors} monitors added; measuring for {args.minutes} min", flush=True)

        async def pusher():
            while True:
                for p in push_paths:
                    with contextlib.suppress(httpx.HTTPError):
                        await client.get(p)
                await asyncio.sleep(args.interval / 2)

        async def flapper():  # a few services go down and come back, so alerts flow
            rng = random.Random(1)
            while True:
                await asyncio.sleep(args.flap_minutes * 60)
                flapping.clear() if flapping else flapping.update(rng.sample(http_paths, max(1, len(http_paths) // 20)))

        async def dropper():  # the radio link drops, like a reboot or lost Wi-Fi
            while True:
                await asyncio.sleep(args.radio_drop_minutes * 60)
                await radio.drop()

        tasks = [asyncio.create_task(pusher()), asyncio.create_task(flapper())]
        if args.radio_drop_minutes:
            tasks.append(asyncio.create_task(dropper()))

        t_start = time.monotonic()
        checks0 = checks_done(data)
        while (elapsed := time.monotonic() - t_start) < args.minutes * 60:
            await asyncio.sleep(args.sample_seconds)
            row = {
                "minute": round(elapsed / 60, 2),
                "rss_mb": round(stats.rss_mb(), 1),
                "cpu_pct": round(stats.cpu_percent(), 1),
                "db_mb": round(db_mb(data), 2),
                "checks": checks_done(data) - checks0,
                "api_ms": await timed_get(client, "/api/status"),
                "healthz_ms": await timed_get(client, "/healthz"),
            }
            rows.append(row)
            if len(rows) % max(1, int(300 / args.sample_seconds)) == 0:
                print(json.dumps(row), flush=True)
        for task in tasks:
            task.cancel()
        alive = proc.poll() is None
    finally:
        await client.aclose()
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(10)
        log.close()
        await web.stop()
        await tcp.stop()
        if dns_transport:
            dns_transport.close()
        await radio.stop()

    with open(out / "samples.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    minutes = rows[-1]["minute"]
    rss = [r["rss_mb"] for r in rows]
    api = [r["api_ms"] for r in rows]
    lag = [r["healthz_ms"] for r in rows]
    summary = {
        "monitors": args.monitors,
        "interval_s": args.interval,
        "minutes": minutes,
        "radio_drop_minutes": args.radio_drop_minutes,
        "server_alive_at_end": alive,
        "idle_rss_mb": round(idle_rss, 1),
        "rss_mb_first": rss[0],
        "rss_mb_last": rss[-1],
        "rss_mb_max": max(rss),
        "cpu_pct_mean": round(statistics.fmean(r["cpu_pct"] for r in rows), 1),
        "db_mb_end": rows[-1]["db_mb"],
        "db_mb_per_hour": round((rows[-1]["db_mb"] - rows[0]["db_mb"]) * 60 / max(minutes, 1e-6), 2),
        "checks_per_minute": round(rows[-1]["checks"] / max(minutes, 1e-6), 1),
        "expected_checks_per_minute": round(args.monitors * 60 / args.interval, 1),
        "api_ms_p50": pct(api, 0.5),
        "api_ms_p95": pct(api, 0.95),
        "api_failures": sum(v is None for v in api),
        "loop_lag_ms_p50": pct(lag, 0.5),
        "loop_lag_ms_p95": pct(lag, 0.95),
        "loop_lag_ms_max": max((v for v in lag if v is not None), default=None),
        "python": sys.version.split()[0],
    }
    summary = {k: round(v, 1) if isinstance(v, float) else v for k, v in summary.items()}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    shutil.rmtree(data, ignore_errors=True)
    return summary


def markdown(s: dict) -> str:
    lines = ["| Measure | Value |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in s.items()]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--monitors", type=int, default=200)
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--interval", type=int, default=60, help="seconds between checks of each monitor")
    ap.add_argument("--sample-seconds", type=float, default=10)
    ap.add_argument("--idle-seconds", type=float, default=60, help="settle time before the idle RAM reading")
    ap.add_argument("--flap-minutes", type=float, default=5, help="every N min, 5%% of HTTP services go down or up")
    ap.add_argument("--radio-drop-minutes", type=float, default=0, help="drop the radio link every N min (0 = never)")
    ap.add_argument("--out", default="perf-out")
    args = ap.parse_args()
    summary = asyncio.run(run(args))
    print(markdown(summary))
    if not summary["server_alive_at_end"]:
        sys.exit("the server exited during the run; see server.log")


if __name__ == "__main__":
    main()
