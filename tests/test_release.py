"""Release plumbing: the changelog section the release workflow uses as its notes."""

import subprocess
import sys
from pathlib import Path

import pytest

from meshhound import __version__

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from changelog_section import section  # noqa: E402


def test_the_running_version_has_release_notes():
    notes = section((ROOT / "CHANGELOG.md").read_text(), __version__)
    assert notes.strip() and not notes.startswith("## ")


def test_a_section_stops_at_the_next_version():
    text = "# Changelog\n\n## 2.0.0 (2027-01)\n- new\n\n## 1.0.0 (2026-12)\n- old\n"
    assert section(text, "2.0.0") == "- new\n"
    assert section(text, "1.0.0") == "- old\n"
    with pytest.raises(SystemExit):
        section(text, "3.0.0")


def test_the_script_prints_the_notes():
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts/changelog_section.py"), __version__], capture_output=True, text=True
    )
    assert out.returncode == 0 and out.stdout.strip()
