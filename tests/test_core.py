import asyncio
import datetime as dt
import json
import time

import pytest

from meshhound.core import Change, Hub, fit_bytes, in_quiet_hours, mesh_text
from meshhound.db import DB
from meshhound.kuma import import_backup
from meshhound.monitors import Result, clean_config


class FakeRadio:
    def __init__(self, connected=True, ack=True):
        self.connected = connected
        self.ack = ack
        self.sent = []

    async def send_channel(self, idx, text):
        self.sent.append(("chan", idx, text))
        return True, "sent"

    async def send_dm(self, key, text, attempts=3):
        self.sent.append(("dm", key, text))
        self.dm_attempts = attempts
        return (True, "acked") if self.ack else (False, "no ack")

    def contacts(self):
        return {}

    def status(self):
        return {"state": "connected", "channels": []}

    async def stop(self):
        pass


@pytest.fixture
async def hub(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    await db.open()
    await db.set_setting("batch_seconds", 3600)  # tests flush by hand
    h = Hub(db, str(tmp_path))
    h.radio = FakeRadio()
    yield h
    if h._flush_task:
        h._flush_task.cancel()
    await db.close()


async def add_monitor(db, name, mtype="tcp", retries=0, crit="normal", depends_on=None):
    return await db.execute(
        "INSERT INTO monitors(name, type, config, interval, retries, timeout, criticality, depends_on, created) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (name, mtype, "{}", 60, retries, 5, crit, depends_on, time.time()),
    )


async def add_target(db, kind="mesh_channel", cfg=None, mode="always", crit="normal"):
    return await db.execute(
        "INSERT INTO targets(name, kind, config, min_criticality, mode, created) VALUES(?,?,?,?,?,?)",
        (kind, kind, json.dumps(cfg or {"channel_idx": 1}), crit, mode, time.time()),
    )


async def mon(db, mid):
    return await db.one("SELECT * FROM monitors WHERE id=?", (mid,))


def test_fit_bytes_and_format():
    assert fit_bytes("abc", 10) == "abc"
    assert len(fit_bytes("é" * 100, 21).encode()) <= 21
    cs = [Change(i, f"Service{i}", "up", "down", "x", "normal", False) for i in range(30)]
    t = mesh_text(cs, "MH", 130)
    assert len(t.encode()) <= 130 and t.startswith("MH DOWN: Service0") and "(+" in t
    both = mesh_text([*cs[:2], Change(99, "Web", "down", "up", "", "normal", False)], "MH", 130)
    assert "DOWN: Service0, Service1" in both and "UP: Web" in both


def test_quiet_hours():
    def at(h, m=0):
        return dt.datetime(2026, 1, 1, h, m)

    assert in_quiet_hours("22:00-07:00", at(23))
    assert in_quiet_hours("22:00-07:00", at(3))
    assert not in_quiet_hours("22:00-07:00", at(12))
    assert in_quiet_hours("01:00-05:00", at(2)) and not in_quiet_hours("01:00-05:00", at(6))
    assert not in_quiet_hours("", at(2)) and not in_quiet_hours("junk", at(2))


async def test_state_machine_retries_and_alerts(hub):
    db = hub.db
    mid = await add_monitor(db, "Router", retries=2)
    await add_target(db)
    m = await mon(db, mid)
    await hub.record(m, Result(True, 3, "ok"))  # pending → up: no alert
    await hub.flush_alerts()
    assert (await db.one("SELECT status FROM monitor_state WHERE monitor_id=?", (mid,)))["status"] == "up"
    assert await db.all("SELECT * FROM outbox") == []
    assert await hub.record(m, Result(False, None, "timeout")) is True  # retry 1
    assert await hub.record(m, Result(False, None, "timeout")) is True  # retry 2
    await hub.record(m, Result(False, None, "timeout"))  # 3rd failure → down
    await hub.flush_alerts()
    rows = await db.all("SELECT * FROM outbox")
    assert len(rows) == 1 and rows[0]["body"] == "MH DOWN: Router"
    await hub.record(m, Result(True, 2, "ok"))
    await hub.flush_alerts()
    rows = await db.all("SELECT * FROM outbox ORDER BY id")
    assert rows[-1]["body"] == "MH UP: Router"
    inc = await db.one("SELECT * FROM incidents WHERE monitor_id=?", (mid,))
    assert inc["ended"] is not None


async def test_flap_inside_batch_is_dropped(hub):
    db = hub.db
    mid = await add_monitor(db, "Flappy")
    await add_target(db)
    m = await mon(db, mid)
    await hub.record(m, Result(True))
    await hub.record(m, Result(False, None, "x"))
    await hub.record(m, Result(True))
    await hub.flush_alerts()
    assert await db.all("SELECT * FROM outbox") == []


async def test_dependency_folding(hub):
    db = hub.db
    router = await add_monitor(db, "Router")
    nas = await add_monitor(db, "NAS", depends_on=router)
    await add_target(db)
    for mid in (router, nas):
        await hub.record(await mon(db, mid), Result(True))
    await hub.record(await mon(db, router), Result(False, None, "down"))
    await hub.record(await mon(db, nas), Result(False, None, "down"))
    await hub.flush_alerts()
    rows = await db.all("SELECT body FROM outbox")
    assert [r["body"] for r in rows] == ["MH DOWN: Router+1"]


async def bodies(db):
    return [r["body"] for r in await db.all("SELECT body FROM outbox ORDER BY id")]


async def test_child_failing_under_an_already_down_parent_is_folded_silently(hub):
    db = hub.db
    router = await add_monitor(db, "Router")
    nas = await add_monitor(db, "NAS", depends_on=router)
    await add_target(db)
    for mid in (router, nas):
        await hub.record(await mon(db, mid), Result(True))
    await hub.record(await mon(db, router), Result(False, None, "down"))
    await hub.flush_alerts()
    await hub.record(await mon(db, nas), Result(False, None, "down"))
    await hub.flush_alerts()
    assert await bodies(db) == ["MH DOWN: Router"]
    assert await db.one("SELECT 1 FROM events WHERE text LIKE 'NAS: down, folded into Router%'")
    await hub.record(await mon(db, nas), Result(False, None, "down"))  # still down, parent still down: quiet
    await hub.flush_alerts()
    # both come back: only the router's recovery is news
    await hub.record(await mon(db, router), Result(True))
    await hub.record(await mon(db, nas), Result(True))
    await hub.flush_alerts()
    assert await bodies(db) == ["MH DOWN: Router", "MH UP: Router"]
    assert (await db.one("SELECT alerted FROM monitor_state WHERE monitor_id=?", (nas,)))["alerted"] == "up"


async def test_folded_child_still_down_after_the_parent_recovers_is_alerted(hub):
    db = hub.db
    router = await add_monitor(db, "Router")
    nas = await add_monitor(db, "NAS", depends_on=router)
    await add_target(db)
    for mid in (router, nas):
        await hub.record(await mon(db, mid), Result(True))
    await hub.record(await mon(db, router), Result(False, None, "down"))
    await hub.flush_alerts()
    await hub.record(await mon(db, nas), Result(False, None, "disk"))
    await hub.flush_alerts()
    await hub.record(await mon(db, router), Result(True))
    await hub.flush_alerts()
    await hub.record(await mon(db, nas), Result(False, None, "disk"))
    await hub.flush_alerts()
    assert await bodies(db) == ["MH DOWN: Router", "MH UP: Router", "MH DOWN: NAS"]
    # and its recovery is announced, since its failure was
    await hub.record(await mon(db, nas), Result(True))
    await hub.flush_alerts()
    assert (await bodies(db))[-1] == "MH UP: NAS"


async def test_critical_child_is_not_folded_into_a_normal_parent_already_down(hub):
    db = hub.db
    router = await add_monitor(db, "Router", crit="normal")
    cam = await add_monitor(db, "Cam", crit="critical", depends_on=router)
    await add_target(db)
    for mid in (router, cam):
        await hub.record(await mon(db, mid), Result(True))
    await hub.record(await mon(db, router), Result(False, None, "x"))
    await hub.flush_alerts()
    await hub.record(await mon(db, cam), Result(False, None, "x"))
    await hub.flush_alerts()
    assert await bodies(db) == ["MH DOWN: Router", "MH DOWN: Cam"]


async def test_outage_mode_holds_apprise_and_releases(hub):
    db = hub.db
    inet = await add_monitor(db, "Internet", mtype="internet")
    nas = await add_monitor(db, "NAS")
    await add_target(db, "mesh_channel", mode="outage_only")
    app_t = await add_target(db, "apprise", {"url": "json://localhost"})
    for mid in (inet, nas):
        await hub.record(await mon(db, mid), Result(True))
    # NAS down while the internet is fine: apprise yes, outage-only mesh no
    await hub.record(await mon(db, nas), Result(False, None, "x"))
    await hub.flush_alerts()
    rows = await db.all("SELECT o.*, t.kind FROM outbox o JOIN targets t ON t.id=o.target_id")
    assert [r["kind"] for r in rows] == ["apprise"] and rows[0]["status"] == "queued"
    await db.execute("DELETE FROM outbox")
    # internet goes down: mesh gets it, apprise is held
    await hub.record(await mon(db, inet), Result(False, None, "x"))
    await hub.flush_alerts()
    rows = {r["kind"]: r for r in await db.all("SELECT o.*, t.kind FROM outbox o JOIN targets t ON t.id=o.target_id")}
    assert rows["mesh_channel"]["body"] == "MH DOWN: Internet"
    assert rows["apprise"]["status"] == "held"
    # back up: held ones are released
    await hub.record(await mon(db, inet), Result(True))
    await hub.flush_alerts()
    assert not await db.all("SELECT * FROM outbox WHERE status='held'")
    assert all(r["target_id"] in (1, app_t) for r in await db.all("SELECT * FROM outbox"))


async def test_quiet_hours_and_criticality(hub):
    db = hub.db
    a = await add_monitor(db, "Normal")
    b = await add_monitor(db, "Crit", crit="critical")
    await add_target(db)
    await add_target(db, "mesh_dm", {"contact": "abcdef123456"}, crit="critical")
    await db.set_setting("quiet_hours", "00:00-23:59")
    for mid in (a, b):
        await hub.record(await mon(db, mid), Result(True))
    for mid in (a, b):
        await hub.record(await mon(db, mid), Result(False, None, "x"))
    await hub.flush_alerts()
    bodies = [r["body"] for r in await db.all("SELECT body FROM outbox")]
    assert bodies == ["MH DOWN: Crit", "MH DOWN: Crit"]


async def test_outbox_sends_respects_budget_and_radio(hub):
    db = hub.db
    t = await add_target(db)
    await db.set_setting("mesh_budget_per_hour", 2)
    for i in range(3):
        await hub.enqueue(t, f"msg{i}")
    hub.radio.connected = False
    await hub.process_outbox()
    assert hub.radio.sent == []
    assert (await db.one("SELECT COUNT(*) n FROM outbox WHERE status='queued'"))["n"] == 3
    hub.radio.connected = True
    await db.execute("UPDATE outbox SET next_try=0")
    await hub.process_outbox()
    assert [s[2] for s in hub.radio.sent] == ["msg0", "msg1"]
    left = await db.one("SELECT * FROM outbox WHERE status='queued'")
    assert left["body"] == "msg2" and left["next_try"] > time.time() + 3000


async def test_dm_retries_then_fails(hub):
    db = hub.db
    hub.radio.ack = False
    await db.set_setting("mesh_budget_per_hour", 60)  # each unacked try counts all its sends
    t = await add_target(db, "mesh_dm", {"contact": "abcdef123456"})
    oid = await hub.enqueue(t, "hello")
    for _ in range(5):
        await db.execute("UPDATE outbox SET next_try=0")
        await hub.process_outbox()
    row = await db.one("SELECT * FROM outbox WHERE id=?", (oid,))
    assert row["status"] == "failed" and row["attempts"] == 5


async def test_webhook_message_goes_to_mesh_targets(hub):
    db = hub.db
    await add_target(db)
    await add_target(db, "apprise", {"url": "json://localhost"})
    n = await hub.webhook_message("Garage open " * 30)
    assert n == 1
    row = await db.one("SELECT body FROM outbox")
    assert len(row["body"].encode()) <= 130


def test_clean_config():
    assert clean_config("tcp", {"host": " nas ", "port": "445"}) == {"host": "nas", "port": 445, "family": "Any"}
    with pytest.raises(ValueError):
        clean_config("tcp", {"host": "", "port": "1"})
    with pytest.raises(ValueError):
        clean_config("tcp", {"host": "x", "port": "abc"})
    c = clean_config("http", {"url": "https://x", "keyword_invert": "on"})
    assert c["keyword_invert"] is True and c["ignore_tls"] is False and c["status_codes"] == "200-399"


async def test_kuma_import(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    await db.open()
    backup = {
        "version": "1.23.0",
        "monitorList": [
            {
                "name": "Site",
                "type": "keyword",
                "url": "https://example.com",
                "keyword": "Hi",
                "interval": 60,
                "maxretries": 1,
                "accepted_statuscodes": ["200-299"],
                "active": True,
                "tags": [{"name": "web"}],
            },
            {"name": "SSH", "type": "port", "hostname": "10.0.0.2", "port": 22, "interval": 30, "active": 1},
            {"name": "GW", "type": "ping", "hostname": "10.0.0.1", "interval": 10, "active": False},
            {"name": "Cron", "type": "push", "interval": 300},
            {"name": "Game", "type": "gamedig", "interval": 60},
            {"name": "Group", "type": "group"},
        ],
    }
    res = await import_backup(db, json.dumps(backup))
    assert res["added"] == ["Site", "SSH", "GW", "Cron"]
    assert len(res["skipped"]) == 1 and "gamedig" in res["skipped"][0]
    site = await db.one("SELECT * FROM monitors WHERE name='Site'")
    cfg = json.loads(site["config"])
    assert site["type"] == "http" and cfg["keyword"] == "Hi" and site["tags"] == "web"
    gw = await db.one("SELECT * FROM monitors WHERE name='GW'")
    assert gw["paused"] == 1 and gw["interval"] == 20
    assert (await db.one("SELECT push_token FROM monitors WHERE name='Cron'"))["push_token"]
    again = await import_backup(db, json.dumps(backup))
    assert again["added"] == []
    with pytest.raises(ValueError):
        await import_backup(db, "not json")
    await db.close()


async def test_real_checks_tcp_and_http(hub):
    """Local server: the tcp and http checks against a live socket."""
    from meshhound.monitors import Ctx, check_http, check_tcp

    async def handle(reader, writer):
        await reader.read(1024)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\nhello world")
        await writer.drain()
        writer.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    async with srv:
        assert (await check_tcp({"host": "127.0.0.1", "port": port}, 2, Ctx())).ok
        r = await check_http({"url": f"http://127.0.0.1:{port}/", "keyword": "world"}, 2, Ctx())
        assert r.ok, r.msg
        r = await check_http({"url": f"http://127.0.0.1:{port}/", "keyword": "world", "keyword_invert": True}, 2, Ctx())
        assert not r.ok
    assert not (await check_tcp({"host": "127.0.0.1", "port": port}, 1, Ctx())).ok


async def test_http_checks_share_one_tls_context(monkeypatch):
    """Every HTTP check reuses one TLS context per verify setting instead of loading the CA bundle each time."""
    import ssl

    import httpx

    from meshhound import monitors

    seen = []
    real = httpx.AsyncClient

    def spy(*a, **kw):
        seen.append(kw["verify"])
        return real(*a, **kw)

    monkeypatch.setattr(monitors.web.httpx, "AsyncClient", spy)
    for cfg in ({}, {}, {"ignore_tls": True}, {"ignore_tls": True}):
        await monitors.check_http({"url": "http://127.0.0.1:9/", **cfg}, 1, monitors.Ctx())
    assert all(isinstance(v, ssl.SSLContext) for v in seen)
    assert seen[0] is seen[1] and seen[2] is seen[3] and seen[0] is not seen[2]
    assert seen[0].verify_mode == ssl.CERT_REQUIRED and seen[0].check_hostname
    assert seen[2].verify_mode == ssl.CERT_NONE


def test_monitor_fields_dont_collide_with_form_fields():
    from meshhound.monitors import TYPES

    reserved = {"name", "type", "interval", "retries", "timeout", "criticality", "tags", "depends_on", "csrf"}
    for t, spec in TYPES.items():
        assert not reserved & {f.name for f in spec["fields"]}, t


async def test_child_not_folded_into_parent_a_target_filters_out(hub):
    db = hub.db
    router = await add_monitor(db, "Router", crit="normal")
    cam = await add_monitor(db, "Cam", crit="critical", depends_on=router)
    await add_target(db, crit="critical")
    for mid in (router, cam):
        await hub.record(await mon(db, mid), Result(True))
    for mid in (router, cam):
        await hub.record(await mon(db, mid), Result(False, None, "x"))
    await hub.flush_alerts()
    assert [r["body"] for r in await db.all("SELECT body FROM outbox")] == ["MH DOWN: Cam"]


async def test_new_monitor_down_then_up_in_one_batch_is_silent(hub):
    db = hub.db
    mid = await add_monitor(db, "New")
    await add_target(db)
    await hub.record(await mon(db, mid), Result(False, None, "x"))
    await hub.record(await mon(db, mid), Result(True))
    await hub.flush_alerts()
    assert await db.all("SELECT * FROM outbox") == []


async def test_held_released_even_when_batch_is_empty(hub):
    db = hub.db
    inet = await add_monitor(db, "Internet", mtype="internet")
    t = await add_target(db, "apprise", {"url": "json://localhost"})
    await hub.record(await mon(db, inet), Result(True))
    await hub.enqueue(t, "old news", status="held")
    await hub.record(await mon(db, inet), Result(False, None, "x"))
    await hub.record(await mon(db, inet), Result(True))  # flap: batch ends up empty
    await hub.flush_alerts()
    assert (await db.one("SELECT status FROM outbox"))["status"] == "queued"


async def test_worker_holds_queued_apprise_during_outage(hub):
    db = hub.db
    inet = await add_monitor(db, "Internet", mtype="internet")
    t = await add_target(db, "apprise", {"url": "json://localhost"})
    await hub.record(await mon(db, inet), Result(True))
    await hub.enqueue(t, "queued before the outage")
    await hub.record(await mon(db, inet), Result(False, None, "x"))
    await hub.process_outbox()
    row = await db.one("SELECT * FROM outbox")
    assert row["status"] == "held" and row["attempts"] == 0


async def test_changes_during_flush_are_not_lost(hub):
    db = hub.db
    await db.set_setting("batch_seconds", 0)
    a = await add_monitor(db, "A")
    b = await add_monitor(db, "B")
    await add_target(db)
    for mid in (a, b):
        await hub.record(await mon(db, mid), Result(True))
    await hub.record(await mon(db, a), Result(False, None, "x"))  # starts the flush task
    await asyncio.sleep(0)
    await hub.record(await mon(db, b), Result(False, None, "x"))  # arrives while flushing
    for _ in range(50):
        await asyncio.sleep(0.01)
        if not hub._pending and (hub._flush_task is None or hub._flush_task.done()):
            break
    bodies = " ".join(r["body"] for r in await db.all("SELECT body FROM outbox"))
    assert "A" in bodies and "B" in bodies


async def test_ping_rejects_option_injection():
    from meshhound.monitors import Ctx, check_ping

    r = await check_ping({"host": "-f"}, 1, Ctx())
    assert not r.ok and r.msg == "invalid host"


async def test_state_upsert_refuses_unknown_columns(hub):
    """Column names go into the SQL text, so only the known ones are accepted."""
    with pytest.raises(ValueError):
        await hub._upsert_state(1, **{"status": "up", "status=1; --": 0})


async def test_dashboard_bars_are_the_last_30_results_oldest_first(hub):
    import random

    db = hub.db
    a = await add_monitor(db, "A")
    b = await add_monitor(db, "B")
    await add_monitor(db, "No results yet")
    now = time.time()
    rows = [(a, now - i, i % 3 != 0) for i in range(40)] + [(b, now - i, i < 5) for i in range(10)]
    random.Random(1).shuffle(rows)  # inserted out of time order
    for mid, ts, ok in rows:
        await db.execute("INSERT INTO results(monitor_id, ts, ok, ms, msg) VALUES(?,?,?,?,'')", (mid, ts, ok, 1.0))
    bars = {m["name"]: m["bars"] for m in await hub.dashboard()}
    assert bars["A"] == [int(i % 3 != 0) for i in reversed(range(30))]
    assert bars["B"] == [int(i < 5) for i in reversed(range(10))]
    assert bars["No results yet"] == []


async def test_critical_alert_goes_first_when_the_budget_is_short(hub):
    db = hub.db
    await db.set_setting("mesh_budget_per_hour", 1)
    t = await add_target(db)
    await hub.enqueue(t, "normal one", priority=1)
    await hub.enqueue(t, "critical one", priority=3)
    await hub.process_outbox()
    assert [s[2] for s in hub.radio.sent] == ["critical one"]


async def test_unacked_dm_counts_every_attempt(hub):
    db = hub.db
    hub.radio.ack = False
    await db.set_setting("mesh_budget_per_hour", 60)
    t = await add_target(db, "mesh_dm", {"contact": "abcdef123456"})
    await hub.enqueue(t, "hello")
    await hub.process_outbox()
    n, _first = await hub._mesh_sent_last_hour()
    assert n == hub.radio.dm_attempts > 1


async def test_replies_have_their_own_allowance(hub):
    db = hub.db
    await db.set_setting("mesh_budget_per_hour", 1)
    await db.execute(
        "INSERT INTO mesh_messages(ts, direction, kind, sender, text, purpose) "
        "VALUES(?, 'out', 'chan', 'MeshHound', 'pong', 'reply')",
        (time.time(),),
    )
    assert (await hub._mesh_sent_last_hour())[0] == 0  # alerts still have their full budget
    assert (await hub._mesh_sent_last_hour("reply"))[0] == 1
    t = await add_target(db)
    await hub.enqueue(t, "alert")
    await hub.process_outbox()
    assert [s[2] for s in hub.radio.sent] == ["alert"]
