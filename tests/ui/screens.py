"""Drive a running MeshHound (BASE env) through first-run + a few monitors and save screenshots.
Run in mcr.microsoft.com/playwright/python:v1.49.0-jammy with `pip install playwright==1.49.0`."""

import os

from playwright.sync_api import sync_playwright

BASE = os.environ.get("BASE", "http://127.0.0.1:8787")
OUT = os.environ.get("OUT", "/out")
MONS = [
    ("internet", "Internet", {}),
    ("ping", "Router", {"host": "192.168.1.1"}),
    ("http", "Home Assistant", {"url": "http://homeassistant.local:8123"}),
    ("tcp", "NAS (SMB)", {"host": "nas.local", "port": "445"}),
    ("http", "Audiobookshelf", {"url": "http://127.0.0.1:9/"}),
    ("dns", "DNS", {"hostname": "github.com"}),
    ("push", "Nightly backup", {}),
]

with sync_playwright() as p:
    b = p.chromium.launch()
    for name, vp in (("phone", {"width": 390, "height": 844}), ("desktop", {"width": 1280, "height": 860})):
        pg = b.new_page(
            viewport=vp, device_scale_factor=2 if name == "phone" else 1, color_scheme=os.environ.get("SCHEME", "dark")
        )
        pg.goto(BASE + "/")
        if "/setup" in pg.url:
            pg.screenshot(path=f"{OUT}/{name}-setup.png")
            pg.fill("input[name=username]", "admin")
            pg.fill("input[name=password]", "demo-password-1")
            pg.fill("input[name=password2]", "demo-password-1")
            pg.click("button")
            for mtype, mname, fields in MONS:
                pg.goto(f"{BASE}/monitors/new?type={mtype}")
                pg.fill("input[name=name]", mname)
                for k, v in fields.items():
                    pg.fill(f"input[name={k}]", v)
                if mname == "Router":
                    pg.select_option("select[name=criticality]", "critical")
                pg.fill("input[name=interval]", "20")
                pg.fill("input[name=retries]", "0")
                pg.click("button.primary")
            pg.wait_for_timeout(9000)
        elif "/login" in pg.url:
            pg.fill("input[name=username]", "admin")
            pg.fill("input[name=password]", "demo-password-1")
            pg.click("button")
        for path in ("/", "/monitors/2", "/monitors/new?type=http", "/alerts", "/radio", "/chat", "/settings"):
            pg.goto(BASE + path)
            pg.screenshot(path=f"{OUT}/{name}{path.replace('/', '-').replace('?', '_') or '-home'}.png", full_page=True)
    b.close()
