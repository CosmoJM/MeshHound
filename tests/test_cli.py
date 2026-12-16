"""The admin commands (meshhound/cli.py) and `doctor`, run in-process through main() against a temp data folder."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient

from meshhound import cli, doctor
from meshhound.__main__ import main
from meshhound.db import DB
from meshhound.web.app import create_app


def make_db(d) -> str:
    async def go():
        db = DB(str(d / "meshhound.db"))
        await db.open()
        await db.execute(
            "INSERT INTO targets(name, kind, config, created) VALUES('Ops', 'mesh_channel', '{\"channel_idx\": 0}', 0)"
        )
        await db.close()

    with ThreadPoolExecutor(1) as pool:  # also from inside an async test's running loop
        pool.submit(asyncio.run, go()).result()
    return str(d)


def sql(d, query, args=()):
    with sqlite3.connect(os.path.join(d, "meshhound.db")) as con:
        return con.execute(query, args).fetchall()


def run(capsys, *argv) -> tuple[int, str, str]:
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def data(tmp_path):
    return make_db(tmp_path)


def test_monitor_add_list_pause_resume(data, capsys):
    code, out, _ = run(capsys, "--data", data, "monitor", "add", "--name", "NAS", "--type", "http",
                       "--set", "url=https://nas.local", "--set", "interval=5", "--set", "tags=lan, nas")  # fmt: skip
    assert code == 0 and "Added monitor 1 (NAS)" in out and "isn't running" in out
    ((cfg, interval, tags),) = sql(data, "SELECT config, interval, tags FROM monitors")
    assert json.loads(cfg)["url"] == "https://nas.local" and interval == 20 and tags == "lan,nas"  # web form limits
    assert run(capsys, "--data", data, "monitor", "pause", "NAS")[0] == 0
    code, out, _ = run(capsys, "--data", data, "monitor", "list", "--json")
    assert json.loads(out)[0] | {"last_check": None} == {
        "id": 1, "name": "NAS", "type": "http", "state": "paused", "last_check": None, "message": ""
    }  # fmt: skip
    assert run(capsys, "--data", data, "monitor", "resume", "1")[0] == 0
    code, out, _ = run(capsys, "--data", data, "monitor", "list")
    assert "NAS" in out and "pending" in out and "never" in out
    assert sql(data, "SELECT text FROM events WHERE text LIKE 'command line%'")[-1] == (
        "command line resumed monitor 'NAS'",
    )


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--type", "http"], "URL is required"),  # the web form's own message
        (["--type", "http", "--set", "url=https://nas.local", "--set", "port=1"], "http monitors have no setting port"),
        (["--type", "http", "--set", "url"], "write it as key=value"),
        (["--type", "nope"], "Unknown type 'nope'"),
        (["--type", "tcp", "--set", "host=nas.local", "--set", "port=x"], "Port must be a whole number"),
    ],
)
def test_monitor_add_refuses_bad_values(data, capsys, args, message):
    code, _, err = run(capsys, "--data", data, "monitor", "add", "--name", "X", *args)
    assert code == 1 and message in err
    assert sql(data, "SELECT COUNT(*) FROM monitors") == [(0,)]


def test_secrets_are_sealed_and_exported_like_the_web(data, tmp_path, capsys):
    run(capsys, "--data", data, "monitor", "add", "--name", "Router", "--type", "http",
        "--set", "url=https://192.168.1.1", "--set", "auth=basic", "--set", "auth_user=admin",
        "--set", "auth_password=hunter2")  # fmt: skip
    assert "hunter2" not in sql(data, "SELECT config FROM monitors")[0][0]
    out = tmp_path / "c.yaml"
    assert run(capsys, "--data", data, "export", "-o", str(out))[0] == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    doc = yaml.safe_load(out.read_text())
    assert set(doc) == {"meshhound", "exported", "includes_secrets", "settings", "monitors", "targets"}
    assert doc["monitors"][0]["config"]["auth_password"] == ""
    code, text, _ = run(capsys, "--data", data, "export", "--secrets")
    assert yaml.safe_load(text)["monitors"][0]["config"]["auth_password"] == "hunter2"

    other = make_db(tmp_path / "other")
    code, text, _ = run(capsys, "--data", other, "import", str(out))
    assert code == 0 and "Imported 1 monitor(s)" in text
    assert sql(other, "SELECT name FROM monitors") == [("Router",)]
    assert run(capsys, "--data", other, "import", str(out))[1].startswith("Imported 0 monitor(s)")  # names kept


def test_import_refuses_other_files(data, tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("just: text\n")
    assert run(capsys, "--data", data, "import", str(bad))[2].strip() == "That isn't a MeshHound config export."
    assert "Can't read" in run(capsys, "--data", data, "import", str(tmp_path / "missing.yaml"))[2]


def test_test_alert_queues_the_web_test_message(data, capsys):
    code, out, _ = run(capsys, "--data", data, "test-alert", "Ops")
    assert code == 0 and "Test message queued for Ops" in out
    assert sql(data, "SELECT title, body, status FROM outbox") == [
        ("MeshHound test", "MeshHound test message", "queued")
    ]
    assert run(capsys, "--data", data, "test-alert", "9")[2].strip() == "No alert target '9'."


def test_clear_errors_for_a_missing_or_unreadable_database(tmp_path, capsys, monkeypatch):
    code, _, err = run(capsys, "--data", str(tmp_path / "nowhere"), "monitor", "list")
    assert code == 1 and "No MeshHound database" in err and "/var/lib/meshhound" in err
    assert not (tmp_path / "nowhere").exists()  # not created by asking
    data = make_db(tmp_path)
    monkeypatch.setattr(cli.os, "access", lambda *a: False)
    code, _, err = run(capsys, "--data", data, "monitor", "list")
    assert code == 1 and "sudo -u meshhound meshhound" in err


def test_two_monitors_with_one_name_need_the_id(data, capsys):
    for _ in range(2):
        run(capsys, "--data", data, "monitor", "add", "--name", "Dup", "--type", "push")
    code, _, err = run(capsys, "--data", data, "monitor", "pause", "Dup")
    assert code == 1 and "use the id (1, 2)" in err


async def test_changes_reach_a_running_server(tmp_path, capsys):
    data = make_db(tmp_path)
    app = create_app(os.path.join(data, "meshhound.db"), data, local_token="later")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:  # noqa: ASYNC110  # uvicorn offers no event for it
            await asyncio.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        app.state.local_token = cli.write_local_file(data, "http", "0.0.0.0", port)  # nosec B104
        assert stat.S_IMODE(os.stat(os.path.join(data, cli.LOCAL_FILE)).st_mode) == 0o600
        hub = app.state.hub
        code = await asyncio.to_thread(main, ["--data", data, "monitor", "add", "--name", "Job", "--type", "push"])
        assert code == 0 and "The running server has it now." in capsys.readouterr().out
        assert 1 in hub._tasks
        await asyncio.to_thread(main, ["--data", data, "monitor", "pause", "Job"])
        assert "The running server has it now." in capsys.readouterr().out
        assert 1 not in hub._tasks
        app.state.local_token = "rotated"
        await asyncio.to_thread(main, ["--data", data, "monitor", "resume", "Job"])
        assert "refused the reload (403)" in capsys.readouterr().out
    finally:
        server.should_exit = True
        await task
    assert not os.path.exists(os.path.join(data, cli.LOCAL_FILE))  # noqa: ASYNC240  # gone with the server
    await asyncio.to_thread(main, ["--data", data, "monitor", "resume", "Job"])
    assert "isn't running" in capsys.readouterr().out


def test_reload_endpoint_wants_loopback_and_the_token(tmp_path):
    app = create_app(str(tmp_path / "m.db"), str(tmp_path), local_token="secret-token")
    good = {"X-MeshHound-Local": "secret-token"}
    with TestClient(app, client=("127.0.0.1", 40000)) as c:
        assert c.post("/api/local/reload", json={"monitors": []}, headers=good).json() == {"ok": True}
        assert c.post("/api/local/reload", json={}, headers={"X-MeshHound-Local": "nope"}).status_code == 403
        assert c.post("/api/local/reload", json={}).status_code == 403
        proxied = good | {"X-Forwarded-For": "192.168.1.50"}
        assert c.post("/api/local/reload", json={}, headers=proxied).status_code == 403
        assert c.post("/api/local/reload", json={"monitors": ["x"]}, headers=good).status_code == 400
    with TestClient(app, client=("192.168.1.50", 40000)) as c:  # another machine, even with the token
        assert c.post("/api/local/reload", json={}, headers=good).status_code == 403
    with TestClient(create_app(str(tmp_path / "n.db"), str(tmp_path)), client=("127.0.0.1", 1)) as c:
        assert c.post("/api/local/reload", json={}, headers={"X-MeshHound-Local": ""}).status_code == 403


# --- doctor --------------------------------------------------------------------------------------------
@pytest.fixture
def quiet_machine(monkeypatch):
    """No programs, no serial ports, a web server that answers: each test turns on what it looks at."""
    monkeypatch.setattr(doctor, "run_cmd", lambda *a, **k: asyncio.sleep(0, None))
    monkeypatch.setattr(doctor.links, "scan_serial", list)
    monkeypatch.setattr(doctor.cli, "http", lambda url, *a, **k: 200 if url.endswith("/healthz") else 500)


def set_radio(data, cfg):
    with sqlite3.connect(os.path.join(data, "meshhound.db")) as con:
        con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('radio', ?)", (json.dumps(cfg),))


async def test_doctor_reaches_a_tcp_radio_and_reads_the_clock(data, quiet_machine, monkeypatch):
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    set_radio(data, {"type": "tcp", "host": "127.0.0.1", "port": port})
    outputs = {"timedatectl": "no", "bluetoothctl": "bluetoothctl: 5.66"}
    monkeypatch.setattr(doctor, "run_cmd", lambda *a, **k: asyncio.sleep(0, outputs.get(a[0])))
    try:
        lines = {ln.check: ln for ln in await doctor.run_checks(data)}
    finally:
        server.close()
        await server.wait_closed()
    assert lines["Database"].status == doctor.OK
    assert lines["Radio"].status == doctor.OK and f"127.0.0.1:{port}" in lines["Radio"].detail
    assert lines["Time sync"].status == doctor.WARN and lines["Time sync"].fix == "sudo timedatectl set-ntp true"
    assert lines["BlueZ"].detail == "BlueZ 5.66"
    assert lines["Web"].status == doctor.OK


async def test_doctor_explains_a_missing_serial_radio_and_low_disk(data, quiet_machine, monkeypatch):
    set_radio(data, {"type": "serial", "serial_port": "/dev/ttyUSB7"})
    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda p: Usage())
    lines = {ln.check: ln for ln in await doctor.run_checks(data)}
    assert lines["Radio"].status == doctor.FAIL and "unplugged" in lines["Radio"].fix
    assert lines["Disk"].status == doctor.WARN
    assert lines["Time sync"].status == doctor.SKIP and lines["BlueZ"].status == doctor.SKIP


class Usage:
    free = 50 * 1024 * 1024


def test_doctor_flags_serial_ports_the_service_user_cant_open(monkeypatch):
    monkeypatch.setattr(doctor.links, "scan_serial", lambda: [{"path": "/dev/ttyACM0", "label": "CP210x"}])
    monkeypatch.setattr(doctor, "service_user", lambda: "meshhound")
    monkeypatch.setattr(doctor, "user_can_open", lambda port, user: False)
    monkeypatch.setattr(doctor.links, "_group", lambda port: ("dialout", 20))
    (line,) = doctor.serial_lines()
    assert line.status == doctor.FAIL and line.fix.startswith("sudo usermod -aG dialout meshhound")


def test_doctor_exit_code_and_json(data, quiet_machine, capsys, monkeypatch):
    monkeypatch.setattr(doctor, "ping_line", lambda: doctor.Line("Ping", doctor.OK, "fine"))
    monkeypatch.setattr(doctor.compat, "check", lambda: doctor.compat.Report(version="2.3.25"))
    code, out, _ = run(capsys, "--data", data, "doctor", "--json")
    report = json.loads(out)
    assert code == 0 and report["ok"] is True  # no radio set is a warning, not a failure
    assert {c["check"] for c in report["checks"]} >= {"Database", "Ping", "Radio", "Disk", "Versions", "Web"}
    monkeypatch.setattr(doctor.cli, "http", lambda *a, **k: 500)
    code, out, _ = run(capsys, "--data", data, "doctor")
    assert code == 1 and "✗ Web: nothing answers" in out and "    fix: start it" in out
