"""T-213: optional !status on private alert channels, rate-limited, never on Public or hashtag channels."""

import asyncio
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from meshhound.core import CHANNEL_STATUS_GAP
from meshhound.radio.manager import PUBLIC_CHANNEL_KEY, open_channel
from meshhound.web.app import create_app
from tests.test_radio import fake, hub, until  # noqa: F401  (fixtures)
from tests.test_web import csrf, setup_admin

PRIVATE = bytes(range(16))


def test_open_channel():
    assert open_channel(0, "Public", PRIVATE)  # slot 0 is always the public one
    assert open_channel(3, "Anything", PUBLIC_CHANNEL_KEY)
    assert open_channel(3, "#city", None)
    assert open_channel(3, "city", hashlib.sha256(b"#city").digest()[:16])  # hashtag key, name shown bare
    assert open_channel(3, "city", hashlib.sha256(b"city").digest()[:16])
    assert not open_channel(3, "Family", PRIVATE)
    assert not open_channel(3, "Family", None)  # firmware didn't say: trust slot and name


async def setup_channels(hub, fake):  # noqa: F811
    fake.set_channel(1, "Alerts", PRIVATE)
    fake.set_channel(2, "#city")
    fake.set_channel(3, "Chat", bytes(range(1, 17)))
    await hub.radio.refresh()
    chans = {c["idx"]: c for c in hub.radio.status()["channels"]}
    assert chans[0]["open"] and not chans[1]["open"] and chans[2]["open"] and not chans[3]["open"]
    db = hub.db
    await db.execute("INSERT INTO monitors(name, type, created) VALUES('Router', 'ping', ?)", (time.time(),))
    for idx in (0, 1, 2):  # alert targets on Public, the private channel and the hashtag channel
        await db.execute(
            "INSERT INTO targets(name, kind, config, created) VALUES(?, 'mesh_channel', ?, ?)",
            (f"slot {idx}", json.dumps({"channel_idx": idx}), time.time()),
        )
    await db.set_setting("mesh_channel_commands", True)


async def ask(hub, fake, idx, text="!status"):  # noqa: F811
    before = len(fake.sent_to_channel(idx))
    n = await hub.db.one("SELECT COUNT(*) n FROM mesh_messages WHERE direction='in'")
    await fake.inject_channel_msg(idx, text, sender="Phone A")
    for _ in range(100):  # the message is stored before any answer is sent
        if (await hub.db.one("SELECT COUNT(*) n FROM mesh_messages WHERE direction='in'"))["n"] > n["n"]:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.2)
    return fake.sent_to_channel(idx)[before:]


async def test_answers_on_the_private_alert_channel_only(hub, fake):  # noqa: F811
    await setup_channels(hub, fake)
    sent = await ask(hub, fake, 1, " !STATUS ")
    assert len(sent) == 1 and sent[0].startswith("MH: ")
    row = await hub.db.one("SELECT * FROM mesh_messages WHERE direction='out' ORDER BY id DESC LIMIT 1")
    assert row["kind"] == "chan" and row["channel_idx"] == 1 and row["text"] == sent[0]
    assert await ask(hub, fake, 0) == []  # Public, even though alerts go there
    assert await ask(hub, fake, 2) == []  # hashtag channel: anyone can read it
    assert await ask(hub, fake, 3) == []  # private, but no alerts go there
    assert await ask(hub, fake, 1, "status please") == []  # not the command


async def test_off_by_default(hub, fake):  # noqa: F811
    await setup_channels(hub, fake)
    await hub.db.set_setting("mesh_channel_commands", False)
    assert await ask(hub, fake, 1) == []


async def test_rate_limited_per_channel(hub, fake):  # noqa: F811
    await setup_channels(hub, fake)
    assert len(await ask(hub, fake, 1)) == 1
    assert await ask(hub, fake, 1, "status?") == []
    log = await hub.db.one("SELECT text FROM events WHERE text LIKE '!status%' ORDER BY id DESC LIMIT 1")
    assert "on channel 'Alerts' ignored: answered" in log["text"]
    hub._chan_status_at[1] -= CHANNEL_STATUS_GAP  # five minutes later
    assert len(await ask(hub, fake, 1, "status?")) == 1


async def test_hourly_budget_applies(hub, fake):  # noqa: F811
    await setup_channels(hub, fake)
    await hub.db.set_setting("mesh_budget_per_hour", 1)
    await hub.db.execute(
        "INSERT INTO mesh_messages(ts, direction, kind, sender, text, purpose) "
        "VALUES(?, 'out', 'chan', 'MeshHound', 'x', 'reply')",
        (time.time(),),
    )
    assert await ask(hub, fake, 1) == []
    log = await hub.db.one("SELECT text, level FROM events ORDER BY id DESC LIMIT 1")
    assert "hourly allowance for replies used" in log["text"] and log["level"] == "warn"


@pytest.mark.parametrize("on", [True, False])
def test_setting_on_the_rules_form(tmp_path, on):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        page = c.get("/alerts").text
        assert 'name="mesh_channel_commands"' in page and "never Public or a #hashtag channel" in page
        form = {"csrf": csrf(page), "batch_seconds": "20", "mesh_budget_per_hour": "10", "mesh_max_bytes": "130"}
        if on:
            form["mesh_channel_commands"] = "on"
        assert "Alert settings saved." in c.post("/alerts/settings", data=form).text
        assert ('name="mesh_channel_commands" checked' in c.get("/alerts").text) is on
