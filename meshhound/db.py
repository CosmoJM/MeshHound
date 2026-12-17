"""SQLite storage: one aiosqlite connection, WAL mode, numbered migrations."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable
from typing import Any

import aiosqlite

from .vault import Vault

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE users (
        id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, pw_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'user', can_chat INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
    CREATE TABLE sessions (
        token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        csrf TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);
    CREATE TABLE monitors (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, config TEXT NOT NULL DEFAULT '{}',
        interval INTEGER NOT NULL DEFAULT 60, retries INTEGER NOT NULL DEFAULT 2, timeout REAL NOT NULL DEFAULT 10,
        criticality TEXT NOT NULL DEFAULT 'normal', tags TEXT NOT NULL DEFAULT '', paused INTEGER NOT NULL DEFAULT 0,
        depends_on INTEGER REFERENCES monitors(id) ON DELETE SET NULL, push_token TEXT, created REAL NOT NULL);
    CREATE TABLE monitor_state (
        monitor_id INTEGER PRIMARY KEY REFERENCES monitors(id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'pending', since REAL, fails INTEGER NOT NULL DEFAULT 0,
        last_check REAL, last_ms REAL, last_msg TEXT);
    CREATE TABLE results (
        id INTEGER PRIMARY KEY, monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
        ts REAL NOT NULL, ok INTEGER NOT NULL, ms REAL, msg TEXT);
    CREATE INDEX results_mon_ts ON results(monitor_id, ts);
    CREATE TABLE incidents (
        id INTEGER PRIMARY KEY, monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
        started REAL NOT NULL, ended REAL, cause TEXT);
    CREATE TABLE targets (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, config TEXT NOT NULL DEFAULT '{}',
        enabled INTEGER NOT NULL DEFAULT 1, min_criticality TEXT NOT NULL DEFAULT 'normal',
        mode TEXT NOT NULL DEFAULT 'always', created REAL NOT NULL);
    CREATE TABLE outbox (
        id INTEGER PRIMARY KEY, target_id INTEGER REFERENCES targets(id) ON DELETE CASCADE, created REAL NOT NULL,
        title TEXT, body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        next_try REAL NOT NULL, last_error TEXT, sent_at REAL);
    CREATE INDEX outbox_status ON outbox(status, next_try);
    CREATE TABLE mesh_messages (
        id INTEGER PRIMARY KEY, ts REAL NOT NULL, direction TEXT NOT NULL, kind TEXT NOT NULL,
        channel_idx INTEGER, peer TEXT, sender TEXT, text TEXT NOT NULL, snr REAL, status TEXT);
    CREATE INDEX mesh_ts ON mesh_messages(ts);
    CREATE TABLE events (
        id INTEGER PRIMARY KEY, ts REAL NOT NULL, level TEXT NOT NULL, source TEXT NOT NULL, text TEXT NOT NULL);
    CREATE INDEX events_ts ON events(ts);
    """,
    # 2: hourly summaries of check results (T-201), so uptime over 90 days doesn't need every check kept
    """
    CREATE TABLE results_hourly (
        monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
        hour INTEGER NOT NULL, checks INTEGER NOT NULL, ok INTEGER NOT NULL,
        ms_sum REAL NOT NULL DEFAULT 0, ms_n INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (monitor_id, hour)) WITHOUT ROWID;
    INSERT INTO results_hourly(monitor_id, hour, checks, ok, ms_sum, ms_n)
        SELECT monitor_id, CAST(ts / 3600 AS INTEGER) * 3600, COUNT(*), SUM(ok), COALESCE(SUM(ms), 0), COUNT(ms)
        FROM results GROUP BY 1, 2;
    """,
    # 3: when MeshHound itself last heard each node (T-203); a node's own advert timestamp uses its clock
    """
    CREATE TABLE mesh_nodes (
        pubkey TEXT PRIMARY KEY, name TEXT, type INTEGER, first_heard REAL NOT NULL, last_heard REAL NOT NULL,
        snr REAL, rssi REAL, path_len INTEGER);
    """,
    # 4: what each session is, for the account page (T-215): when it was last used, from where, which browser
    """
    ALTER TABLE sessions ADD COLUMN last_seen REAL;
    ALTER TABLE sessions ADD COLUMN ip TEXT NOT NULL DEFAULT '';
    ALTER TABLE sessions ADD COLUMN agent TEXT NOT NULL DEFAULT '';
    """,
    # 5: failed logins, kept across restarts (T-216); key is "ip:<address>" or "user:<lowercase username>"
    """
    CREATE TABLE login_failures (key TEXT NOT NULL, ts REAL NOT NULL);
    CREATE INDEX login_failures_key ON login_failures(key, ts);
    """,
    # 6: repeater health readings (T-301); airtime is the node's own running total, airtime_pct since the last one
    """
    CREATE TABLE node_stats (
        monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE, ts REAL NOT NULL,
        battery_mv INTEGER, noise_floor INTEGER, airtime INTEGER, airtime_pct REAL, tx_queue INTEGER,
        uptime INTEGER, last_snr REAL, last_rssi INTEGER, telemetry TEXT);
    CREATE INDEX node_stats_monitor ON node_stats(monitor_id, ts);
    """,
    # 7: maintenance windows (T-302); `alerted` is the last state alerts reported, so a change hidden by a window
    # is alerted once the window is over if it still holds
    """
    CREATE TABLE maintenance (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, starts REAL, ends REAL,
        days TEXT NOT NULL DEFAULT '', start_time TEXT NOT NULL DEFAULT '', end_time TEXT NOT NULL DEFAULT '',
        monitor_id INTEGER REFERENCES monitors(id) ON DELETE CASCADE, tag TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL);
    ALTER TABLE monitor_state ADD COLUMN alerted TEXT NOT NULL DEFAULT 'pending';
    UPDATE monitor_state SET alerted=status WHERE status IN ('up', 'down');
    """,
    # 8: acknowledging an outage and muting a monitor for a while (T-302)
    """
    ALTER TABLE incidents ADD COLUMN acked REAL;
    ALTER TABLE incidents ADD COLUMN acked_by TEXT;
    ALTER TABLE monitors ADD COLUMN muted_until REAL;
    """,
    # 9: how many reminders an outage has had (T-303)
    """
    ALTER TABLE incidents ADD COLUMN escalated INTEGER NOT NULL DEFAULT 0;
    """,
    # 10: the incident timeline (T-309) finds incidents in a time range through these
    """
    CREATE INDEX incidents_started ON incidents(started);
    CREATE INDEX incidents_ended ON incidents(ended);
    """,
    # 11: the dashboard's custom order (T-310); 0 until an admin arranges it, then name decides ties
    """
    ALTER TABLE monitors ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
    """,
    # 12: read-only API tokens (T-311); only a SHA-256 of each token is kept, the token is shown once
    """
    CREATE TABLE api_tokens (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, hash TEXT NOT NULL UNIQUE, role TEXT NOT NULL DEFAULT 'viewer',
        created REAL NOT NULL, last_used REAL, created_by TEXT NOT NULL DEFAULT '');
    """,
    # 13: digests (T-312): alerts a digest target collected, and the last digest time each target has handled
    """
    CREATE TABLE digest_entries (
        id INTEGER PRIMARY KEY, target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
        ts REAL NOT NULL, monitor_id INTEGER, name TEXT NOT NULL, event TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
        duration REAL);
    CREATE INDEX digest_entries_target ON digest_entries(target_id, id);
    ALTER TABLE targets ADD COLUMN digest_sent REAL;
    """,
    # 14: two-step sign-in (T-313): the TOTP secret (sealed), whether it is on, the last time step used (a code
    # works once), hashed recovery codes (JSON list); logins waiting for their code; personal alert targets
    """
    ALTER TABLE users ADD COLUMN totp_secret TEXT NOT NULL DEFAULT '';
    ALTER TABLE users ADD COLUMN totp_on INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN totp_last INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN recovery TEXT NOT NULL DEFAULT '[]';
    CREATE TABLE login_pending (
        token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires REAL NOT NULL, next TEXT NOT NULL DEFAULT '/');
    ALTER TABLE targets ADD COLUMN owner INTEGER REFERENCES users(id) ON DELETE CASCADE;
    """,
    # 15: config as code (T-314): 1 on monitors and alert targets that meshhound.yaml defines (read-only in the UI)
    """
    ALTER TABLE monitors ADD COLUMN managed INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE targets ADD COLUMN managed INTEGER NOT NULL DEFAULT 0;
    """,
    # 16: browser push (T-315): each account's subscribed browsers, and the page an alert opens when it's clicked
    """
    CREATE TABLE push_subs (
        id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL, auth TEXT NOT NULL, origin TEXT NOT NULL DEFAULT '',
        browser TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
    ALTER TABLE outbox ADD COLUMN link TEXT;
    """,
    # 17: mesh insight (T-307): each time a node was heard (one row a minute at most) and hourly sums of the same for
    # the charts, the position it advertises (never one it didn't), and the neighbours a repeater last reported (its
    # own list; prefix = the first bytes of each neighbour's key)
    """
    CREATE TABLE mesh_heard (
        pubkey TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, snr REAL, rssi REAL, hops INTEGER);
    CREATE INDEX mesh_heard_node ON mesh_heard(pubkey, ts);
    CREATE INDEX mesh_heard_ts ON mesh_heard(ts);
    CREATE TABLE mesh_heard_hourly (
        pubkey TEXT NOT NULL, hour INTEGER NOT NULL, n INTEGER NOT NULL,
        snr_sum REAL NOT NULL DEFAULT 0, snr_n INTEGER NOT NULL DEFAULT 0,
        rssi_sum REAL NOT NULL DEFAULT 0, rssi_n INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (pubkey, hour)) WITHOUT ROWID;
    CREATE INDEX mesh_heard_hourly_hour ON mesh_heard_hourly(hour);
    ALTER TABLE mesh_nodes ADD COLUMN lat REAL;
    ALTER TABLE mesh_nodes ADD COLUMN lon REAL;
    CREATE TABLE mesh_neighbours (
        pubkey TEXT NOT NULL, prefix TEXT NOT NULL, snr REAL, secs_ago INTEGER, asked REAL NOT NULL,
        PRIMARY KEY (pubkey, prefix)) WITHOUT ROWID;
    """,
    # 18: the mesh budget counts transmissions (a DM nobody acked was sent several times) and keeps command replies
    # apart; critical alerts are sent first
    """
    ALTER TABLE mesh_messages ADD COLUMN cost INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE mesh_messages ADD COLUMN purpose TEXT NOT NULL DEFAULT '';
    ALTER TABLE outbox ADD COLUMN priority INTEGER NOT NULL DEFAULT 1;
    CREATE INDEX outbox_due ON outbox(status, priority, id);
    """,
]

