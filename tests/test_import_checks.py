"""Config import checks what it's given, as the app and meshhound.yaml do, and leaves security switches alone."""

import pytest

from meshhound import configio
from meshhound.configfile import ConfigError
from meshhound.db import DB


@pytest.fixture
async def db(tmp_path):
    d = DB(str(tmp_path / "i.db"))
    await d.open()
    yield d
    await d.close()


DOC = {
    "settings": {"metrics": "open", "admin_two_step": False, "push_private_endpoints": True, "batch_seconds": 30},
    "monitors": [
        {"name": "Router", "type": "ping", "config": {"host": "10.0.0.1", "nonsense": 1}, "interval": 1,
         "retries": -5, "timeout": 99999, "criticality": "<b>x</b>"},
    ],
    "targets": [{"id": 7, "name": "Family", "kind": "mesh_channel", "config": {"channel_idx": 4, "evil": 1}}],
}  # fmt: skip


async def test_security_settings_are_left_out_and_named(db):
    before = {k: await db.get_setting(k) for k in ("metrics", "admin_two_step", "push_private_endpoints")}
    skipped: list[str] = []
    await configio.import_config(db, DOC, skipped)
    assert {k: await db.get_setting(k) for k in before} == before
    assert sorted(skipped) == ["admin_two_step", "metrics", "push_private_endpoints"]
    assert await db.get_setting("batch_seconds") == 30


async def test_monitors_and_targets_are_checked_and_not_added_twice(db):
    await configio.import_config(db, DOC)
    await configio.import_config(db, DOC)
    m = await db.one("SELECT * FROM monitors")
    assert m["interval"] >= 20 and m["retries"] == 0 and m["timeout"] <= 120 and m["criticality"] == "normal"
    assert "nonsense" not in m["config"]
    targets = await db.all("SELECT * FROM targets")
    assert len(targets) == 1 and "evil" not in targets[0]["config"]


async def test_a_bad_setting_value_is_refused_by_name(db):
    with pytest.raises(ConfigError, match="batch_seconds"):
        await configio.import_config(db, {"settings": {"batch_seconds": "abc"}})
    assert await db.get_setting("batch_seconds") != "abc"


async def test_an_export_without_secrets_keeps_the_saved_mqtt_password(db):
    await db.set_setting("mqtt", {"host": "broker", "password": db.vault.seal("s3cret")})
    await configio.import_config(db, {"settings": {"mqtt": {"host": "broker2", "password": ""}}})
    mqtt = await db.get_setting("mqtt")
    assert mqtt["host"] == "broker2" and db.vault.open(mqtt["password"]) == "s3cret"
