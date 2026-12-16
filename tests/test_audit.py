"""T-313: the audit log page (filters, paging, CSV) and the admin routes that used to change things silently."""

import csv
import html
import io
import os
import time

import pytest
from fastapi.testclient import TestClient

from meshhound.web import app as webapp
from meshhound.web.app import create_app
from tests.test_web import csrf, setup_admin

DAY = 86400


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(str(tmp_path / "w.db"), str(tmp_path))) as c:
        setup_admin(c)
        c.portal.call(c.app.state.db.execute, "DELETE FROM events")
        yield c


def add(c, text, source="admin", ts=None, level="info"):
    c.portal.call(
        c.app.state.db.execute,
        "INSERT INTO events(ts, level, source, text) VALUES(?,?,?,?)",
        (ts or time.time(), level, source, text),
    )


def rows(c, query="") -> list[str]:
    page = html.unescape(c.get("/audit" + query).text)
    return [chunk.split("</td>")[0] for chunk in page.split("</span></td><td>")[1:]]


def test_only_admin_and_account_events_with_filters(client):
    add(client, "admin added monitor 'NAS'")
    add(client, "bob: maintenance window 'Night' ended")
    add(client, "failed login for 'bob' from 192.168.1.9", source="auth", level="warn")
    add(client, "NAS: up → down (refused)", source="monitor")
    add(client, "alice saved their personal alert target (Apprise)", source="account")
    add(client, "admin changed 100% of things_x")
    assert set(rows(client)) == {
        "admin added monitor 'NAS'",
        "bob: maintenance window 'Night' ended",
        "failed login for 'bob' from 192.168.1.9",
        "alice saved their personal alert target (Apprise)",
        "admin changed 100% of things_x",
    }
    assert set(rows(client, "?who=bob")) == {
        "bob: maintenance window 'Night' ended",
        "failed login for 'bob' from 192.168.1.9",
    }
    assert rows(client, "?text=monitor") == ["admin added monitor 'NAS'"]
    assert rows(client, "?text=100%25") == ["admin changed 100% of things_x"]
    assert rows(client, "?text=10%25x") == []  # % is a plain character here, not a wildcard
    assert rows(client, "?who=adm") == []  # a whole name, not a prefix


def test_date_range_and_paging(client, monkeypatch):
    monkeypatch.setattr(webapp, "AUDIT_PAGE", 2)
    day = time.mktime((2026, 12, 10, 12, 0, 0, 0, 0, -1))  # noon, server time (no alert time zone set)
    for n in range(5):
        add(client, f"admin change {n}", ts=day + n * DAY)
    assert rows(client, "?since=2026-12-11&until=2026-12-12") == ["admin change 2", "admin change 1"]
    page = client.get("/audit?since=2026-12-11").text
    assert "page 1 of 2" in page and "page=2" in page and "since=2026-12-11" in page
    assert rows(client, "?since=2026-12-11&page=2") == ["admin change 2", "admin change 1"]
    assert client.get("/audit?since=yesterday").status_code == 400


def test_csv_download(client):
    add(client, "admin added monitor 'NAS'", ts=1_800_000_000)
    add(client, "=cmd|' /C calc'!A0 deleted user 'x'")  # a username can look like a formula
    add(client, "NAS: down", source="monitor")
    r = client.get("/audit.csv")
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    got = list(csv.reader(io.StringIO(r.text)))
    assert got[0] == ["time_utc", "level", "source", "event"]
    assert got[1][3].startswith("'=cmd")  # oldest first
    assert got[2] == ["2027-01-15T08:00:00Z", "info", "admin", "admin added monitor 'NAS'"]
    assert len(got) == 3
    assert len(list(csv.reader(io.StringIO(client.get("/audit.csv?text=NAS").text)))) == 2


def test_admin_changes_that_used_to_go_unlogged(client, tmp_path):
    t = csrf(client.get("/settings").text)
    client.post("/settings/general", data={"csrf": t, "instance_name": "Home", "retention_days": "90"})
    client.post("/settings/backups", data={"csrf": t, "backup_schedule": "weekly", "backup_keep": "3"})
    client.post("/settings/backups/snapshot", data={"csrf": t})
    (name,) = os.listdir(tmp_path / "backups")
    assert client.get(f"/settings/backups/{name}").status_code == 200
    log = rows(client)
    assert "admin changed the general settings" in log
    assert "admin changed the snapshot settings" in log
    assert "admin asked for a database snapshot" in log
    assert f"admin downloaded the snapshot {name}" in log


def test_page_is_linked_from_the_log(client):
    assert 'href="/audit"' in client.get("/events").text
