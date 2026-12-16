"""Print one version's section of CHANGELOG.md (without its heading), for release notes.

Usage: python3 scripts/changelog_section.py 1.0.0
"""

import re
import sys
from pathlib import Path


def section(text: str, version: str) -> str:
    head = re.compile(r"^## (\S+)", re.M)
    starts = [(m.start(), m.end(), m.group(1)) for m in head.finditer(text)]
    for i, (_, end, name) in enumerate(starts):
        if name == version:
            stop = starts[i + 1][0] if i + 1 < len(starts) else len(text)
            body = text[end:stop].split("\n", 1)[1] if "\n" in text[end:stop] else ""
            return body.strip() + "\n"
    raise SystemExit(f"CHANGELOG.md has no '## {version}' section")


if __name__ == "__main__":
    print(section(Path(__file__).resolve().parent.parent.joinpath("CHANGELOG.md").read_text(), sys.argv[1]), end="")
