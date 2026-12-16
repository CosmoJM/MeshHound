"""Small screens, large text, the keyboard and reduced motion (T-405): quick checks without a browser.

tests/test_browser.py checks the same things in Chromium (CI only): no sideways page scroll at 320 px or with
text at 200%, and the Tab order from the top of the page.
"""

import re
from pathlib import Path

import pytest

from tests.test_web import client, setup_admin  # noqa: F401  # fixture

WEB = Path(__file__).resolve().parent.parent / "meshhound" / "web"
CSS = (WEB / "static" / "style.css").read_text()
JS = (WEB / "static" / "app.js").read_text()
TEMPLATES = sorted((WEB / "templates").glob("*.html"))
FOCUSABLE = re.compile(r"<(a|button|input|select|textarea|summary)\b[^>]*>")


def without_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def test_reduced_motion_and_focus_rings():
    assert "@media (prefers-reduced-motion:reduce)" in CSS
    # one ring for everything the keyboard can reach, not only for a few classes
    assert re.search(r"(^|\})\s*:focus-visible\s*\{\s*outline:", CSS, re.M)
    assert "prefers-reduced-motion: reduce" in JS  # the script checks it before it scrolls anything smoothly


def px_font_sizes(css: str) -> list[str]:
    """`font-size` (or `font`) in px, unless the same line has a comment saying why."""
    bad = []
    for n, line in enumerate(css.splitlines(), 1):
        for m in re.finditer(r"\bfont(?:-size)?\s*:([^;}]*)", line):
            if re.search(r"\d(?:\.\d+)?px", m.group(1)) and "/*" not in line[m.end() :]:
                bad.append(f"line {n}: {m.group(0).strip()}")
    return bad


def test_font_sizes_follow_the_browser_setting():
    assert px_font_sizes(CSS) == [], "use rem or em, so a larger browser font size still lays out"
    assert px_font_sizes("p{font-size:14px}\nh1{font:700 20px/1 sans-serif}") == [
        "line 1: font-size:14px",
        "line 2: font:700 20px/1 sans-serif",
    ]
    assert px_font_sizes("input{font-size:max(1rem,16px)} /* iOS zooms in under 16px */") == []
    assert "-webkit-text-size-adjust:100%" in CSS
    assert not re.search(r"(^|\})\s*(html|:root)\s*\{[^}]*font-size", CSS, re.M)  # keeps the user's default


def test_viewport_heights_have_a_dvh_value():
    """iOS Safari's 100vh is taller than the visible page; dvh fixes it, with vh first for older browsers."""
    for block in re.findall(r"\{([^{}]*)\}", without_comments(CSS)):
        if re.search(r"\d(?:\.\d+)?vh\b", block):
            assert "dvh" in block, block


def test_no_css_newer_than_our_browsers():
    css = without_comments(CSS)
    for feature in (":has(", "color-mix(", "@container", "@layer", "&"):  # & is nesting
        assert feature not in css, feature


def test_every_table_scrolls_in_a_wrapper():
    for path in TEMPLATES:
        html = path.read_text()
        assert html.count("<table") == html.count('<div class="table-wrap"><table'), path.name
    assert ".table-wrap{max-width:100%;overflow-x:auto;overflow-y:hidden}" in CSS


def test_base_template():
    base = (WEB / "templates" / "base.html").read_text()
    assert re.search(r'<meta name="viewport" content="[^"]*viewport-fit=cover', base)
    assert '<main id="main" tabindex="-1">' in base


@pytest.mark.parametrize("path", ["/login", "/", "/monitors/new?type=http", "/settings", "/no-such-page"])
def test_skip_link_comes_first(client, path):  # noqa: F811
    if path != "/login":
        setup_admin(client)
    html = client.get(path).text
    first = FOCUSABLE.search(html.split("<body>", 1)[1]).group(0)
    assert first == '<a class="skip" href="#main">'
    assert html.count('id="main"') == 1
