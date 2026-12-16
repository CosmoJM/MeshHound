"""Config as code (T-314): meshhound.yaml applied at start, read-only rows in the web app, `meshhound config check`."""

from __future__ import annotations

import json
import re

import pytest
import yaml
from fastapi.testclient import TestClient

from meshhound import configio
from meshhound import db as dbmod
from meshhound.__main__ import main
from meshhound.configfile import ConfigError, apply, apply_file, validate
from meshhound.db import DB
from meshhound.monitors import clean_config
from meshhound.web.app import create_app

ENV = {"HA_TOKEN": "token-123", "HOOK": "json://192.168.1.20/hook"}
BASE = {
    "settings": {"batch_seconds": 30, "radio": {"type": "tcp"}},
    "monitors": [
        {"name": "NAS", "type": "push", "interval": 120},
        {"name": "Lights", "type": "homeassistant", "depends_on": "NAS",
         "config": {"url": "http://192.168.1.5:8123", "token": "${HA_TOKEN}", "entity_id": "sensor.ups_load"}},
    ],
    "targets": [{"name": "Ops", "kind": "apprise", "config": {"url": "${HOOK}"}},
                {"name": "Mesh", "kind": "mesh_channel", "config": {"channel_idx": 1}}],
}  # fmt: skip


def doc(**changes) -> str:
    return yaml.safe_dump(BASE | changes)


@pytest.fixture
async def db(tmp_path):
    d = DB(str(tmp_path / "meshhound.db"))
    await d.open()
    try:
        yield d
    finally:
        await d.close()


async def snapshot(db: DB) -> tuple:
    return (await db.all("SELECT * FROM monitors"), await db.all("SELECT * FROM targets"), await db.settings())


async def test_create_update_and_remove(db):
    ui = await configio.insert_monitor(db, "Made in the web", "push", {})
    await apply(db, validate(doc(), ENV))
    mons = {m["name"]: m for m in await db.all("SELECT * FROM monitors")}
    assert mons["NAS"]["managed"] == 1 and mons["NAS"]["interval"] == 120
    assert mons["Lights"]["depends_on"] == mons["NAS"]["id"] and mons["Made in the web"]["managed"] == 0
    token = json.loads(mons["Lights"]["config"])["token"]
    assert token != "token-123" and db.vault.open(token) == "token-123"  # sealed like the web form does
    targets = {t["name"]: t for t in await db.all("SELECT * FROM targets")}
    assert db.vault.open(json.loads(targets["Ops"]["config"])["url"]) == ENV["HOOK"]
    assert await db.get_setting("batch_seconds") == 30 and await db.get_setting("radio") == {"type": "none"}
    assert await apply(db, validate(doc(), ENV)) == []  # unchanged: nothing written, nothing to reload
    smaller = doc(monitors=[{"name": "NAS", "type": "push", "interval": 300}], targets=[])
    changed = await apply(db, validate(smaller, ENV))
    assert set(changed) == {mons["NAS"]["id"], mons["Lights"]["id"]}
    left = {m["name"]: m["interval"] for m in await db.all("SELECT * FROM monitors")}
    assert left == {"NAS": 300, "Made in the web": 60} and ui in {
        m["id"] for m in await db.all("SELECT id FROM monitors")
    }
    assert await db.all("SELECT * FROM targets") == []


async def test_exclusive_removes_what_the_web_made_and_adopts_by_name(db):
    keep = await configio.insert_monitor(db, "NAS", "push", {})  # same name: adopted, its history kept
    await configio.insert_monitor(db, "Old", "push", {})
    await db.execute("INSERT INTO targets(name, kind, config, created) VALUES('Old', 'mesh_channel', '{}', 0)")
    await apply(db, validate(doc(managed="exclusive"), ENV))
    rows = await db.all("SELECT id, name, managed FROM monitors ORDER BY id")
    assert [r["name"] for r in rows] == ["NAS", "Lights"] and rows[0]["id"] == keep and rows[0]["managed"] == 1
    assert [t["name"] for t in await db.all("SELECT name FROM targets")] == ["Ops", "Mesh"]


