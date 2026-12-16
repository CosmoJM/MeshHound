"""T-504: the video thumbnail mock is a valid 1280x720 SVG in the brand colours, small enough to keep in the repo."""

import base64
import re
import xml.etree.ElementTree as ET  # nosec B405  # our own file, not untrusted input
from pathlib import Path

MEDIA = Path(__file__).parents[1] / "docs" / "media"
SVG = MEDIA / "thumbnail.svg"
NS = {"svg": "http://www.w3.org/2000/svg", "xlink": "http://www.w3.org/1999/xlink"}
# docs/BRAND.md: the colour tokens and the up/down status colours
BRAND = {"#091A23", "#0C1F28", "#163A2C", "#E78B4B", "#D85A0A", "#FDAD01", "#BDC2C6", "#FAF9F9", "#2E9E5B", "#D93B3B"}


def test_thumbnail_is_a_1280x720_svg_under_400_kb():
    assert SVG.stat().st_size < 400 * 1024
    root = ET.parse(SVG).getroot()  # nosec B314
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert (root.get("width"), root.get("height"), root.get("viewBox")) == ("1280", "720", "0 0 1280 720")
    assert root.find("svg:title", NS).text


def test_thumbnail_embeds_the_logo_and_uses_brand_colours_and_type():
    text = SVG.read_text()
    root = ET.fromstring(text)  # nosec B314
    (img,) = root.iter("{http://www.w3.org/2000/svg}image")
    href = img.get("{http://www.w3.org/1999/xlink}href")
    assert href.startswith("data:image/png;base64,")
    assert base64.b64decode(href.split(",", 1)[1]).startswith(b"\x89PNG\r\n\x1a\n")
    colours = {c.upper() for c in re.findall(r"#[0-9A-Fa-f]{6}\b", text)}
    assert colours and colours <= BRAND, colours - BRAND
    assert 'font-family: Inter, "Segoe UI", Roboto, system-ui, sans-serif' in text


def test_media_docs_link_each_other():
    readme = (MEDIA / "README.md").read_text()
    for name in ("video-outline.md", "shot-list.md", "thumbnail.svg"):
        assert f"]({name})" in readme
    shots = (MEDIA / "shot-list.md").read_text()
    numbers = [int(n) for n in re.findall(r"^\| (\d+) \|", shots, re.M)]
    assert numbers == list(range(1, len(numbers) + 1))  # numbered in order, none skipped
    assert "fake radio" in shots and "Pre-shoot checklist" in shots
