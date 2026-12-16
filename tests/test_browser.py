"""Browser tests: drive a real MeshHound server with Chromium, take screenshots and run axe accessibility checks.

Needs the `e2e` extra and a browser: `pip install -e ".[dev,e2e]" && playwright install chromium`. Skipped when
either is missing. Screenshots go to $SCREENSHOT_DIR (default: a temp folder).

The server runs as `python -m meshhound serve` in a subprocess. The fake radio and an Apprise json:// receiver run on
an asyncio loop in a background thread, so the tests can inject mesh messages and see what was transmitted.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")
axe_api = pytest.importorskip("axe_playwright_python.sync_playwright")

from tests.fakeradio import FakeCompanion, fake_key  # noqa: E402
from tests.localservers import HttpStub  # noqa: E402

PASSWORD = "demo-password-1"
VIEWS = {
    "narrow": {"width": 320, "height": 640},  # the smallest phones (T-405)
    "phone": {"width": 390, "height": 844},
    "desktop": {"width": 1280, "height": 860},
}
PAGES = (
    "/",
    "/monitors/1",
    "/monitors/1?range=30d",
    "/monitors/1/edit",
    "/monitors/new?type=http",
    "/monitors/new?type=mesh_repeater",
    "/monitors/new?type=json_query",
    "/monitors/new?type=tls_cert",
    "/monitors/new?type=mail",
    "/monitors/new?type=domain",
    "/monitors/new?type=docker",
    "/monitors/new?type=homeassistant",
    "/monitors/new?type=nut",
    "/monitors/new?type=mqtt",
    "/monitors/new?type=snmp",
    "/monitors/new?type=internet",
    "/alerts",
    "/maintenance",
    "/incidents",
    "/radio",
    "/nodes",
    "/nodes/map",
    "/nodes/" + fake_key("Example Repeater"),
    "/chat",
    "/events",
    "/audit",
    "/settings",
    "/api/docs",
    "/users",
    "/account",
    "/offline",
    "/setup/radio",
    "/setup/channel",
    "/setup/target",
    "/setup/monitors",
    "/setup/done",
    "/no-such-page",  # the 404 page
)
BLOCKING = ("serious", "critical")  # axe impact levels that fail the build


class Background:
    """An asyncio loop in a thread, for the fake radio and the Apprise receiver."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro, timeout: float = 10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(pred, timeout: float = 15, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = pred()
        if got:
            return got
        time.sleep(0.2)
    raise AssertionError(f"{what} not met in {timeout} s")


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    bg = Background()
    radio = FakeCompanion(name="Base")
    radio.add_contact("Example Phone")
    radio.add_contact("Example Repeater", type=2, lat=45.0, lon=-100.0)  # made-up positions
    radio.add_contact("Example Hilltop", type=2, lat=45.012, lon=-100.031)
    bg.run(radio.start())
    capture = HttpStub()
    bg.run(capture.start())

    data = tmp_path_factory.mktemp("data")
    port = free_port()
    log = open(data / "server.log", "w")  # noqa: SIM115  # closed below
    env = {**os.environ, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "meshhound", "--data", str(data), "serve", "--host", "127.0.0.1", "--port", str(port)],
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
    )
    base = f"http://127.0.0.1:{port}"

    def healthy():
        try:
            return urllib.request.urlopen(base + "/healthz", timeout=1).status == 200
        except OSError:
            return False

    try:
        wait_for(healthy, 30, "server healthy")
        yield {"base": base, "port": port, "radio": radio, "capture": capture, "bg": bg, "data": data}
    finally:
        proc.terminate()
        proc.wait(10)
        log.close()
        if os.environ.get("CI"):
            print((data / "server.log").read_text()[-4000:])
        bg.run(capture.stop())
        bg.run(radio.stop())
        bg.stop()


@pytest.fixture(scope="module")
def browser():
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # browser not installed
            pytest.skip(f"Chromium isn't available: {e}")
        yield b
        b.close()


@pytest.fixture(scope="module")
def shots() -> Path:
    out = Path(os.environ.get("SCREENSHOT_DIR") or Path(os.environ.get("TMPDIR", "/tmp")) / "meshhound-screens")
    out.mkdir(parents=True, exist_ok=True)
    return out


