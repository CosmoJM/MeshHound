"""T-205: Apprise URLs and the Bluetooth PIN are encrypted at rest, masked in the UI and left out of exports."""

import json
import os
import stat

import pytest
import yaml
from fastapi.testclient import TestClient

from meshhound import db as dbmod
from meshhound import notify
from meshhound.core import Hub
from meshhound.db import DB
from meshhound.vault import KEY_FILE, PREFIX, Vault, VaultError, mask_url
from meshhound.web.app import create_app
from tests.test_core import FakeRadio
from tests.test_web import csrf, setup_admin

URL = "ntfy://ntfy.example.com/family-alerts-x7"


def test_seal_and_open(tmp_path):
    v = Vault(str(tmp_path))
    sealed = v.seal(URL)
    assert sealed.startswith(PREFIX) and URL not in sealed
    assert v.seal(sealed) == sealed  # sealing twice is harmless
    assert v.seal(URL) != sealed  # a fresh nonce each time
    assert v.open(sealed) == URL
    assert v.open(URL) == URL  # plain values from before are read as they are
    assert v.seal("") == "" and v.open("") == ""
    key = tmp_path / KEY_FILE
    assert key.stat().st_size == 32 and stat.S_IMODE(key.stat().st_mode) == 0o600
    assert Vault(str(tmp_path)).open(sealed) == URL  # same key file, same answer


def test_a_missing_or_damaged_key_is_reported(tmp_path):
    sealed = Vault(str(tmp_path)).seal(URL)
    os.remove(tmp_path / KEY_FILE)
    with pytest.raises(VaultError, match=r"secret\.key"):
        Vault(str(tmp_path)).open(sealed)  # a new key was made; it can't read the old value
    (tmp_path / KEY_FILE).write_bytes(b"short")
    with pytest.raises(VaultError, match="damaged"):
        Vault(str(tmp_path)).seal(URL)


def test_mask_url():
    assert mask_url(URL) == "ntfy://…"
    assert mask_url("mailtos://user:pw@example.com") == "mailtos://…"
    assert mask_url("no scheme here") == "saved"


