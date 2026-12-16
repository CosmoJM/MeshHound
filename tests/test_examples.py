"""T-503: the files in examples/ parse, and what each one sends is accepted by MeshHound's real routes."""

from __future__ import annotations

import configparser
import json
import re
import shlex
import shutil
import subprocess  # nosec B404
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from jinja2.sandbox import SandboxedEnvironment

from meshhound.web.app import create_app
from tests.test_web import csrf, setup_admin

EX = Path(__file__).parents[1] / "examples"
needs_bash = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")


class HALoader(yaml.SafeLoader):
    """Home Assistant YAML: `!secret name` stands for a value from secrets.yaml."""


HALoader.add_constructor("!secret", lambda loader, node: f"<secret {loader.construct_scalar(node)}>")


@pytest.fixture
def mh(tmp_path):
    """A logged-in MeshHound test app that records the text of every webhook message."""
    with TestClient(create_app(str(tmp_path / "x.db"), str(tmp_path))) as c:
        setup_admin(c)
        c.webhook_token = re.search(r'data-copy="([\w-]+)"', c.get("/settings").text).group(1)
        hub, sent = c.app.state.hub, []
        real = hub.webhook_message

        async def record(text, target=None):
            sent.append(text)
            return await real(text, target)

        hub.webhook_message = record
        c.sent = sent
        yield c


def push_monitor(c) -> tuple[int, str]:
    r = c.post(
        "/monitors/new",
        data={"csrf": csrf(c.get("/monitors/new?type=push").text), "type": "push", "name": "Backup", "retries": "0"},
        follow_redirects=False,
    )
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    return mid, re.search(r"http://testserver(/api/push/[\w-]+)", c.get(f"/monitors/{mid}").text).group(1)


def replay_curl(c, argv: list[str]):
    """Send what a curl command line in an example would send, to the test app."""
    assert "--fail" in argv and "--max-time" in argv, argv  # every example fails loudly and never hangs
    params = [tuple(argv[i + 1].split("=", 1)) for i, a in enumerate(argv) if a == "--data-urlencode"]
    url = next(a for a in reversed(argv) if a.startswith("http"))
    return c.get(url.removeprefix("http://testserver"), params=params)


# --- every file -----------------------------------------------------------------------------------------------------


def test_yaml_and_json_parse():
    files = [*EX.rglob("*.yml"), *EX.rglob("*.yaml"), *EX.rglob("*.json")]
    assert len(files) >= 4
    for f in files:
        if f.suffix == ".json":
            json.loads(f.read_text())
        else:
            assert yaml.load(f.read_text(), Loader=HALoader), f  # nosec B506  # safe loader + one HA tag


@needs_bash
def test_shell_scripts_pass_bash_n():
    scripts = list(EX.rglob("*.sh"))
    assert scripts
    for f in scripts:
        subprocess.run(["bash", "-n", str(f)], check=True)  # nosec B603 B607


def test_only_example_addresses():
    for f in EX.rglob("*"):
        if f.is_file():
            for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", f.read_text()):
                assert ip.startswith("192.168.1."), (f, ip)


# --- webhook senders ------------------------------------------------------------------------------------------------


def test_home_assistant_rest_command_is_accepted(mh):
    cfg = yaml.load((EX / "home-assistant/meshhound.yaml").read_text(), Loader=HALoader)  # nosec B506
    cmd = cfg["rest_command"]["meshhound_notify"]
    assert cmd["url"].endswith("/api/notify") and cmd["method"].upper() == "POST"
    assert cmd["headers"] == {"X-MeshHound-Token": "<secret meshhound_token>"}
    env = SandboxedEnvironment()
    env.filters["to_json"] = lambda v: json.dumps(v, ensure_ascii=False)
    env.globals["states"] = lambda entity: '-5 "approx"'  # a quote in the value must not break the JSON
    for auto in cfg["automation"]:
        assert auto["triggers"][0]["for"]  # no message for a sensor that only blips
        (action,) = auto["actions"]
        assert action["action"] == "rest_command.meshhound_notify"
        message = env.from_string(action["data"]["message"]).render()
        body = env.from_string(cmd["payload"]).render(message=message)
        headers = {"X-MeshHound-Token": mh.webhook_token, "Content-Type": cmd["content_type"]}
        r = mh.post("/api/notify", content=body.encode(), headers=headers)
        assert r.status_code == 200 and r.json()["ok"], r.text
        assert mh.sent[-1] == message
    assert len(mh.sent) == 2


def test_uptime_kuma_webhook_is_accepted(mh):
    doc = (EX / "uptime-kuma/README.md").read_text()
    assert "/api/notify" in doc and "Preset - application/json" in doc and '{"X-MeshHound-Token": ' in doc
    sample = json.loads((EX / "uptime-kuma/kuma-webhook-sample.json").read_text())
    # what Kuma's JSON preset sends: the body as JSON plus the Additional Headers
    r = mh.post("/api/notify", json=sample, headers={"X-MeshHound-Token": mh.webhook_token})
    assert r.json()["ok"]
    assert mh.sent == [sample["msg"]]
    assert mh.post("/api/notify", json=sample).status_code == 401  # forgot the header