def new_page(browser, view: str = "desktop", scheme: str = "dark", reduced_motion: str = "no-preference"):
    ctx = browser.new_context(
        viewport=VIEWS[view],
        device_scale_factor=1 if view == "desktop" else 2,
        color_scheme=scheme,
        reduced_motion=reduced_motion,
        accept_downloads=True,
    )
    page = ctx.new_page()
    page.on("dialog", lambda d: d.accept())  # "Delete …?" confirmations
    page.set_default_timeout(15000)
    return page


def flash(page) -> str:
    return page.locator(".flash").inner_text()


def login(page, base: str, username: str = "admin", password: str = PASSWORD) -> None:
    page.goto(base + "/login")
    page.fill("input[name=username]", username)
    page.fill("input[name=password]", password)
    page.click("button.primary")
    page.wait_for_url(re.compile(r"/(\?.*)?$"))


def open_details(page, summary_text: str):
    det = page.locator("details", has=page.locator("summary", has_text=summary_text)).first
    if det.get_attribute("open") is None:
        det.locator("summary").first.click()
    return det


# ----------------------------------------------------------------------------------------------- the full flow
@pytest.mark.timeout(300)
def test_full_flow(browser, lab, shots):
    """First run to logout, as one admin would do it, against the fake radio."""
    base, radio, capture = lab["base"], lab["radio"], lab["capture"]
    page = new_page(browser)

    # first run: create the admin
    page.goto(base + "/")
    assert "/setup" in page.url
    page.fill("input[name=username]", "admin")
    page.fill("input[name=password]", PASSWORD)
    page.fill("input[name=password2]", PASSWORD)
    page.click("text=Create admin")
    page.wait_for_url("**/setup/radio")  # the setup wizard (T-214); this flow uses the regular pages
    assert "Welcome!" in flash(page) and "Step 1 of 5" in page.content()
    page.goto(base + "/radio")

    # radio: the fake companion over TCP
    page.select_option("select[name=type]", "tcp")
    page.fill("input[name=host]", "127.0.0.1")
    page.fill("input[name=port]", str(radio.port))
    with page.expect_navigation():  # a reload while the form posts can detach the page
        page.click("text=Save & connect")

    def connected():
        page.reload()
        return page.locator("h1 .pill.connected").count() == 1

    wait_for(connected, 20, "radio connected")
    assert page.locator("text=Example Phone").count() >= 1

    # private channel
    open_details(page, "Create a private channel")
    slot = page.locator("select[name=idx] option:not([disabled])").first.inner_text().strip()
    page.select_option("select[name=idx]", slot)
    page.fill("#f-name", "Family")  # the radio's own Rename field is also called name
    page.click("text=Create channel")
    page.wait_for_selector("text=Private channel “Family” created")
    secret = page.locator(".card p.mono").inner_text().strip()
    assert re.fullmatch(r"[0-9a-f]{32}", secret)
    assert radio.channels[int(slot)][0] == "Family"

    # alert targets: the new channel and an Apprise receiver
    page.click("text=Send alerts to it")
    page.wait_for_url("**/alerts")
    add = open_details(page, "Add a target")
    add.locator("select[name=kind]").select_option("mesh_channel")
    add.locator("input[name=name]").fill("Family channel")
    add.locator("select[name=channel_idx]").select_option(slot)
    add.locator("text=Add target").click()
    assert "Target saved" in flash(page)
    add = open_details(page, "Add a target")
    add.locator("select[name=kind]").select_option("apprise")
    add.locator("input[name=name]").fill("Phone push")
    add.locator("input[name=url]").fill(f"json://127.0.0.1:{capture.port}/")
    add.locator("text=Add target").click()
    for name in ("Family channel", "Phone push"):
        open_details(page, name).locator("text=Send test").click()
    wait_for(lambda: "MeshHound test message" in radio.sent_to_channel(int(slot)), what="mesh test message")
    wait_for(lambda: any(p["message"] == "MeshHound test message" for p in capture.posts), what="Apprise test")

    # switching type keeps what was typed, with no page reload (T-206)
    page.goto(f"{base}/monitors/new?type=ping")
    page.fill("input[name=name]", "Switcher")
    page.fill("[data-type-fields=ping] input[name=host]", "192.168.1.20")
    page.evaluate("window.__same_page = true")
    page.select_option("#f-type", "tcp")
    assert page.locator("[data-type-fields=tcp] input[name=host]").input_value() == "192.168.1.20"
    assert page.locator("[data-type-fields=ping]").is_hidden()
    page.select_option("#f-type", "http")
    page.fill("[data-type-fields=http] input[name=url]", "http://nas.local/")
    page.select_option("#f-type", "tcp")
    page.select_option("#f-type", "http")
    assert page.locator("[data-type-fields=http] input[name=url]").input_value() == "http://nas.local/"
    assert page.evaluate("window.__same_page") is True
    assert page.locator("input[name=name]").input_value() == "Switcher"

    # one monitor of each type, all aimed at this machine
    port = lab["port"]
    monitors = {
        "ping": ("Router", {"host": "127.0.0.1"}),
        "tcp": ("NAS (SMB)", {"host": "127.0.0.1", "port": str(port)}),
        "http": ("Home Assistant", {"url": f"http://127.0.0.1:{port}/healthz"}),
        "dns": ("DNS", {"hostname": "nas.local", "server": "127.0.0.1"}),
        "internet": ("Internet", {"anchors": f"127.0.0.1:{port}"}),
        "push": ("Nightly backup", {}),
        "mesh_node": ("Solar repeater", {"node": "Example Repeater"}),
    }
    for mtype, (name, fields) in monitors.items():
        page.goto(f"{base}/monitors/new?type={mtype}")
        page.fill("input[name=name]", name)
        for k, v in fields.items():
            page.fill(f"[data-type-fields={mtype}] input[name={k}]", v)
        page.fill("input[name=interval]", "20")
        page.click("form.card button.primary")
        page.wait_for_url(re.compile(r"/monitors/\d+$"))
        assert page.locator("h1").inner_text().startswith(name)
    page.goto(base + "/")
    for _, (name, _) in monitors.items():
        assert page.locator(f"text={name}").count() >= 1

    # pause, resume, delete
    page.click("text=Nightly backup")
    page.click("button:has-text('Pause')")
    assert flash(page) == "Paused."
    page.click("button:has-text('Resume')")
    assert flash(page) == "Resumed."
    page.click("button:has-text('Delete')")
    page.wait_for_url(base + "/")
    assert flash(page) == "Deleted Nightly backup."

    # users
    page.goto(base + "/users")
    page.fill("form[action='/users/new'] input[name=username]", "viewer")
    page.fill("form[action='/users/new'] input[name=password]", "viewer-password")
    page.select_option("form[action='/users/new'] select[name=role]", "user")
    page.click("text=Add user")
    row = page.locator("tr", has_text="viewer")
    assert row.count() == 1
    row.locator("summary").click()
    row.locator("input[name=password]").fill("viewer-password-2")
    row.locator("text=Set password").click()
    page.locator("tr", has_text="viewer").locator("summary").click()
    page.locator("tr", has_text="viewer").locator("button.danger").click()
    page.wait_for_load_state()
    assert page.locator("td", has_text="viewer").count() == 0

    # chat: send to the channel, then a message arrives over the air
    page.goto(f"{base}/chat?c=chan:{slot}")
    page.fill("input[name=text]", "Hello from the browser")
    page.click(".sendrow button")
    wait_for(lambda: "Hello from the browser" in radio.sent_to_channel(int(slot)), what="chat sent")
    lab["bg"].run(radio.inject_channel_msg(int(slot), "Hello back", sender="Example Phone"))
    page.goto(f"{base}/chat?c=chan:{slot}")
    page.wait_for_selector("text=Hello back", timeout=20000)

    # an advert heard over the air shows as "last heard" on the Radio page
    repeater = next(k for k, c in radio.contacts.items() if c.name == "Example Repeater")
    lab["bg"].run(radio.push_advert(repeater))

    def heard():
        page.goto(base + "/radio")
        return " ago</td>" in page.content()

    wait_for(heard, 20, "repeater heard")

    # repeater health (T-301): log in with its password, read its status twice, see the readings and the charts
    page.goto(f"{base}/monitors/new?type=mesh_repeater")
    assert page.locator("input[name=interval]").input_value() == "900"
    page.fill("input[name=name]", "Hill repeater health")
    page.fill("[data-type-fields=mesh_repeater] input[name=node]", "Example Repeater")
    page.fill("[data-type-fields=mesh_repeater] input[name=password]", "hello")
    page.click("form.card button.primary")
    page.wait_for_url(re.compile(r"/monitors/\d+$"))
    health_url = page.url

    def readings(n):
        def got():
            page.goto(health_url)
            return page.locator(".spark").count() >= n if n else "No reading yet" not in page.content()

        return got

    wait_for(readings(0), 30, "first repeater reading")
    radio.contacts[repeater].status = {"bat": 3980, "noise_floor": -108, "airtime": 900, "uptime": 90000}
    page.click("button:has-text('Check now')")
    wait_for(readings(3), 30, "repeater charts")
    assert "3.98 V" in page.content()
    page.screenshot(path=shots / "desktop-dark-repeater-health.png", full_page=True)
    page.goto(health_url + "/edit")
    assert "hello" not in page.locator("[data-type-fields=mesh_repeater]").inner_html()

    # Uptime Kuma import
    kuma = {"monitorList": [{"name": "Printer", "type": "ping", "hostname": "192.168.1.20", "interval": 60}]}
    page.goto(base + "/settings")
    page.set_input_files(
        "form[action='/settings/import-kuma'] input[type=file]",
        {"name": "kuma.json", "mimeType": "application/json", "buffer": json.dumps(kuma).encode()},
    )
    page.click("form[action='/settings/import-kuma'] button")
    page.wait_for_selector("text=Added (1)")

    # YAML export, then restore it (nothing new to add)
    page.goto(base + "/settings")
    with page.expect_download() as dl:
        page.click("text=Download config")
    exported = Path(dl.value.path()).read_text()
    assert "Printer" in exported and "Family channel" in exported
    page.set_input_files(
        "form[action='/settings/import'] input[type=file]",
        {"name": "meshhound.yaml", "mimeType": "application/x-yaml", "buffer": exported.encode()},
    )
    page.click("form[action='/settings/import'] button")
    page.wait_for_load_state()
    assert page.locator(".flash, .error").count() == 1

    # log out and back in
    page.goto(base + "/account")
    page.click("text=Log out")
    page.wait_for_url(re.compile(r"/login"))
    login(page, base)
    assert page.locator("h1").count() >= 1
    page.context.close()


