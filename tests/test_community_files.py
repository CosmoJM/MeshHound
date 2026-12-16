"""T-502: issue forms, the pull request template and the label list are well-formed and agree with each other."""

import re
import shutil
import subprocess  # nosec B404
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
GH = ROOT / ".github"
FORMS = sorted((GH / "ISSUE_TEMPLATE").glob("*.yml"))


def labels() -> list[dict]:
    return yaml.safe_load((GH / "labels.yml").read_text())


def test_labels_are_unique_with_hex_colours():
    items = labels()
    names = [x["name"] for x in items]
    assert len(names) == len(set(names))
    for x in items:
        assert set(x) == {"name", "color", "description"}
        assert re.fullmatch(r"[0-9a-f]{6}", str(x["color"])), x
        assert 0 < len(x["description"]) <= 100  # GitHub's limit
    assert {"bug", "feature", "hardware", "radio", "docs", "security", "good first issue", "help wanted"} <= set(names)
    assert {"needs info", "mesh etiquette"} <= set(names)


def test_issue_forms_parse_and_use_known_labels():
    known = {x["name"] for x in labels()}
    forms = {f.stem: yaml.safe_load(f.read_text()) for f in FORMS if f.name != "config.yml"}
    assert set(forms) == {"bug", "feature", "hardware"}
    for name, form in forms.items():
        assert form["name"] and form["description"], name
        assert set(form["labels"]) <= known, name
        ids = [b["id"] for b in form["body"] if "id" in b]
        assert len(ids) == len(set(ids)), name
        for b in form["body"]:
            assert b["type"] in {"markdown", "textarea", "input", "dropdown", "checkboxes"}, name
    bug = {b["id"]: b for b in forms["bug"]["body"] if "id" in b}
    assert "meshhound doctor" in bug["doctor"]["attributes"]["label"]
    assert {"version", "platform", "radio"} <= set(bug)
    assert "remove personal details" in forms["bug"]["body"][0]["attributes"]["value"]
    hw = {b["id"] for b in forms["hardware"]["body"] if "id" in b}
    assert {"board", "firmware", "link", "worked"} <= hw


def test_issue_config_turns_off_blank_issues_and_links_the_security_policy():
    cfg = yaml.safe_load((GH / "ISSUE_TEMPLATE" / "config.yml").read_text())
    assert cfg["blank_issues_enabled"] is False
    assert (ROOT / "SECURITY.md").exists()
    assert any(link["url"].endswith("/security/policy") for link in cfg["contact_links"])


def test_pull_request_template_has_the_four_parts():
    text = (GH / "PULL_REQUEST_TEMPLATE.md").read_text()
    for heading in ("## What", "## Why", "## How tested", "## Not verified", "## Checklist"):
        assert heading in text
    assert "CHANGELOG.md" in text and "- [ ]" in text


def test_no_workflow_changes_labels_or_settings():
    for wf in (GH / "workflows").glob("*.yml"):
        text = wf.read_text()
        assert "labels.yml" not in text and "gh label" not in text and "issues: write" not in text, wf.name


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_sync_script_reads_every_label(tmp_path):
    fake = tmp_path / "gh"  # only `command -v gh` runs in a dry run; this keeps it from needing the real CLI
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    out = subprocess.run(  # nosec B603 B607
        ["bash", str(ROOT / "scripts/sync-labels.sh"), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
    ).stdout
    want = [f"would apply: {x['name']} (#{x['color']}) {x['description']}" for x in labels()]
    assert out.splitlines() == want