DEFAULT_SETTINGS: dict[str, Any] = {
    "instance_name": "MeshHound",
    "batch_seconds": 20,  # collect state changes this long, then send one message per target
    "mesh_budget_per_hour": 10,  # max mesh messages per hour (airtime etiquette)
    "mesh_max_bytes": 130,
    "outbox_max_tries": 5,  # tries per alert before it is marked failed (1-20)
    "mesh_expire_hours": 12,  # mesh alerts still unsent after this long are dropped (1-72)
    "dm_attempts": 3,  # sends of one mesh DM while waiting for its ack; the 3rd and later flood (1-5)
    "quiet_hours": "",  # e.g. "22:00-07:00": only critical alerts during this window
    "time_zone": "",  # IANA name for quiet hours and alert text; "" = the server's own zone
    "outage_summary": True,  # internet back: one summary per regular target instead of every held notification
    "retention_days": 90,  # events, mesh messages, sent alerts and hourly uptime summaries
    "raw_retention_days": 7,  # every single check result (the hourly summaries outlive them)
    "backup_schedule": "daily",  # database snapshots in <data>/backups (T-314): off, daily or weekly
    "backup_keep": 7,  # snapshots kept (1-60)
    "radio": {"type": "none"},  # see radio/manager.py
    "mesh_commands": False,  # answer !status from allowed contacts
    "mesh_channel_commands": False,  # answer !status on private alert channels (at most every 5 minutes)
    "mesh_command_contacts": [],  # public-key prefixes allowed to send commands
    "escalation_minutes": 0,  # remind about a critical outage nobody acknowledged, this often (0 = off)
    "escalation_repeats": 2,  # at most this many reminders per outage (1-5)
    "escalation_repeat": True,  # reminders go to the alert targets again
    "escalation_targets": [],  # on-call order: reminder N also goes to the Nth target here
    "webhook_token": "",
    "admin_two_step": False,  # admins must turn on two-step sign-in before they can do anything else (T-313)
    "instance_id": "",  # random, made on first start; names this install to Home Assistant (MQTT discovery)
    "mqtt": {  # publish states to an MQTT broker, with Home Assistant discovery (mqtt_out.py); off by default
        "enabled": False,
        "host": "",
        "port": 1883,
        "tls": False,
        "insecure": False,  # TLS without checking the certificate (self-signed)
        "username": "",
        "password": "",  # sealed with the vault
        "base": "meshhound",
        "client_id": "",  # "" = meshhound-<instance id>
        "discovery": True,
        "prefix": "homeassistant",
    },
    "push_private_endpoints": False,  # browser push may post to private/local addresses (self-hosted push service)
    "map_tiles": "",  # online map tiles for the nodes map (T-307): "" = off (the map is drawn offline), or a tile URL
    "metrics": "token",  # Prometheus /metrics (T-311): off, token (an API token or a login) or open (no login)
    "setup_step": "done",  # setup wizard progress (T-214): a step name, "done" or "skipped"; new installs start at radio
}