# ---------------------------------------------------------------------------- screenshots and accessibility
@pytest.mark.timeout(300)
@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize("view", list(VIEWS))
def test_pages_screenshots_and_accessibility(browser, lab, shots, view, scheme):
    """Every main page at 320 px, on a phone and on desktop, dark and light: a screenshot, no serious axe
    findings, and no sideways scrolling of the page (a wide table scrolls inside its own box)."""
    base = lab["base"]
    page = new_page(browser, view, scheme)
    page.goto(base + "/login")
    if "/setup" in page.url:
        pytest.skip("needs test_full_flow to set the server up first")
    page.screenshot(path=shots / f"{view}-{scheme}-login.png", full_page=True)
    findings = axe_findings(page, "/login") + sideways_scroll(page, "/login")
    login(page, base)
    for key in list(lab["radio"].contacts):  # heard, so the node pages and the map have something to show
        lab["bg"].run(lab["radio"].push_rx_advert(key))
    for path in PAGES:
        page.goto(base + path)
        name = path.strip("/").replace("/", "-").replace("?", "_").replace("=", "-") or "status"
        page.screenshot(path=shots / f"{view}-{scheme}-{name}.png", full_page=True)
        findings += axe_findings(page, path) + sideways_scroll(page, path)
    page.context.close()
    assert not findings, "accessibility findings:\n" + "\n".join(findings)


