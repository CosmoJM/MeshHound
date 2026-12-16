"""The packaging templates in integrations/ stay in step with the code and docker/compose.yml."""

import re
import xml.etree.ElementTree as ET  # nosec B405  # our own template file, not untrusted input
from pathlib import Path

import yaml

from meshhound import __version__

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / "integrations"
COMPOSE = yaml.safe_load((ROOT / "docker" / "compose.yml").read_text())["services"]["meshhound"]
IMAGE = COMPOSE["image"]  # ghcr.io/cosmojm/meshhound:latest
IMAGE_NAME = IMAGE.rsplit(":", 1)[0]
PORT = int(COMPOSE["ports"][0].split(":")[-1])


def _load(*parts):
    return yaml.safe_load(INTEGRATIONS.joinpath(*parts).read_text())


def test_compose_port_matches_the_image():
    assert re.search(rf"^EXPOSE {PORT}$", (ROOT / "Dockerfile").read_text(), re.M)


def test_ha_addon_config():
    cfg = _load("ha-addon", "config.yaml")
    assert cfg["version"] == __version__
    assert cfg["slug"] == "meshhound"
    assert set(cfg["arch"]) == {"aarch64", "amd64", "armv7"}
    assert cfg["ports"] == {f"{PORT}/tcp": PORT}
    assert f"[PORT:{PORT}]" in cfg["webui"]
    assert cfg["uart"] is True and cfg["usb"] is True
    assert cfg["options"]["log_level"] == "info"
    assert "info" in cfg["schema"]["log_level"]


def test_ha_addon_builds_from_the_released_image_at_this_version():
    want = f"{IMAGE_NAME}:{__version__}"
    build = _load("ha-addon", "build.yaml")["build_from"]
    assert build == {"aarch64": want, "amd64": want, "armv7": want}
    dockerfile = (INTEGRATIONS / "ha-addon" / "Dockerfile").read_text()
    assert f"ARG BUILD_FROM={want}\n" in dockerfile
    assert 'CMD ["/run.sh"]' in dockerfile


def test_ha_addon_keeps_data_in_slash_data():
    run = (INTEGRATIONS / "ha-addon" / "run.sh").read_text()
    assert run.startswith("#!/bin/sh\n")
    assert "MESHHOUND_DATA=/data" in run
    assert f"MESHHOUND_PORT={PORT}" in run
    assert "exec meshhound serve" in run
    for name in ("README.md", "DOCS.md"):
        assert (INTEGRATIONS / "ha-addon" / name).is_file()


def test_truenas_app():
    svc = _load("truenas", "meshhound.yaml")["services"]["meshhound"]
    assert svc["image"] == IMAGE
    assert f"{PORT}:{PORT}" in svc["ports"]
    assert any(v.endswith(":/data") for v in svc["volumes"])
    text = (INTEGRATIONS / "truenas" / "meshhound.yaml").read_text()
    assert "/dev/ttyUSB0:/dev/ttyUSB0" in text  # the serial example, commented out like in compose.yml


def test_unraid_template():
    root = ET.parse(INTEGRATIONS / "unraid" / "meshhound.xml").getroot()  # nosec B314
    assert root.tag == "Container"
    assert root.findtext("Repository") == IMAGE
    assert root.findtext("WebUI") == f"http://[IP]:[PORT:{PORT}]/"
    configs = {c.get("Type"): c for c in root.iter("Config")}
    port = configs["Port"]
    assert port.get("Target") == port.get("Default") == port.text == str(PORT)
    assert configs["Path"].get("Target") == "/data"
    assert "/dev/ttyUSB0" in configs["Device"].get("Description")
    assert "dialout" in root.findtext("ExtraParams")


def test_platforms_doc_is_linked():
    assert "docs/PLATFORMS.md" in (ROOT / "README.md").read_text()
    assert "(PLATFORMS.md" in (ROOT / "docs" / "INSTALL.md").read_text()
    doc = (ROOT / "docs" / "PLATFORMS.md").read_text()
    slugs = {re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", doc, re.M)}
    for anchor in re.findall(r"\]\(#([a-z0-9-]+)\)", doc):
        assert anchor in slugs, anchor
