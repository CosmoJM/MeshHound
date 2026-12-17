"""Retry counts and timeouts are settings with bounds (T-220)."""

import time

import pytest

from meshhound.core import RETRY_WAIT_MAX, bounded
from tests.test_core import add_target, hub  # noqa: F401  (fixture)
from tests.test_radio import fake, radio  # noqa: F401  (fixtures)
from tests.test_web import client, csrf, setup_admin  # noqa: F401  (fixture and helpers)


def test_bounded():
    assert bounded(7, 5, 1, 20) == 7
    assert bounded("7", 5, 1, 20) == 7
    assert bounded(0, 5, 1, 20) == 1
    assert bounded(99, 5, 1, 20) == 20
    assert bounded(None, 5, 1, 20) == 5
    assert bounded("lots", 5, 1, 20) == 5


async def test_defaults(hub):  # noqa: F811
    db = hub.db
    assert await db.get_setting("outbox_max_tries") == 5
    assert await db.get_setting("mesh_expire_hours") == 12
    assert await db.get_setting("dm_attempts") == 3


async def fail_until_done(hub, oid, rounds=30):  # noqa: F811
    db = hub.db
    for _ in range(rounds):
        row = await db.one("SELECT * FROM outbox WHERE id=?", (oid,))
        if row["status"] != "queued":
            return row
        await db.execute("UPDATE outbox SET next_try=0")
        await hub.process_outbox()
    return await db.one("SELECT * FROM outbox WHERE id=?", (oid,))


@pytest.mark.parametrize("tries", [1, 2, 8])
async def test_outbox_honours_max_tries(hub, tries):  # noqa: F811
    hub.radio.ack = False
    await hub.db.set_setting("outbox_max_tries", tries)
    await hub.db.set_setting("mesh_budget_per_hour", 60)  # each unacked try counts all its sends
    t = await add_target(hub.db, "mesh_dm", {"contact": "abcdef123456"})
    row = await fail_until_done(hub, await hub.enqueue(t, "hello"))
    assert row["status"] == "failed" and row["attempts"] == tries
    assert len(hub.radio.sent) == tries


async def test_out_of_range_tries_are_clamped(hub):  # noqa: F811
    hub.radio.ack = False
    await hub.db.set_setting("outbox_max_tries", 500)  # e.g. an imported config
    await hub.db.set_setting("mesh_budget_per_hour", 60)
    t = await add_target(hub.db, "mesh_dm", {"contact": "abcdef123456"})
    row = await fail_until_done(hub, await hub.enqueue(t, "hello"), rounds=40)
    assert row["status"] == "failed" and row["attempts"] == 20


async def test_wait_between_tries_is_capped(hub):  # noqa: F811
    hub.radio.ack = False
    await hub.db.set_setting("outbox_max_tries", 20)
    t = await add_target(hub.db, "mesh_dm", {"contact": "abcdef123456"})
    oid = await hub.enqueue(t, "hello")
    await hub.db.execute("UPDATE outbox SET attempts=15")
    await hub.process_outbox()
    row = await hub.db.one("SELECT * FROM outbox WHERE id=?", (oid,))
    assert row["status"] == "queued"
    assert row["next_try"] <= time.time() + RETRY_WAIT_MAX + 1


async def test_mesh_expiry_follows_setting(hub):  # noqa: F811
    db = hub.db
    t = await add_target(db)
    await db.set_setting("mesh_expire_hours", 2)
    old = await hub.enqueue(t, "three hours old")
    fresh = await hub.enqueue(t, "one hour old")
    await db.execute("UPDATE outbox SET created=? WHERE id=?", (time.time() - 3 * 3600, old))
    await db.execute("UPDATE outbox SET created=? WHERE id=?", (time.time() - 3600, fresh))
    await hub.process_outbox()
    rows = {r["id"]: r for r in await db.all("SELECT * FROM outbox")}
    assert rows[old]["status"] == "dropped" and rows[old]["last_error"] == "older than 2 h"
    assert rows[fresh]["status"] in ("sent", "acked")


async def test_dm_attempts_passed_to_radio(hub):  # noqa: F811
    await hub.db.set_setting("dm_attempts", 5)
    t = await add_target(hub.db, "mesh_dm", {"contact": "abcdef123456"})
    await hub.enqueue(t, "hello")
    await hub.process_outbox()
    assert hub.radio.dm_attempts == 5


@pytest.mark.parametrize("attempts,expected", [(1, 1), (2, 2), (5, 5), (9, 5), (0, 1)])
async def test_radio_send_dm_uses_attempts(radio, fake, attempts, expected):  # noqa: F811
    fake.set_ack(False)
    key = next(k for k, c in fake.contacts.items() if c.name == "Phone A")
    ok, info = await radio.send_dm(key, "hello?", attempts=attempts)
    assert (ok, info) == (False, "no reply: the message may not have arrived")
    assert len(fake.sent_dms(key)) == expected


def test_settings_form_saves_and_clamps(client):  # noqa: F811
    setup_admin(client)
    page = client.get("/alerts").text
    assert 'name="outbox_max_tries"' in page and 'name="dm_attempts"' in page
    form = {
        "csrf": csrf(page),
        "batch_seconds": "20",
        "mesh_budget_per_hour": "10",
        "mesh_max_bytes": "130",
        "outbox_max_tries": "50",
        "mesh_expire_hours": "0",
        "dm_attempts": "4",
    }
    r = client.post("/alerts/settings", data=form)
    assert "Alert settings saved." in r.text
    assert 'name="outbox_max_tries" inputmode="numeric" value="20"' in r.text
    assert 'name="mesh_expire_hours" inputmode="numeric" value="1"' in r.text
    assert 'name="dm_attempts" inputmode="numeric" value="4"' in r.text


def test_settings_form_rejects_words(client):  # noqa: F811
    setup_admin(client)
    page = client.get("/alerts").text
    r = client.post("/alerts/settings", data={"csrf": csrf(page), "outbox_max_tries": "many"})
    assert "Numbers only, please." in r.text
