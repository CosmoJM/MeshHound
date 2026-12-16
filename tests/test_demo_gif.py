"""The README's outage demo (T-505): a real MeshHound server, the fake radio and a fake home lab go through one outage
in a browser, and the screenshots become docs/screenshots/outage-demo.gif.

Runs only when DEMO_GIF names the file to write, with the browser tests' extras installed. In CI it runs in the
browser job and lands in the screenshots artifact. Every name and address here is made up.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from tests.gif import read_png, write_gif

if not os.environ.get("DEMO_GIF"):
    pytest.skip("set DEMO_GIF to the file to write", allow_module_level=True)

from tests.fakeradio import FakeCompanion
from tests.localservers import HttpStub
from tests.test_browser import PASSWORD, Background, free_port, new_page, wait_for

VIEW = {"width": 960, "height": 600}
CHANNEL = 1
LAB = (  # name, path on the fake web server, the monitor it depends on
    ("Router", "/router", None),
    ("NAS", "/nas", "Router"),
    ("Plex", "/plex", "NAS"),
    ("Home Assistant", "/ha", "Router"),
)


async def seed(path: str, web_port: int, radio_port: int) -> None:
    from meshhound.db import DB

    db = DB(path)
    await db.open()
    # long enough that NAS and Plex share one message, as with the default 20 s
    await db.set_setting("batch_seconds", 4)
    await db.set_setting("instance_name", "Home lab")
    await db.set_setting("radio", {"type": "tcp", "host": "127.0.0.1", "port": radio_port})
    await db.execute(
        "INSERT INTO targets(name, kind, config, created) VALUES(?,?,?,?)",
        ("Family channel", "mesh_channel", json.dumps({"channel_idx": CHANNEL}), time.time()),
    )
    ids: dict[str, int] = {}
    for name, url_path, parent in LAB:
        cfg = {
            "url": f"http://127.0.0.1:{web_port}{url_path}",
            "method": "GET",
            "status_codes": "200-399",
            "tls_expiry_days": 0,
        }
        ids[name] = await db.execute(
            "INSERT INTO monitors(name, type, config, interval, retries, timeout, depends_on, created) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (name, "http", json.dumps(cfg), 1, 0, 2, ids.get(parent), time.time()),
        )
    await db.close()


def caption(page, text: str) -> None:
    """A banner across the top of the page for the frame, as the GIF has no sound or subtitles."""
    page.evaluate(
        """t => { let b = document.getElementById('demo-caption');
        if (!b) { b = document.createElement('div'); b.id = 'demo-caption'; document.body.prepend(b); }
        b.textContent = t;
        b.style.cssText = 'position:sticky;top:0;z-index:99;padding:.6rem 1rem;font:600 1.1rem system-ui;' +
          'background:#f28c28;color:#0e1e3c;text-align:center'; }""",
        text,
    )


@pytest.mark.timeout(300)
def test_outage_demo_gif(tmp_path):
    out = Path(os.environ["DEMO_GIF"])
    out.parent.mkdir(parents=True, exist_ok=True)
    bg = Background()
    radio = FakeCompanion(name="Home Base")
    radio.set_channel(CHANNEL, "Family")
    web = HttpStub()
    down: set[str] = set()
    web.status_for = lambda p: 503 if p in down else 200
    bg.run(radio.start())
    bg.run(web.start())
    data = tmp_path / "data"
    data.mkdir()
    bg.run(seed(str(data / "meshhound.db"), web.port, radio.port))
    port = free_port()
    env = {**os.environ, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    log = open(tmp_path / "server.log", "w")  # noqa: SIM115  # closed below
    proc = subprocess.Popen(
        [sys.executable, "-m", "meshhound", "--data", str(data), "serve", "--host", "127.0.0.1", "--port", str(port)],
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
    )
    base = f"http://127.0.0.1:{port}"
    frames, delays = [], []
    try:
        wait_for(lambda: _healthy(base), 30, "server healthy")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # browser not installed
                pytest.skip(f"Chromium isn't available: {e}")
            page = new_page(browser)  # desktop, dark, scale 1
            page.set_viewport_size(VIEW)
            page.goto(base + "/setup")
            page.fill("input[name=username]", "admin")
            page.fill("input[name=password]", PASSWORD)
            page.fill("input[name=password2]", PASSWORD)
            page.click("text=Create admin")
            page.wait_for_url("**/setup/**")  # the setup wizard; the demo already has its radio, monitors and target
            page.goto(base + "/")
            page.click("text=Dismiss")  # the "finish setting up" banner has no place in the demo

            def shot(path: str, text: str, seconds: float) -> None:
                page.goto(base + path)
                caption(page, text)
                frames.append(read_png(page.screenshot()))
                delays.append(round(seconds * 100))

            def dashboard_shows(status: str, n: int) -> bool:
                page.goto(base + "/")
                return page.locator(f".pill[data-status={status}]").count() >= n

            wait_for(lambda: dashboard_shows("up", len(LAB)), 40, "all up")
            shot("/", "Everything is up", 2.0)

            down.update({"/nas", "/plex"})
            wait_for(lambda: radio.sent_to_channel(CHANNEL), 30, "the down alert over the mesh")
            wait_for(lambda: dashboard_shows("down", 2), 30, "NAS and Plex down")
            shot("/", "The NAS goes down, and Plex with it", 2.5)
            shot(f"/chat?c=chan:{CHANNEL}", "One short alert goes out over LoRa to the family channel", 3.0)

            down.clear()
            wait_for(lambda: len(radio.sent_to_channel(CHANNEL)) >= 2, 30, "the up alert over the mesh")
            wait_for(lambda: dashboard_shows("up", len(LAB)), 30, "all up again")
            shot("/", "Back up", 2.0)
            shot(f"/chat?c=chan:{CHANNEL}", "…and one more message when it recovers", 3.0)
            browser.close()
        out.write_bytes(write_gif(frames, delays))
        assert out.stat().st_size > 0
    finally:
        proc.terminate()
        proc.wait(10)
        log.close()
        if os.environ.get("CI"):
            print((tmp_path / "server.log").read_text()[-4000:])
        bg.run(web.stop())
        bg.run(radio.stop())
        bg.stop()


def _healthy(base: str) -> bool:
    try:
        return urllib.request.urlopen(base + "/healthz", timeout=1).status == 200
    except OSError:
        return False