def test_environment_variables():
    plan = validate(doc(monitors=[{"name": "Job $${HOME}", "type": "push"}]), ENV)
    assert plan.monitors[0]["name"] == "Job ${HOME}"  # $${ is a literal ${
    with pytest.raises(ConfigError, match=r"alert target 'Ops', config, url: \$\{HOOK\} isn't set"):
        validate(doc(), {"HA_TOKEN": "x"})
    with pytest.raises(ConfigError, match="isn't a variable name"):
        validate(doc(monitors=[{"name": "A", "type": "push", "tags": "${not ok}"}]), ENV)


@pytest.mark.parametrize(
    "text, message",
    [
        ("monitors: [{name: A, type: nope}]", "monitor 'A', type: unknown type 'nope'"),
        ("monitors: [{name: A, type: push, config: {colour: red}}]", "push monitors have no field 'colour'"),
        ("monitors: [{name: A, type: http, config: {}}]", "monitor 'A', config: URL is required"),
        ("monitors: [{name: A, type: push}, {name: A, type: push}]", "two monitors are called 'A'"),
        ("monitors: [{name: A, type: push, depends_on: B}]", "depends_on: no monitor 'B'"),
        ("targets: [{name: T, kind: mesh_dm, config: {contact: ab}}]", "alert target 'T', contact"),
        ("settings: {batch_seconds: 9000}", "setting batch_seconds: a whole number from 0 to 600"),
        ("monitor: []", "unknown section 'monitor'"),
        ("monitors: [{name: A, type: push\n", "not valid YAML"),
    ],
)
async def test_an_invalid_file_changes_nothing(db, tmp_path, text, message):
    with pytest.raises(ConfigError, match=re.escape(message)):
        validate(text, ENV)
    await apply(db, validate(doc(), ENV))
    before = await snapshot(db)
    (tmp_path / "meshhound.yaml").write_text(text)
    assert await apply_file(db, str(tmp_path / "meshhound.yaml"), False) == []
    assert await snapshot(db) == before
    (event,) = await db.all("SELECT level, text FROM events WHERE source='config' AND level='error'")
    assert message in event["text"] and "previous config" in event["text"]


async def test_blank_secret_needs_a_saved_one_and_a_missing_file_releases_rows(db, tmp_path):
    blank = doc(targets=[{"name": "Ops", "kind": "apprise", "config": {"url": ""}}])
    with pytest.raises(ConfigError, match="alert target 'Ops', url: blank"):
        await apply(db, validate(blank, ENV))
    assert await db.all("SELECT * FROM monitors") == []  # failed before the first write
    await apply(db, validate(doc(), ENV))
    await apply(db, validate(blank, ENV))  # an export without secrets keeps the saved URL
    (t,) = await db.all("SELECT config FROM targets WHERE name='Ops'")
    assert db.vault.open(json.loads(t["config"])["url"]) == ENV["HOOK"]
    await apply_file(db, str(tmp_path / "meshhound.yaml"), False)  # gone: rows become ordinary again
    assert {r["managed"] for r in await db.all("SELECT managed FROM monitors")} == {0}


async def test_an_export_is_a_valid_starting_file(db):
    await configio.insert_monitor(db, "NAS", "push", clean_config("push", {}))  # as the web form saves them
    await configio.insert_monitor(db, "Router", "ping", clean_config("ping", {"host": "192.168.1.1"}), dep=1)
    plan = validate(configio.dump(await configio.export_config(db, False)), {})
    assert any("settings ignored" in w for w in plan.warnings)
    assert await apply(db, plan) == []  # same rows, now managed
    assert [(m["id"], m["managed"]) for m in await db.all("SELECT * FROM monitors")] == [(1, 1), (2, 1)]


