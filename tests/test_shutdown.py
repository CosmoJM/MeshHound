"""T-218: graceful shutdown. The alert batch isn't lost, a send in progress finishes, nothing is sent twice."""

import asyncio
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest

from meshhound.core import Change, Hub
from meshhound.db import DB
from tests.test_core import FakeRadio, add_monitor, add_target


@pytest.fixture
async def db(tmp_path):
    d = DB(str(tmp_path / "s.db"))
    await d.open()
    yield d
    await d.close()


class Radio(FakeRadio):
    async def configure(self, cfg):
        pass

    async def stop(self):
        pass


class Sender:
    """Stands in for Apprise: records each send, optionally slowly."""

    def __init__(self, delay=0.0, fail=None):
        self.sent: list[str] = []
        self.delay, self.fail = delay, fail

    async def __call__(self, url, title, body):
        await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        self.sent.append(body)
        return True, "sent"


async def started_hub(db, tmp_path, sender, **kw):
    h = Hub(db, str(tmp_path))
    h.radio = Radio()
    h._apprise = sender
    for k, v in kw.items():
        setattr(h, k, v)
    await h.start()
    return h


async def test_stop_sends_the_waiting_alert_batch(db, tmp_path):
    await db.set_setting("batch_seconds", 3600)  # the batch would wait an hour
    mid = await add_monitor(db, "NAS")
    await add_target(db, "apprise", {"url": "json://example.com"})
    sender = Sender()
    h = await started_hub(db, tmp_path, sender)
    h._pending.append(Change(mid, "NAS", "up", "down", "HTTP 503", "normal", False))
    await h.stop()
    assert sender.sent == ["DOWN  NAS: HTTP 503"]
    assert (await db.one("SELECT status FROM outbox"))["status"] == "sent"
    ev = await db.one("SELECT text FROM events WHERE text LIKE 'MeshHound stopped%'")
    assert ev["text"] == "MeshHound stopped (0 alert(s) waiting to be sent)"


async def test_stop_leaves_the_rest_queued_after_the_grace_time(db, tmp_path):
    tid = await add_target(db, "apprise", {"url": "json://example.com"})
    sender = Sender(delay=0.2)
    h = await started_hub(db, tmp_path, sender, SEND_GRACE=0.3)
    await h.stop()  # outbox loop stopped first so nothing is sent before the test enqueues
    h2 = await started_hub(db, tmp_path, sender, SEND_GRACE=0.3)
    h2._bg[0].cancel()  # no background worker: only stop() sends
    await asyncio.gather(h2._bg[0], return_exceptions=True)
    h2._bg = h2._bg[1:]
    for i in range(10):
        await h2.enqueue(tid, f"alert {i}")
    t0 = time.monotonic()
    await h2.stop()
    assert time.monotonic() - t0 < 1.5
    statuses = [r["status"] for r in await db.all("SELECT status FROM outbox ORDER BY id")]
    assert 1 <= statuses.count("sent") < 10 and "sending" not in statuses
    assert set(statuses) == {"sent", "queued"}

    h3 = await started_hub(db, tmp_path, sender)  # the rest go out on the next start
    await h3.process_outbox()
    await h3.stop()
    assert sorted(sender.sent) == sorted(f"alert {i}" for i in range(10))


async def test_a_send_cut_off_is_not_sent_again(db, tmp_path):
    tid = await add_target(db, "apprise", {"url": "json://example.com"})
    sender = Sender(delay=30)
    h = await started_hub(db, tmp_path, sender, SEND_GRACE=0.1, STOP_LIMIT=0.5)
    await h.enqueue(tid, "DOWN  NAS")
    for _ in range(100):  # wait until the worker has claimed it
        if (await db.one("SELECT status FROM outbox"))["status"] == "sending":
            break
        await asyncio.sleep(0.02)
    t0 = time.monotonic()
    await h.stop()
    assert time.monotonic() - t0 < 2
    assert (await db.one("SELECT status FROM outbox"))["status"] == "sending"

    fast = Sender()
    h2 = await started_hub(db, tmp_path, fast)
    await h2.process_outbox()
    await h2.stop()
    row = await db.one("SELECT status, last_error FROM outbox")
    assert row["status"] == "interrupted" and "not sent again" in row["last_error"]
    assert fast.sent == []
    ev = await db.one("SELECT level FROM events WHERE text LIKE '%were being sent when MeshHound stopped%'")
    assert ev["level"] == "warn"


async def test_a_send_that_raises_is_retried_not_left_claimed(db, tmp_path):
    tid = await add_target(db, "apprise", {"url": "json://example.com"})
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    h._apprise = Sender(fail=RuntimeError("boom"))
    await h.enqueue(tid, "DOWN  NAS")
    await h.process_outbox()
    row = await db.one("SELECT status, attempts, last_error FROM outbox")
    assert row == {"status": "queued", "attempts": 1, "last_error": "RuntimeError: boom"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.timeout(60)
def test_sigterm_stops_the_server_cleanly_within_dockers_10_seconds(tmp_path):
    port = free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "meshhound",
            "--data",
            str(tmp_path),
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
    )
    try:
        for _ in range(150):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/healthz", trust_env=False, timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail("server didn't start")
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        # uvicorn shuts down, then re-raises the signal so the exit status says SIGTERM
        assert proc.wait(timeout=10) in (0, -signal.SIGTERM)
        assert time.monotonic() - t0 < 10
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    db = sqlite3.connect(tmp_path / "meshhound.db")
    texts = [r[0] for r in db.execute("SELECT text FROM events ORDER BY id")]
    db.close()
    assert texts[-1].startswith("MeshHound stopped")