async def test_upgrade_from_v0_1_1_encrypts_saved_secrets(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    monkeypatch.setattr(DB, "seal_plain_secrets", lambda self: _noop())  # v0.1.1 had no encryption
    old = DB(path)
    await old.open()
    await old.execute(
        "INSERT INTO targets(name, kind, config, created) VALUES('Phone', 'apprise', ?, 0)", (json.dumps({"url": URL}),)
    )
    await old.execute(
        "INSERT INTO targets(name, kind, config, created) VALUES('Family', 'mesh_channel', '{\"channel_idx\": 1}', 0)"
    )
    await old.set_setting("radio", {"type": "ble", "address": "AA:BB:CC:DD:EE:FF", "pin": "123456"})
    await old.close()
    monkeypatch.undo()

    new = DB(path)
    await new.open()
    raw = (await new.one("SELECT config FROM targets WHERE kind='apprise'"))["config"]
    assert URL not in raw and new.vault.open(json.loads(raw)["url"]) == URL
    assert json.loads((await new.one("SELECT config FROM targets WHERE kind='mesh_channel'"))["config"]) == {
        "channel_idx": 1
    }
    radio = await new.get_setting("radio")
    assert radio["pin"].startswith(PREFIX) and new.vault.open(radio["pin"]) == "123456"

    configured = {}

    class Radio(FakeRadio):
        async def configure(self, cfg):
            configured.update(cfg)

    h = Hub(new, str(tmp_path))
    h.radio = Radio()
    await h.apply_radio_settings()
    assert configured["pin"] == "123456"  # the radio gets the PIN itself
    await new.close()


async def _noop():
    return None


async def test_the_outbox_sends_to_the_real_url(tmp_path):
    db = DB(str(tmp_path / "o.db"))
    await db.open()
    tid = await db.execute(
        "INSERT INTO targets(name, kind, config, created) VALUES('Phone', 'apprise', ?, 0)",
        (json.dumps({"url": db.vault.seal(URL)}),),
    )
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    sent = []

    async def apprise(url, title, body):
        sent.append(url)
        return True, "sent"

    h._apprise = apprise
    await h.enqueue(tid, "DOWN  NAS")
    await h.process_outbox()
    assert sent == [URL]

    os.remove(tmp_path / KEY_FILE)
    db.vault = Vault(str(tmp_path))
    await h.enqueue(tid, "DOWN  NAS")
    await h.process_outbox()
    row = await db.one("SELECT status, last_error FROM outbox ORDER BY id DESC LIMIT 1")
    assert row["status"] == "failed" and "secret.key" in row["last_error"] and sent == [URL]
    await db.close()


@pytest.fixture
def client(tmp_path, monkeypatch):
    async def check_url(url):
        return (True, "ok") if "://" in url else (False, notify.UNKNOWN_URL)

    monkeypatch.setattr(notify, "check_url", check_url)
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        yield c


def add_apprise(client, url=URL):
    t = csrf(client.get("/alerts").text)
    form = {"csrf": t, "kind": "apprise", "name": "Phone", "url": url, "min_criticality": "normal", "mode": "always"}
    return client.post("/targets/new", data=form)


async def target_cfg(client):
    db = client.app.state.hub.db
    return json.loads((await db.one("SELECT config FROM targets"))["config"])


def test_alerts_page_masks_and_reveals_the_url(client):
    add_apprise(client)
    page = client.get("/alerts").text
    assert URL not in page and "saved (ntfy://…): leave blank to keep" in page
    shown = client.post("/targets/1/reveal", data={"csrf": csrf(page)}).text
    assert f'value="{URL}"' in shown and 'action="/targets/1/reveal"' not in shown
    assert URL not in client.get("/alerts").text  # shown once, on that page only


async def test_saved_url_is_encrypted_and_kept_when_left_blank(client):
    add_apprise(client)
    cfg = await target_cfg(client)
    assert cfg["url"].startswith(PREFIX)
    t = csrf(client.get("/alerts").text)
    form = {"csrf": t, "kind": "apprise", "name": "Phone 2", "url": "", "enabled": "on"}
    assert "Target saved" in client.post("/targets/1/edit", data=form).text
    assert (await target_cfg(client)) == cfg
    form["url"] = "pover://user@token"
    client.post("/targets/1/edit", data=form)
    db = client.app.state.hub.db
    assert db.vault.open((await target_cfg(client))["url"]) == "pover://user@token"
    assert "Enter the Apprise URL" in add_apprise(client, url="").text


async def test_showing_a_url_is_logged(client):
    add_apprise(client)
    t = csrf(client.get("/alerts").text)
    client.post("/targets/1/reveal", data={"csrf": t})
    ev = await client.app.state.hub.db.one("SELECT text FROM events WHERE text LIKE '%showed the saved URL%'")
    assert ev["text"] == "admin showed the saved URL of alert target 'Phone'"


def test_export_leaves_secrets_out_unless_asked(client):
    add_apprise(client)
    t = csrf(client.get("/radio").text)
    client.post("/radio/settings", data={"csrf": t, "type": "ble", "address": "AA:BB:CC:DD:EE:FF", "pin": "123456"})
    plain = yaml.safe_load(client.get("/settings/export").text)
    assert plain["includes_secrets"] is False
    assert plain["targets"][0]["config"] == {"url": ""} and "pin" not in plain["settings"]["radio"]
    full = yaml.safe_load(client.get("/settings/export?secrets=on").text)
    assert full["targets"][0]["config"] == {"url": URL} and full["settings"]["radio"]["pin"] == "123456"
    assert "webhook_token" not in full["settings"]


async def test_import_seals_urls_and_turns_off_targets_without_one(client):
    doc = {
        "monitors": [],
        "targets": [
            {"name": "With", "kind": "apprise", "config": {"url": URL}, "enabled": 1},
            {"name": "Without", "kind": "apprise", "config": {"url": ""}, "enabled": 1},
        ],
    }
    t = csrf(client.get("/settings").text)
    files = {"file": ("c.yaml", yaml.safe_dump(doc), "application/x-yaml")}
    client.post("/settings/import", data={"csrf": t}, files=files)
    db = client.app.state.hub.db
    rows = {r["name"]: r for r in await db.all("SELECT name, enabled, config FROM targets")}
    assert db.vault.open(json.loads(rows["With"]["config"])["url"]) == URL and rows["With"]["enabled"] == 1
    assert rows["Without"]["enabled"] == 0


async def test_radio_pin_is_encrypted(client):
    t = csrf(client.get("/radio").text)
    client.post("/radio/settings", data={"csrf": t, "type": "ble", "address": "AA:BB:CC:DD:EE:FF", "pin": "654321"})
    pin = (await client.app.state.hub.db.get_setting("radio"))["pin"]
    assert pin.startswith(PREFIX)
    client.post("/radio/settings", data={"csrf": t, "type": "ble", "address": "AA:BB:CC:DD:EE:FF", "pin": ""})
    assert (await client.app.state.hub.db.get_setting("radio"))["pin"] == pin  # blank keeps it
