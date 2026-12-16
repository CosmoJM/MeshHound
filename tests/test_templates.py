"""T-312: per-target message templates, the UP-message choice, digests and the preview."""

import datetime as dt
import json
import time
from zoneinfo import ZoneInfo

import pytest

from meshhound import db as dbmod
from meshhound import messages
from meshhound.core import Hub
from meshhound.db import DB
from meshhound.monitors import Result
from tests.test_core import FakeRadio, add_monitor, add_target, mon
from tests.test_shutdown import Sender, started_hub
from tests.test_web import client, csrf, setup_admin  # noqa: F401

CTX = {"event": "down", "monitor": {"name": "NAS"}, "reason": "refused"}


@pytest.fixture
async def h(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    await db.set_setting("time_zone", "UTC")
    hub = Hub(db, str(tmp_path))
    hub.radio = FakeRadio()
    yield hub
    if hub._flush_task:
        hub._flush_task.cancel()
    await db.close()


async def change(h, mid, ok, msg="refused"):
    await h.record(await mon(h.db, mid), Result(ok, msg=msg))
    await h.flush_alerts()


async def outbox(h):
    return [(r["target_id"], r["title"], r["body"]) for r in await h.db.all("SELECT * FROM outbox ORDER BY id")]


@pytest.mark.parametrize(
    "src",
    [
        "{{ ''.__class__ }}",
        "{{ ''.__class__.__mro__[1].__subclasses__() }}",
        "{{ monitor.update({'name': 'x'}) }}",
        "{{ 'x' * 99 * 99 }}",
        "{{ 'x'.ljust(9999) }}",
        "{% for i in range(500) %}{% endfor %}",
        "{% for a in range(200) %}{% for b in range(200) %}{% for c in range(200) %}{% endfor %}{% endfor %}{% endfor %}",
        "{{ 99999 }}",
        "{{ nope }}",
        "{{ monitor.name",
        "x" * 1001,
    ],
)
async def test_unsafe_or_broken_templates_are_refused(src):
    assert await messages.check(src, CTX)


async def test_sandbox_renders_blocked_names_empty_and_output_is_bounded():
    assert messages.render("{{ ''.__class__ }}{{ nope.deeper }}ok", CTX) == "ok"
    assert len(messages.render("{% for i in range(200) %}{{ 'abcdefghijklmnopqrstuvwxyz' }}{% endfor %}", CTX)) == 4000
    assert messages.cut("é" * 100, 131).encode() == "é".encode() * 65


async def test_templates_with_variables_and_fallback(h):
    mesh = await add_target(
        h.db, cfg={"channel_idx": 1, "text_tpl": "{{ prefix }} {{ event|upper }} {{ monitor.name }}"}
    )
    tpl = {
        "title_tpl": "{{ instance }}: {{ monitor.name }} {{ event }}",
        "body_tpl": "{{ reason }} at {{ monitor.url }}",
    }
    app = await add_target(h.db, "apprise", {"url": "json://localhost"} | tpl)
    bad = await add_target(h.db, cfg={"channel_idx": 2, "text_tpl": "{{ 1 / 0 }}"})
    url = "https://user:pw@nas.local:8443/health?token=abc#x"
    mid = await h.db.execute(
        "INSERT INTO monitors(name, type, config, tags, retries, created) VALUES('NAS','http',?, 'a, b',0,?)",
        (json.dumps({"url": url}), time.time()),
    )
    await change(h, mid, True)
    await change(h, mid, False)
    out = await outbox(h)
    assert out[0] == (mesh, None, "MH DOWN NAS")
    assert out[1] == (app, "MeshHound: NAS down", "refused at https://nas.local:8443/health")  # no password or token
    assert out[2] == (bad, None, "MH DOWN: NAS")  # the built-in text
    ev = await h.db.one("SELECT text, level FROM events WHERE source='alerts'")
    assert ev == {
        "text": "mesh_channel: template failed (text: ZeroDivisionError: division by zero); sent the built-in text",
        "level": "warn",
    }


async def test_mesh_template_is_cut_to_the_byte_limit(h):
    await add_target(h.db, cfg={"channel_idx": 1, "text_tpl": "{% for i in range(100) %}é{% endfor %}"})
    mid = await add_monitor(h.db, "NAS")
    await change(h, mid, True)
    await change(h, mid, False)
    (body,) = [o[2] for o in await outbox(h)]
    assert body == "é" * 65 and len(body.encode()) == 130


async def test_up_messages_can_be_turned_off(h):
    quiet = await add_target(h.db, cfg={"channel_idx": 1, "send_up": False})
    loud = await add_target(h.db, cfg={"channel_idx": 2})
    mid = await add_monitor(h.db, "NAS")
    for ok in (True, False, True):
        await change(h, mid, ok)
    assert [(o[0], o[2]) for o in await outbox(h)] == [
        (quiet, "MH DOWN: NAS"),
        (loud, "MH DOWN: NAS"),
        (loud, "MH UP: NAS"),
    ]


def test_digest_times():
    utc, ny = dt.UTC, ZoneInfo("America/New_York")
    mon_9 = dt.datetime(2026, 1, 5, 9, 0, tzinfo=utc).timestamp()  # a Monday
    daily = {"digest_every": "daily", "digest_at": "08:00"}
    assert messages.last_slot(daily, mon_9, utc) == mon_9 - 3600
    assert messages.last_slot(daily, mon_9 - 7200, utc) == mon_9 - 3600 - 86400
    weekly = daily | {"digest_every": "weekly", "digest_day": 4}  # Fridays
    assert messages.clock(messages.last_slot(weekly, mon_9, utc), utc) == "2026-01-02 08:00"
    assert messages.clock(messages.last_slot(daily, mon_9, ny), ny) == "2026-01-04 08:00"  # 04:00 in New York


async def test_digest_collects_then_sends_one_summary(h):
    now = time.time()
    at = dt.datetime.fromtimestamp(now + 3600, dt.UTC).strftime("%H:%M")
    tid = await add_target(h.db, "apprise", {"url": "json://localhost", "digest_at": at}, mode="digest")
    assert await h.send_digests(now) == 0  # the first check only starts collecting
    nas, web = await add_monitor(h.db, "NAS"), await add_monitor(h.db, "Web")
    for mid, ok in ((nas, True), (web, True), (nas, False), (web, False), (web, True)):
        await change(h, mid, ok)
    assert await outbox(h) == [] and len(await h.db.all("SELECT * FROM digest_entries")) == 3
    assert await h.send_digests(now + 1800) == 0  # not yet
    assert await h.send_digests(now + 7200) == 1
    assert await h.send_digests(now + 7300) == 0  # once per time
    ((target, title, body),) = await outbox(h)
    assert target == tid and title == "MeshHound: Digest: 2 down, 1 still down"
    lines = body.splitlines()
    assert lines[0].endswith(": 2 went down, 1 came back up.")
    assert lines[1].startswith("- NAS: down 1x, 1h") and lines[1].endswith("in all, still down")
    assert lines[2] == "- Web: down 1x, 0s in all" and lines[3].startswith("Still down: NAS (since ")
    assert await h.db.all("SELECT * FROM digest_entries") == []


async def test_digest_missed_while_off_is_sent_once_if_recent(h, tmp_path):
    now = time.time()
    cfg = {"url": "json://localhost", "digest_at": dt.datetime.fromtimestamp(now - 7200, dt.UTC).strftime("%H:%M")}
    tid = await add_target(h.db, "apprise", cfg, mode="digest")
    slot = messages.last_slot(cfg, now, dt.UTC)
    assert 7200 <= now - slot < 7300
    await h.db.execute("UPDATE targets SET digest_sent=? WHERE id=?", (slot - 86400, tid))
    await h.db.execute("INSERT INTO digest_entries(target_id, ts, name, event) VALUES(?,?,'NAS','down')", (tid, slot))
    assert await h.send_digests(slot + 13 * 3600) == 0  # too long ago: skipped, the alerts wait for the next one
    assert await h.db.one("SELECT COUNT(*) n FROM digest_entries") == {"n": 1}
    assert "skipped (MeshHound was off)" in (await h.db.one("SELECT text FROM events WHERE source='alerts'"))["text"]
    await h.db.execute("UPDATE targets SET digest_sent=? WHERE id=?", (slot - 86400, tid))
    sender = Sender()
    hub = await started_hub(h.db, tmp_path, sender)  # a restart two hours after the digest time makes it up
    await hub.stop()
    assert len(sender.sent) == 1 and sender.sent[0].startswith("Since ")
    assert (await h.db.one("SELECT digest_sent FROM targets"))["digest_sent"] == slot


async def test_test_message_uses_the_templates(h):
    tid = await add_target(h.db, cfg={"channel_idx": 1, "text_tpl": "{{ event }} from {{ instance }}"})
    await h.send_test(tid)
    assert (await outbox(h))[0][2] == "test from MeshHound"


async def test_upgrade_from_v0_1_1(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert "digest_sent" in [r["name"] for r in await new.all("PRAGMA table_info(targets)")]
        assert await new.all("SELECT * FROM digest_entries") == []
    finally:
        await new.close()


def test_form_preview_save_and_export(client):  # noqa: F811
    setup_admin(client)
    db = client.app.state.db
    t = csrf(client.get("/alerts").text)
    form = {"csrf": t, "kind": "mesh_channel", "channel_idx": "1", "text_tpl": "{{ prefix }} {{ monitor.name }} " * 30}
    r = client.post("/targets/preview", data=form).json()
    assert r["mesh"] and r["limit"] == 130 and r["bytes"] == 209 and r["body"] == "MH NAS " * 18 + "MH N"
    assert client.post("/targets/preview", data=form | {"csrf": "x"}).status_code == 400
    bad = client.post("/targets/preview", data=form | {"text_tpl": "{{ monitor.nam }}"}).json()
    assert bad["error"].startswith("Text template: UndefinedError")
    r = client.post("/targets/new", data=form | {"text_tpl": "{{ ''.__class__ }}"}, follow_redirects=True)
    assert "Not saved." in r.text and client.portal.call(db.all, "SELECT * FROM targets") == []
    r = client.post("/targets/new", data=form | {"mode": "digest"}, follow_redirects=True)
    assert "Apprise targets only" in r.text
    client.post("/targets/new", data=form | {"send_up": "off"})
    cfg = json.loads(client.portal.call(db.one, "SELECT config FROM targets")["config"])
    assert cfg == {"channel_idx": 1, "text_tpl": form["text_tpl"].strip(), "send_up": False}
    assert "Message template" in client.get("/alerts").text
    y = client.get("/settings/export").content
    client.portal.call(db.execute, "DELETE FROM targets")
    client.post("/settings/import", data={"csrf": t}, files={"file": ("c.yaml", y)})
    assert json.loads(client.portal.call(db.one, "SELECT config FROM targets")["config"]) == cfg