def axe_findings(page, path: str) -> list[str]:
    res = axe_api.Axe().run(page)
    out = []
    for v in res.response["violations"]:
        if v["impact"] in BLOCKING:
            targets = ", ".join(str(n["target"]) for n in v["nodes"][:3])
            out.append(f"{path}: {v['id']} ({v['impact']}, {len(v['nodes'])}x) {v['help']} [{targets}]")
    return out


# Elements that reach past the right edge, for the failure message; ones inside a scrolling box are fine.
OVERFLOW_JS = """() => {
  const html = document.documentElement, w = html.clientWidth, out = [];
  for (const el of document.body.querySelectorAll("*")) {
    if (el.getBoundingClientRect().right <= w + 1 || !el.getClientRects().length) continue;
    let p = el.parentElement, clipped = false;
    for (; p && p !== document.body; p = p.parentElement) if (getComputedStyle(p).overflowX !== "visible") clipped = true;
    if (!clipped) out.push(el.tagName.toLowerCase() + (el.classList.length ? "." + [...el.classList].join(".") : ""));
  }
  return { over: html.scrollWidth - w, culprits: out.slice(0, 6) };
}"""


def sideways_scroll(page, path: str) -> list[str]:
    got = page.evaluate(OVERFLOW_JS)
    if got["over"] <= 0:
        return []
    return [
        f"{path}: the page scrolls sideways by {got['over']} px at {page.viewport_size['width']} px [{got['culprits']}]"
    ]


