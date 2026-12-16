"""constraints.txt (the exact versions install.sh and the Dockerfile use) must stay in step with pyproject.toml."""

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
PYTHONS = ["3.11", "3.12", "3.13", "3.14"]
MACHINES = ["x86_64", "aarch64", "armv7l"]


def _wanted() -> list[Requirement]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    return [Requirement(r) for r in project["dependencies"] + project["optional-dependencies"]["bumble"]]


def _pins() -> list[Requirement]:
    pins = []
    for line in (ROOT / "constraints.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            pins.append(Requirement(line))
    return pins


def _env(python: str, machine: str) -> dict[str, str]:
    return {
        "python_version": python,
        "python_full_version": f"{python}.0",
        "platform_machine": machine,
        "sys_platform": "linux",
        "platform_system": "Linux",
        "os_name": "posix",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "extra": "",
    }


def test_every_line_is_an_exact_pin():
    pins = _pins()
    assert len(pins) > 20
    for pin in pins:
        (spec,) = pin.specifier
        assert spec.operator == "==", f"{pin} is not an exact pin"
        assert canonicalize_name(pin.name) != "meshhound"


def test_every_dependency_is_pinned_within_its_range():
    pins = _pins()
    for want in _wanted():
        mine = [p for p in pins if canonicalize_name(p.name) == canonicalize_name(want.name)]
        assert mine, f"{want.name} is in pyproject.toml but not in constraints.txt (run scripts/update-constraints.sh)"
        for pin in mine:
            version = next(iter(pin.specifier)).version
            assert want.specifier.contains(version, prereleases=True), f"{pin} is outside pyproject's {want}"


@pytest.mark.parametrize("machine", MACHINES)
@pytest.mark.parametrize("python", PYTHONS)
def test_one_pin_per_dependency_on_each_supported_linux(python, machine):
    env = _env(python, machine)
    pins = [p for p in _pins() if p.marker is None or p.marker.evaluate(env)]
    names = [canonicalize_name(p.name) for p in pins]
    assert len(names) == len(set(names)), f"two pins apply to one package on {machine} / {python}"
    for want in _wanted():
        if want.marker is None or want.marker.evaluate(env):
            assert canonicalize_name(want.name) in names, f"no pin for {want.name} on {machine} / {python}"


def test_notifier_child_is_warning_free():
    """imghdr left the standard library in 3.13. Apprise imports it only to stand in for it for the optional pgpy;
    on 3.11/3.12 that import warns. The notifier child must still work when warnings are errors."""
    out = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-m", "meshhound.notify"],
        input=json.dumps({"action": "check", "url": "json://127.0.0.1:9/x"}),
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
    )
    assert json.loads(out.stdout.splitlines()[-1]) == {"ok": True, "info": "ok"}, out.stdout + out.stderr