async def test_upgrade_from_v0_1_1_adds_the_managed_columns(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    try:
        await old.execute("INSERT INTO monitors(name, type, created) VALUES('NAS', 'push', 0)")
        await old.execute("INSERT INTO targets(name, kind, created) VALUES('Ops', 'mesh_channel', 0)")
    finally:
        await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
        assert await new.one("SELECT name, managed FROM monitors") == {"name": "NAS", "managed": 0}
        assert await new.one("SELECT name, managed FROM targets") == {"name": "Ops", "managed": 0}
    finally:
        await new.close()


# --- the web app -------------------------------------------------------------------------------------------
def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_file_rows_are_read_only_in_the_web_app(tmp_path):
    (tmp_path / "meshhound.yaml").write_text(
        "monitors: [{name: NAS, type: push}]\ntargets: [{name: Mesh, kind: mesh_channel, config: {channel_idx: 1}}]\n"
    )
    with TestClient(create_app(str(tmp_path / "meshhound.db"), str(tmp_path))) as c:
        c.post("/setup", data={"username": "admin", "password": "correct horse", "password2": "correct horse"})
        page = c.get("/monitors/1").text
        assert "Set in meshhound.yaml" in page and '<button type="button" disabled>Edit</button>' in page
        assert "fieldset" in c.get("/monitors/1/edit").text and "disabled" in c.get("/monitors/1/edit").text
        t = csrf(page)
        for url, data in (("/monitors/1/edit", {"type": "push", "name": "Renamed"}), ("/monitors/1/delete", {})):
            r = c.post(url, data={"csrf": t} | data, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/monitors/1"
        for action in ("edit", "delete"):
            r = c.post(f"/targets/1/{action}", data={"csrf": t, "kind": "mesh_channel", "name": "X"})
            assert r.status_code == 200
        db = c.app.state.db
        assert c.portal.call(db.all, "SELECT name FROM monitors") == [{"name": "NAS"}]
        assert c.portal.call(db.all, "SELECT name FROM targets") == [{"name": "Mesh"}]
        assert "Set in meshhound.yaml" in c.get("/alerts").text
        assert c.post("/monitors/1/pause", data={"csrf": t}, follow_redirects=False).status_code == 303  # still works
        assert c.portal.call(db.one, "SELECT paused FROM monitors")["paused"] == 1
        assert c.post("/targets/1/test", data={"csrf": t}, follow_redirects=False).status_code == 303


def test_a_bad_file_still_starts(tmp_path):
    (tmp_path / "meshhound.yaml").write_text("monitors: [{name: A, type: nope}]\n")
    with TestClient(create_app(str(tmp_path / "meshhound.db"), str(tmp_path))) as c:
        assert c.get("/healthz").status_code == 200


def test_reload_applies_the_file_again(tmp_path):
    (tmp_path / "meshhound.yaml").write_text("monitors: [{name: NAS, type: push}]\n")
    app = create_app(str(tmp_path / "meshhound.db"), str(tmp_path), local_token="t")
    with TestClient(app, client=("127.0.0.1", 40000)) as c:
        (tmp_path / "meshhound.yaml").write_text("monitors: [{name: Job, type: push}]\n")
        assert c.post("/api/local/reload", json={}, headers={"X-MeshHound-Local": "t"}).json() == {"ok": True}
        assert c.portal.call(app.state.db.all, "SELECT id, name FROM monitors") == [{"id": 2, "name": "Job"}]
        assert set(app.state.hub._tasks) == {2}


# --- the command line --------------------------------------------------------------------------------------
def test_config_check(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HA_TOKEN", "x")
    monkeypatch.setenv("HOOK", "json://192.168.1.20/hook")
    (tmp_path / "meshhound.yaml").write_text(doc())
    assert main(["--data", str(tmp_path), "config", "check"]) == 0
    out = capsys.readouterr()
    assert "is valid: 2 monitor(s), 2 alert target(s), merge" in out.out and "settings ignored" in out.err
    bad = tmp_path / "bad.yaml"
    bad.write_text("monitors: [{name: A, type: nope}]\n")
    assert main(["config", "check", str(bad)]) == 1
    assert "monitor 'A', type: unknown type 'nope'" in capsys.readouterr().err
    assert main(["config", "check", str(tmp_path / "missing.yaml")]) == 1


async def test_a_browser_push_target_needs_no_url(db):
    text = doc(targets=[{"name": "Phones", "kind": "webpush", "config": {"send_up": False}}])
    await apply(db, validate(text, ENV))
    t = await db.one("SELECT kind, config, managed FROM targets WHERE name='Phones'")
    assert t["kind"] == "webpush" and t["managed"] == 1 and "url" not in json.loads(t["config"])
    with pytest.raises(ConfigError, match="unknown field 'url'"):
        validate(doc(targets=[{"name": "Phones", "kind": "webpush", "config": {"url": "x"}}]), ENV)
