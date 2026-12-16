"""T-311: API tokens, the read-only JSON API, its docs page and Prometheus /metrics."""

from __future__ import annotations

import hashlib
import json
import re
import time

import pytest
from fastapi.testclient import TestClient

from meshhound import auth
from meshhound import db as dbmod
from meshhound.db import DB
from meshhound.web.api import label
from meshhound.web.app import COOKIE, create_app
from tests.test_route_security import build_world

# one sample line of the text exposition format: name{labels} value
SAMPLE = re.compile(r'([a-z_]+)(?:\{((?:[a-z_]+="(?:[^"\\]|\\.)*",?)*)\})? (-?[0-9.e+]+|NaN)')
LABEL = re.compile(r'([a-z_]+)="((?:[^"\\]|\\.)*)"')


def parse_metrics(text: str) -> dict[str, list[tuple[dict, float]]]:
    """A small parser: every line is a HELP, a TYPE or a sample, and every sample's family was declared."""
    out: dict[str, list] = {}
    for line in text.splitlines():
        if line.startswith(("# HELP ", "# TYPE ")):
            name = line.split(" ")[2]
            out.setdefault(name, [])
            continue
        m = SAMPLE.fullmatch(line)
        assert m, f"not a sample line: {line!r}"
        assert m.group(1) in out, f"no HELP/TYPE for {m.group(1)}"
        labels = {k: unescape(v) for k, v in LABEL.findall(m.group(2) or "")}
        out[m.group(1)].append((labels, float(m.group(3))))
    assert text.endswith("\n")
    return out