class NewerDatabase(RuntimeError):
    """The database was written by a newer MeshHound; this version must not change it."""


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None
        self.vault = Vault(os.path.dirname(os.path.abspath(path)))  # secrets at rest (Apprise URLs, Bluetooth PIN)

    async def open(self) -> None:
        # one-off startup filesystem calls; not worth a thread hop
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)  # noqa: ASYNC240
        new = not os.path.exists(self.path)  # noqa: ASYNC240
        self.conn = await aiosqlite.connect(self.path)
        try:
            if new:
                os.chmod(self.path, 0o600)
            self.conn.row_factory = aiosqlite.Row
            await self.conn.execute("PRAGMA journal_mode=WAL")
            # safe in WAL mode (a power cut can lose the last moments, never corrupt), and far fewer syncs on SD cards
            await self.conn.execute("PRAGMA synchronous=NORMAL")
            await self.conn.execute("PRAGMA foreign_keys=ON")
            await self.migrate()
            await self.seal_plain_secrets()
        except BaseException:
            await self.close()  # an open connection's thread would keep a failed start alive, serving nothing
            raise

    async def seal_plain_secrets(self) -> None:
        """Encrypt secrets saved in plain text (by v0.1.x, or an import). Already encrypted values are left alone."""
        for t in await self.all("SELECT id, config FROM targets WHERE kind='apprise'"):
            cfg = json.loads(t["config"] or "{}")
            if cfg.get("url") and self.vault.seal(cfg["url"]) != cfg["url"]:
                cfg["url"] = self.vault.seal(cfg["url"])
                await self.execute("UPDATE targets SET config=? WHERE id=?", (json.dumps(cfg), t["id"]))
        radio = await self.get_setting("radio")
        if isinstance(radio, dict) and radio.get("pin") and self.vault.seal(radio["pin"]) != radio["pin"]:
            await self.set_setting("radio", radio | {"pin": self.vault.seal(radio["pin"])})

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    async def migrate(self) -> None:
        """Bring the schema up to date. Each step and its version bump are one transaction (SQLite DDL is
        transactional), so a power cut or a failure part-way leaves the database at the step before, never half-done."""
        (ver,) = await (await self.conn.execute("PRAGMA user_version")).fetchone()
        if ver > len(MIGRATIONS):
            raise NewerDatabase(
                f"This database is from a newer MeshHound (schema {ver}; this version knows up to "
                f"{len(MIGRATIONS)}). Install that newer version again, or restore a backup made with this one."
            )
        await self.conn.commit()
        for i, sql in enumerate(MIGRATIONS[ver:], start=ver + 1):
            try:
                await self.conn.executescript(f"BEGIN;\n{sql}\n;PRAGMA user_version={i};\nCOMMIT;")
            except BaseException:
                if self.conn.in_transaction:
                    await self.conn.rollback()
                raise

    # --- helpers -------------------------------------------------------------
    async def execute(self, sql: str, params: Iterable = ()) -> int:
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur.lastrowid

    async def all(self, sql: str, params: Iterable = ()) -> list[dict]:
        rows = await (await self.conn.execute(sql, tuple(params))).fetchall()
        return [dict(r) for r in rows]

    async def one(self, sql: str, params: Iterable = ()) -> dict | None:
        row = await (await self.conn.execute(sql, tuple(params))).fetchone()
        return dict(row) if row else None

    # --- settings ------------------------------------------------------------
    async def get_setting(self, key: str) -> Any:
        row = await self.one("SELECT value FROM settings WHERE key=?", (key,))
        if row is None:
            return DEFAULT_SETTINGS.get(key)
        return json.loads(row["value"])

    async def set_setting(self, key: str, value: Any) -> None:
        await self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    async def settings(self) -> dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        for r in await self.all("SELECT key, value FROM settings"):
            out[r["key"]] = json.loads(r["value"])
        return out

    # --- events log ----------------------------------------------------------
    async def log(self, source: str, text: str, level: str = "info") -> None:
        await self.execute(
            "INSERT INTO events(ts,level,source,text) VALUES(?,?,?,?)", (time.time(), level, source, text)
        )

    async def prune(self, days: int, raw_days: int | None = None) -> None:
        now = time.time()
        cut = now - days * 86400
        await self.conn.execute("DELETE FROM results WHERE ts < ?", (now - min(raw_days or days, days) * 86400,))
        await self.conn.execute("DELETE FROM results_hourly WHERE hour < ?", (cut,))
        for table, col in (("events", "ts"), ("mesh_messages", "ts"), ("node_stats", "ts")):
            await self.conn.execute(f"DELETE FROM {table} WHERE {col} < ?", (cut,))  # nosec B608  # literal names
        # the heard log is raw data, like single check results; its hourly sums and neighbour lists go with the rest
        await self.conn.execute("DELETE FROM mesh_heard WHERE ts < ?", (now - min(raw_days or days, days) * 86400,))
        await self.conn.execute("DELETE FROM mesh_heard_hourly WHERE hour < ?", (cut,))
        await self.conn.execute("DELETE FROM mesh_neighbours WHERE asked < ?", (cut,))
        await self.conn.execute(
            "DELETE FROM outbox WHERE status IN ('sent','acked','failed','dropped','summarized','interrupted') AND created < ?",
            (cut,),
        )
        await self.conn.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        await self.conn.execute("DELETE FROM login_pending WHERE expires < ?", (time.time(),))
        await self.conn.execute("DELETE FROM login_failures WHERE ts < ?", (now - 86400,))
        await self.conn.commit()


def loads(s: str | None) -> dict:
    return json.loads(s) if s else {}
