"""Apprise notifications are sent from a child process, so Apprise's plugins never load into the server."""

import subprocess
import sys

from meshhound import notify
from tests.localservers import HttpStub


async def test_send_reaches_the_service_without_loading_apprise_here():
    web = HttpStub()
    await web.start()
    try:
        ok, info = await notify.send(f"json://127.0.0.1:{web.port}/", "MeshHound: 1 down", "DOWN  NAS: HTTP 503")
    finally:
        await web.stop()
    assert (ok, info) == (True, "sent")
    assert web.posts[0]["title"] == "MeshHound: 1 down" and web.posts[0]["message"] == "DOWN  NAS: HTTP 503"
    assert "apprise" not in sys.modules


async def test_send_reports_a_refusal():
    web = HttpStub()
    web.post_status = 500
    await web.start()
    try:
        ok, info = await notify.send(f"json://127.0.0.1:{web.port}/", "t", "b")
    finally:
        await web.stop()
    assert not ok and info == "service refused the message"


async def test_check_url():
    assert await notify.check_url("ntfy://ntfy.sh/example-topic") == (True, "ok")
    assert await notify.check_url("not a url") == (False, notify.UNKNOWN_URL)


async def test_a_notifier_that_crashes_or_hangs_is_a_failed_send(monkeypatch):
    monkeypatch.setattr(notify.sys, "executable", "/bin/false")
    ok, info = await notify.send("json://127.0.0.1/", "t", "b")
    assert not ok and info.startswith("notifier failed")

    monkeypatch.setattr(notify.sys, "executable", "/bin/sleep")
    real = notify.asyncio.create_subprocess_exec
    monkeypatch.setattr(notify.asyncio, "create_subprocess_exec", lambda *a, **kw: real("/bin/sleep", "30", **kw))
    ok, info = await notify._run({"action": "check", "url": "x"}, timeout=0.5)
    assert (ok, info) == (False, "no answer within 0.5 s")

    monkeypatch.setattr(notify.sys, "executable", "/nonexistent/python")
    monkeypatch.setattr(notify.asyncio, "create_subprocess_exec", real)
    ok, info = await notify.send("json://127.0.0.1/", "t", "b")
    assert not ok and info.startswith("couldn't start the notifier")


def test_bad_input_is_answered_not_raised():
    out = subprocess.run(
        [sys.executable, "-m", "meshhound.notify"], input=b"{not json", capture_output=True, check=True
    ).stdout
    assert b'"ok": false' in out and b"JSONDecodeError" in out