def test_node_red_flow_is_accepted(mh):
    nodes = {n["id"]: n for n in json.loads((EX / "node-red/flow.json").read_text())}
    by_type = {n["type"]: n for n in nodes.values()}
    assert {"tab", "inject", "change", "http request", "debug"} <= set(by_type)
    # inject → change → http request → debug
    chain = [by_type["inject"]]
    while chain[-1]["wires"]:
        chain.append(nodes[chain[-1]["wires"][0][0]])
    assert [n["type"] for n in chain] == ["inject", "change", "http request", "debug"]
    assert all(n["z"] == by_type["tab"]["id"] for n in chain)
    req = by_type["http request"]
    assert req["method"] == "POST" and req["url"].endswith("/api/notify")
    rules = {r["p"]: json.loads(r["to"]) for r in by_type["change"]["rules"] if r["tot"] == "json"}
    headers = {**rules["headers"], "X-MeshHound-Token": mh.webhook_token}  # the user pastes theirs
    assert list(rules["headers"]) == ["X-MeshHound-Token"]
    r = mh.post("/api/notify", json=rules["payload"], headers=headers)
    assert r.json()["ok"]
    assert mh.sent == [rules["payload"]["text"]]


# --- push monitors: cron and systemd --------------------------------------------------------------------------------


def run_push_after(tmp_path, push_url: str, *command: str) -> tuple[int, list[list[str]]]:
    """Run push-after.sh with a stand-in curl that writes down its arguments."""
    stub, log = tmp_path / "bin", tmp_path / "curl.log"
    stub.mkdir(exist_ok=True)
    (stub / "curl").write_text(
        '#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done >>"$CURL_LOG"\necho --- >>"$CURL_LOG"\n'
    )
    (stub / "curl").chmod(0o755)
    log.write_text("")
    p = subprocess.run(  # nosec B603 B607
        ["bash", str(EX / "backup/push-after.sh"), *command],
        env={"PATH": f"{stub}:/usr/bin:/bin", "PUSH_URL": push_url, "CURL_LOG": str(log)},
        capture_output=True,
        text=True,
    )
    calls = [c.strip("\n").split("\n") for c in log.read_text().split("---\n") if c.strip()]
    return p.returncode, calls


@needs_bash
def test_cron_push_script_reports_success_and_failure(mh, tmp_path):
    mid, path = push_monitor(mh)
    code, calls = run_push_after(tmp_path, f"http://testserver{path}", "true")
    assert code == 0 and len(calls) == 1
    assert replay_curl(mh, calls[0]).json() == {"ok": True}
    code, calls = run_push_after(tmp_path, f"http://testserver{path}", "false")
    assert code == 1 and len(calls) == 1  # the job's own exit code, so cron still reports it
    assert replay_curl(mh, calls[0]).json() == {"ok": True}
    m = mh.get(f"/api/monitors/{mid}").json()
    assert m["state"] == "down" and m["message"] == "false failed (exit 1)"
    code, _ = run_push_after(tmp_path, f"http://testserver{path}")
    assert code == 2  # no command: usage, no ping
    line = next(ln for ln in (EX / "backup/crontab.txt").read_text().splitlines() if ln and not ln.startswith("#"))
    assert "PUSH_URL=http://192.168.1.20:8787/api/push/" in line and "push-after.sh" in line


def unit(name: str) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # systemd keys are case-sensitive
    cp.read_string((EX / "systemd" / name).read_text())
    return cp


def test_systemd_units_have_the_expected_sections():
    service, timer, down = unit("backup.service"), unit("backup.timer"), unit("meshhound-push-down@.service")
    assert service.sections() == ["Unit", "Service"] and service["Service"]["Type"] == "oneshot"
    assert timer.sections() == ["Unit", "Timer", "Install"]
    assert timer["Timer"]["OnCalendar"] and timer["Timer"]["Persistent"] == "true"
    assert timer["Install"]["WantedBy"] == "timers.target"
    assert down.sections() == ["Unit", "Service"] and down["Service"]["Type"] == "oneshot"
    # OnFailure names the template; %N (the unit name without .service) picks backup.env for it too
    assert service["Unit"]["OnFailure"] == "meshhound-push-down@%N.service"
    assert service["Service"]["EnvironmentFile"] == "/etc/meshhound-push/backup.env"
    assert down["Service"]["EnvironmentFile"] == "/etc/meshhound-push/%i.env"
    env = (EX / "systemd/backup.env.example").read_text()
    assert re.search(r"^PUSH_URL=http://192\.168\.1\.20:8787/api/push/\S+$", env, re.M)


def test_systemd_pings_are_accepted(mh):
    mid, path = push_monitor(mh)

    def argv(name, key):  # what systemd runs: ${PUSH_URL} from the env file, %i = "backup"
        line = unit(name)["Service"][key].replace("${PUSH_URL}", f"http://testserver{path}").replace("%i", "backup")
        args = shlex.split(line)
        assert args[0] == "/usr/bin/curl"
        return args[1:]

    assert replay_curl(mh, argv("backup.service", "ExecStartPost")).json() == {"ok": True}
    assert replay_curl(mh, argv("meshhound-push-down@.service", "ExecStart")).json() == {"ok": True}
    m = mh.get(f"/api/monitors/{mid}").json()
    assert m["state"] == "down" and m["message"] == "backup failed, see journalctl -u backup"


# --- Prometheus -----------------------------------------------------------------------------------------------------


def test_prometheus_scrape_config_reads_metrics(mh):
    (job,) = yaml.safe_load((EX / "prometheus/prometheus.yml").read_text())["scrape_configs"]
    assert job["authorization"]["type"] == "Bearer" and job["authorization"]["credentials_file"]
    assert job["static_configs"][0]["targets"] == ["nas.local:8787"]
    page = mh.post("/settings/api-tokens/new", data={"csrf": csrf(mh.get("/settings").text), "name": "Prometheus"}).text
    token = re.search(r"mh_[\w-]+", page).group(0)
    mh.cookies.clear()  # Prometheus has no login, only the token
    assert mh.get(job["metrics_path"]).status_code == 401
    r = mh.get(job["metrics_path"], headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and "# TYPE meshhound_monitor_up gauge" in r.text