# ------------------------------------------------------------------------------ large text, reduced motion (T-405)
@pytest.mark.timeout(180)
def test_large_text_and_reduced_motion(browser, lab, shots):
    """Text at 200% (as the browser's font-size setting does it) on a phone, with reduced motion asked for: key pages
    still fit the width, and nothing animates."""
    base = lab["base"]
    page = new_page(browser, "phone", reduced_motion="reduce")
    page.goto(base + "/login")
    if "/setup" in page.url:
        pytest.skip("needs test_full_flow to set the server up first")
    login(page, base)
    assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
    findings = []
    for path in ("/", "/monitors/1", "/monitors/new?type=http", "/alerts", "/radio", "/incidents", "/settings"):
        page.goto(base + path)
        page.evaluate("document.documentElement.style.fontSize = '200%'")
        assert page.evaluate("parseFloat(getComputedStyle(document.body).fontSize)") == 32, "body text isn't in rem"
        name = path.strip("/").replace("/", "-").replace("?", "_").replace("=", "-") or "status"
        page.screenshot(path=shots / f"phone-200pc-{name}.png", full_page=True)
        findings += sideways_scroll(page, path)
        running = page.evaluate("document.getAnimations().filter(a => a.playState === 'running').length")
        if running:
            findings.append(f"{path}: {running} animations running with reduced motion on")
    page.context.close()
    assert not findings, "\n".join(findings)