def unescape(v: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n"}.get(m.group(1), m.group(1)), v)


@pytest.fixture
def w(tmp_path):
    with TestClient(create_app(str(tmp_path / "a.db"), str(tmp_path), start_hub=False)) as c:
        yield build_world(c, str(tmp_path / "a.db"), plain_users=False)


def bearer(w, token=None) -> dict:
    return {"Authorization": f"Bearer {token or w.api_token}"}


def admin_post(w, path, **data):
    return w.call("POST", path, "admin", w.sessions["admin"][1], data=data)


# --- tokens --------------------------------------------------------------------------------------------------


def test_token_is_shown_once_and_only_its_hash_is_kept(w):
    token = w.api_token
    assert token.startswith("mh_") and len(token) > 40
    ((name, stored, role, by),) = w.sql("SELECT name, hash, role, created_by FROM api_tokens")
    assert (name, role, by) == ("Prometheus", "viewer", "admin")
    assert stored == hashlib.sha256(token.encode()).hexdigest()
    with open(w.db_path, "rb") as f:
        assert token.encode() not in f.read()
    settings = w.call("GET", "/settings", "admin").text
    assert "Prometheus" in settings and token not in settings
    events = " ".join(t for (t,) in w.sql("SELECT text FROM events"))
    assert "made the API token 'Prometheus'" in events and token not in events


def test_token_needs_a_name(w):
    r = admin_post(w, "/settings/api-tokens/new", name="  ")
    assert r.status_code == 303 and w.sql("SELECT COUNT(*) FROM api_tokens") == [(1,)]


def test_revoked_token_stops_working(w):
    assert w.call("GET", "/api/monitors", headers=bearer(w)).status_code == 200
    r = admin_post(w, "/settings/api-tokens/{tok}/revoke")
    assert r.status_code == 303
    assert w.call("GET", "/api/monitors", headers=bearer(w)).status_code == 401
    assert any("revoked the API token 'Prometheus'" in t for (t,) in w.sql("SELECT text FROM events"))


def test_bad_tokens_and_schemes(w):
    for header in (f"Basic {w.api_token}", f"Bearer {w.api_token}x", "Bearer mh_", "Bearer", w.api_token):
        assert w.call("GET", "/api/monitors", headers={"Authorization": header}).status_code == 401


def test_last_used_is_written_at_most_once_a_minute(w):
    w.call("GET", "/api/radio", headers=bearer(w))
    ((first,),) = w.sql("SELECT last_used FROM api_tokens")
    assert first and first > time.time() - 60
    w.call("GET", "/api/radio", headers=bearer(w))
    assert w.sql("SELECT last_used FROM api_tokens") == [(first,)]
    w.sql("UPDATE api_tokens SET last_used=?", (first - 120,))
    w.call("GET", "/api/radio", headers=bearer(w))
    assert w.sql("SELECT last_used FROM api_tokens")[0][0] > first - 120


def test_token_is_not_a_login(w):
    """A token on a page, a form or a session JSON route gets what an anonymous request gets."""
    for path in ("/", "/settings", "/api/docs"):
        r = w.call("GET", path, headers=bearer(w))
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert w.call("GET", "/api/chat", headers=bearer(w)).status_code == 401
    r = w.call("POST", "/settings/api-tokens/new", headers=bearer(w), data={"name": "x"})
    assert r.status_code == 303 and w.sql("SELECT COUNT(*) FROM api_tokens") == [(1,)]


# --- the JSON API --------------------------------------------------------------------------------------------


def test_anonymous_api_gets_401_json(w):
    for path in ("/api/monitors", "/api/status", "/api/radio", "/api/openapi.json"):
        r = w.call("GET", path)
        assert r.status_code == 401 and r.headers["content-type"] == "application/json", path
        assert r.headers["www-authenticate"] == "Bearer"


def test_monitor_routes_have_the_state_and_no_secrets(w):
    t = w.sessions["admin"][1]
    w.call(
        "POST",
        "/monitors/new",
        "admin",
        t,
        data={"type": "snmp", "name": "Switch", "host": "192.168.1.2", "port": "161", "community": "s3cret-community"}
        | {"oid": "1.3.6.1.2.1.1.3.0", "interval": "60", "tags": "home, network"},
    )
    ((sid,),) = w.sql("SELECT id FROM monitors WHERE name='Switch'")
    w.sql(
        "INSERT INTO monitor_state(monitor_id, status, last_check, last_ms, last_msg) VALUES(?, 'up', 5, 12, 'ok')",
        (sid,),
    )
    w.sql("INSERT INTO results_hourly VALUES(?, ?, 4, 3, 0, 0)", (sid, int(time.time() // 3600) * 3600))
    sealed = json.loads(w.sql("SELECT config FROM monitors WHERE id=?", (sid,))[0][0])["community"]
    mons = w.call("GET", "/api/monitors", headers=bearer(w)).json()
    one = w.call("GET", f"/api/monitors/{sid}", headers=bearer(w)).json()
    status = w.call("GET", "/api/status", headers=bearer(w)).text
    sw = next(m for m in mons if m["name"] == "Switch")
    assert sw == {k: one[k] for k in sw}
    assert sw["state"] == "up" and sw["ms"] == 12 and sw["message"] == "ok" and sw["last_check"] == 5
    assert sw["tags"] == ["home", "network"] and sw["paused"] is False and sw["type"] == "snmp"
    assert one["uptime_24h"] == 75.0 and one["interval"] == 60
    push = next(m for m in mons if m["type"] == "push")
    assert push["state"] == "pending"
    for text in (json.dumps(mons), json.dumps(one), status):
        for secret in ("s3cret-community", sealed, w.ids["token"], "push_token", "config"):
            assert secret not in text
    assert w.call("GET", "/api/monitors/9999", headers=bearer(w)).json() == {"detail": "No such monitor"}


def test_incidents_are_paged(w):
    mid = w.ids["mid"]
    for i in range(7):
        w.sql(
            "INSERT INTO incidents(monitor_id, started, ended, cause) VALUES(?,?,?,?)", (mid, 1000 + i, 2000, f"c{i}")
        )
    w.sql("INSERT INTO incidents(monitor_id, started, cause) VALUES(?, 10, 'open')", (mid,))
    page1 = w.call("GET", "/api/incidents?since=0&limit=5", headers=bearer(w)).json()
    assert [i["cause"] for i in page1["incidents"]] == ["open", "c6", "c5", "c4", "c3"]
    assert page1["incidents"][0]["monitor"] == "Backup job" and page1["incidents"][0]["ended"] is None
    page2 = w.call("GET", f"/api/incidents?since=0&limit=5&before={page1['next']}", headers=bearer(w)).json()
    assert [i["cause"] for i in page2["incidents"]] == ["c2", "c1", "c0"] and page2["next"] is None
    recent = w.call("GET", "/api/incidents", headers=bearer(w)).json()  # since defaults to 7 days ago
    assert [i["cause"] for i in recent["incidents"]] == ["open"]
    many = w.call("GET", "/api/incidents?since=0&limit=100000", headers=bearer(w)).json()
    assert len(many["incidents"]) == 8
    assert w.call("GET", "/api/incidents?limit=x", headers=bearer(w)).status_code == 422


def test_radio_route(w):
    r = w.call("GET", "/api/radio", headers=bearer(w)).json()
    assert set(r) == {"type", "state", "connected", "since", "battery_mv", "battery_percent", "protocol"} | {
        "firmware",
        "model",
        "error",
    }
    assert r["connected"] is False and r["battery_percent"] is None


def test_schema_has_only_the_api_and_metrics(w):
    paths = w.call("GET", "/api/openapi.json", headers=bearer(w)).json()["paths"]
    assert all(p.startswith("/api/") or p == "/metrics" for p in paths)
    assert {"/api/monitors", "/api/monitors/{mid}", "/api/incidents", "/api/radio", "/metrics"} <= set(paths)
    assert not {"/api/docs", "/api/openapi.json", "/api/local/reload"} & set(paths)
    assert w.call("GET", "/openapi.json", "admin").status_code == 404  # FastAPI's own schema is off


def test_docs_page_lists_endpoints_with_examples(w):
    html = w.call("GET", "/api/docs", "admin").text
    assert "GET /api/incidents" in html and "GET /metrics" in html and "before" in html
    assert "uptime_24h" in html  # an example response from the schema
    assert 'href="/api/openapi.json"' in html and 'href="/metrics"' in html


# --- metrics -------------------------------------------------------------------------------------------------


def test_metrics_format_and_values(w):
    mid = w.ids["mid"]
    w.sql("UPDATE monitors SET name=? WHERE id=?", ('Back\\up "job"\nnight', mid))
    w.sql(
        "INSERT INTO monitor_state(monitor_id, status, last_check, last_ms) VALUES(?, 'down', 1765000000.5, 8)", (mid,)
    )
    w.sql("INSERT INTO incidents(monitor_id, started) VALUES(?, 1)", (mid,))
    w.sql(
        "INSERT INTO mesh_messages(ts, direction, kind, sender, text) VALUES(?, 'out', 'chan', 'MeshHound', 'x')",
        (time.time(),),
    )
    w.sql("INSERT INTO outbox(target_id, created, body, next_try) VALUES(?, 0, 'x', 0)", (w.ids["tid"],))
    r = w.call("GET", "/metrics", headers=bearer(w))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain; version=0.0.4")
    m = parse_metrics(r.text)
    labels = {"id": str(mid), "name": 'Back\\up "job"\nnight', "type": "push"}
    assert m["meshhound_monitor_up"] == [(labels, 0.0)]
    assert m["meshhound_monitor_response_ms"] == [(labels, 8.0)]
    assert m["meshhound_monitor_last_check_timestamp_seconds"] == [(labels, 1765000000.5)]
    assert m["meshhound_monitor_paused"] == [(labels, 0.0)]
    assert m["meshhound_incidents_open"] == [({}, 1.0)]
    assert m["meshhound_outbox_pending"] == [({}, 1.0)]
    assert m["meshhound_mesh_messages_sent_last_hour"] == [({}, 1.0)]
    assert m["meshhound_radio_connected"] == [({}, 0.0)]
    assert m["meshhound_radio_battery_percent"] == []  # unknown: no sample
    ((info, one),) = m["meshhound_build_info"]
    assert one == 1.0 and info["version"]


def test_label_escaping():
    assert label('a\\b"c\nd') == 'a\\\\b\\"c\\nd'
    assert label("Ünïcode ✓") == "Ünïcode ✓"


def test_metrics_modes(w):
    assert w.call("GET", "/metrics").status_code == 401  # default: a token or a login
    assert w.call("GET", "/metrics", "admin").status_code == 200
    assert 'role="alert">Anyone who can reach this port' not in w.call("GET", "/settings", "admin").text
    named = w.call("GET", "/metrics", "admin").text
    assert 'name="' in named
    assert admin_post(w, "/settings/metrics", metrics="open").status_code == 303
    r = w.call("GET", "/metrics")
    assert r.status_code == 200 and 'name="' not in r.text  # open to anyone: monitor names left out
    assert r.text.count("meshhound_monitor_up{") == named.count("meshhound_monitor_up{")  # same series, by id
    assert 'role="alert">Anyone who can reach this port' in w.call("GET", "/settings", "admin").text
    admin_post(w, "/settings/metrics", metrics="off")
    for who in (None, "admin"):
        assert w.call("GET", "/metrics", who, headers=bearer(w)).status_code == 404
    admin_post(w, "/settings/metrics", metrics="everyone")  # refused, stays off
    assert w.sql("SELECT value FROM settings WHERE key='metrics'") == [('"off"',)]


# --- migration -----------------------------------------------------------------------------------------------


async def test_upgrade_from_v0_1_1_adds_the_token_table(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    try:
        await old.execute("INSERT INTO users(username, pw_hash, created) VALUES('admin', 'x', 0)")
    finally:
        await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert (await new.one("PRAGMA user_version"))["user_version"] == len(dbmod.MIGRATIONS)
        tid, token = await auth.create_api_token(new, "Grafana", "admin")
        assert (await auth.token_user(new, f"Bearer {token}"))["role"] == "viewer"
        assert await auth.list_api_tokens(new) == [
            {"id": tid, "name": "Grafana", "role": "viewer", "created": pytest.approx(time.time(), abs=60)}
            | {"last_used": pytest.approx(time.time(), abs=60), "created_by": "admin"}
        ]
        assert await new.get_setting("metrics") == "token"
    finally:
        await new.close()


def test_session_cookie_still_reads_the_api(w):
    w.client.cookies.clear()
    w.client.cookies.set(COOKIE, w.sessions["admin"][0])
    assert w.client.get("/api/monitors").status_code == 200