# ------------------------------------------------------------------------------------------- keyboard (T-405)
# Where the focus is after a Tab; marks each element so a second visit before the end shows up as a trap.
FOCUS_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return { end: true };
  const seen = el.hasAttribute("data-kbd-seen");
  el.setAttribute("data-kbd-seen", "");
  const r = el.getBoundingClientRect(), s = getComputedStyle(el), after = getComputedStyle(el, "::after");
  const d = el.closest("details");
  const folded = d && !d.open && !(el.tagName === "SUMMARY" && el.parentElement === d);
  const shown = r.width > 0 && r.height > 0 && s.visibility !== "hidden" && Number(s.opacity) > 0 && !folded
    && !el.closest("[hidden], [inert], [aria-hidden=true]") && r.right > 0 && r.left < document.documentElement.clientWidth;
  const ring = (s.outlineStyle !== "none" && parseFloat(s.outlineWidth) > 0) || after.outlineStyle !== "none";
  return { end: false, seen, skip: el.matches("a.skip"), shown, ring, what: el.outerHTML.slice(0, 120) };
}"""


@pytest.mark.timeout(180)
def test_keyboard(browser, lab):
    """Tab from the top: the first stop is the skip link, every stop is visible and has a focus ring, and Tab gets
    to the end of the page (no trap). On the dashboard, Arrange works from the keyboard and Escape leaves it."""
    base = lab["base"]
    page = new_page(browser)
    page.goto(base + "/login")
    if "/setup" in page.url:
        pytest.skip("needs test_full_flow to set the server up first")
    login(page, base)
    problems = []
    for path in ("/", "/monitors/1", "/monitors/new?type=http", "/alerts", "/chat", "/settings", "/users"):
        page.goto(base + path)
        page.keyboard.press("Tab")
        first = page.evaluate(FOCUS_JS)
        assert first["skip"] and first["shown"], f"{path}: first Tab stop is {first}"
        page.keyboard.press("Enter")
        assert page.evaluate("document.activeElement.id") == "main", f"{path}: the skip link didn't move the focus"
        for _ in range(400):
            page.keyboard.press("Tab")
            at = page.evaluate(FOCUS_JS)
            if at["end"] or at["skip"]:
                break
            if at["seen"]:
                problems.append(f"{path}: Tab came back to {at['what']} before the end of the page")
                break
            if not at["shown"]:
                problems.append(f"{path}: focus on a hidden element {at['what']}")
            elif not at["ring"]:
                problems.append(f"{path}: no focus ring on {at['what']}")
    assert not problems, "\n".join(problems)

    # Arrange: move the first card down and back up with Enter on its arrow buttons, then leave with Escape.
    page.goto(base + "/")
    order = "[...document.querySelectorAll('.dash .grid')[0].children].map(t => t.dataset.id)"
    before = page.evaluate(order)
    assert len(before) >= 2
    page.focus("[data-dash-mode=arranging]")
    page.keyboard.press("Enter")
    page.focus(f".tile[data-id='{before[0]}'] [data-move='1']")
    page.keyboard.press("Enter")
    assert page.evaluate(order)[:2] == [before[1], before[0]]
    assert page.evaluate("document.activeElement.dataset.move") == "1"  # still on the same arrow
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Enter")
    assert page.evaluate(order) == before
    page.keyboard.press("Escape")
    assert page.get_attribute("[data-dash-mode=arranging]", "aria-pressed") == "false"
    assert page.evaluate("document.activeElement.dataset.dashMode") == "arranging"
    page.context.close()


# ------------------------------------------------------------------------------------ under a sub-path (T-406)
@pytest.mark.timeout(120)
def test_served_under_a_root_path(browser, tmp_path):
    """`serve --root-path /meshhound`, as behind a proxy at example.com/meshhound/: setup, a monitor, the stylesheet
    and the dashboard's live refresh all stay under the prefix."""
    port = free_port()
    log = open(tmp_path / "server.log", "w")  # noqa: SIM115  # closed below
    env = {**os.environ, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    cmd = [sys.executable, "-m", "meshhound", "--data", str(tmp_path), "serve", "--host", "127.0.0.1"]
    proc = subprocess.Popen([*cmd, "--port", str(port), "--root-path", "/meshhound"], stdout=log, stderr=log, env=env)
    base = f"http://127.0.0.1:{port}/meshhound"

    def healthy():
        try:
            return urllib.request.urlopen(base + "/healthz", timeout=1).status == 200
        except OSError:
            return False

    try:
        wait_for(healthy, 30, "server healthy")
        page = new_page(browser)
        page.goto(base)
        page.wait_for_url("**/meshhound/setup")
        page.fill("input[name=username]", "admin")
        page.fill("input[name=password]", PASSWORD)
        page.fill("input[name=password2]", PASSWORD)
        page.click("text=Create admin")
        page.wait_for_url("**/meshhound/setup/radio")
        assert page.evaluate("getComputedStyle(document.body).backgroundColor") != "rgba(0, 0, 0, 0)"  # CSS loaded
        page.goto(base + "/monitors/new?type=push")
        page.fill("input[name=name]", "Nightly backup")
        page.click("form.card button.primary")
        page.wait_for_url(re.compile(r"/meshhound/monitors/\d+$"))
        assert f"{base}/api/push/" in page.content()
        with page.expect_response(lambda r: r.url == base + "/api/status", timeout=20000) as status:
            page.goto(base + "/")
        assert status.value.ok
        page.context.close()
    finally:
        proc.terminate()
        proc.wait(10)
        log.close()
