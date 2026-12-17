"""The running MeshHound instance: scheduler, alert engine, delivery queue (outbox) and the radio."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from typing import Any

from . import backup, maintenance, messages, plain, webpush
from .db import DB, loads
from .monitors import CHECKS, TYPES, Ctx, Result, secret_fields
from .mqtt_out import Publisher
from .radio.manager import RadioManager
from .tz import get_zone
from .vault import VaultError

log = logging.getLogger("meshhound")

CRIT_ORDER = {"info": 0, "normal": 1, "critical": 2}
MESH_KINDS = ("mesh_channel", "mesh_dm")
STATUS_COMMANDS = ("!status", "status?")
MESH_COMMANDS = ("!help", "!ack", "!mute", "!unmute")
TRUSTED_KEY_RE = re.compile(r"[0-9a-f]{12,64}")  # an allow-list entry, and a sender it can match
RADIO_OFF = "the radio isn't connected"  # an outbox row waiting for the radio: sent as soon as it reconnects


def parse_span(text: str) -> float | None:
    """Seconds for "30m", "1h", "2d" (or a bare number of hours); None if it isn't one."""
    m = re.fullmatch(r"(\d{1,4})\s*([mhd]?)", text.strip().lower())
    if not m:
        return None
    return int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400, "": 3600}[m.group(2)]


def span_text(s: float) -> str:
    """A mute length the way people say it: "30 min", "4 h", "7 d"."""
    s = int(s)
    if s < 3600:
        return f"{max(1, round(s / 60))} min"
    if s < 172800:
        return f"{round(s / 3600)} h"
    return f"{round(s / 86400)} d"


CHANNEL_STATUS_GAP = 300.0  # seconds between !status answers on one channel (airtime etiquette)
STATE_COLS = frozenset(
    {"status", "since", "fails", "last_check", "last_ms", "last_msg", "alerted"}
)  # monitor_state columns


# ----------------------------------------------------------------------------- formatting
RETRY_WAIT_MAX = 3600  # longest wait between two tries of one alert, in seconds


def bounded(value, default: int, low: int, high: int) -> int:
    """A whole-number setting clamped to [low, high]; the default when it is missing or not a number."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def fit_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    cut = raw[: max(0, limit - 1)].decode("utf-8", errors="ignore")
    return cut.rstrip() + "…" if len("…".encode()) + len(cut.encode()) <= limit else cut


def _name_list(names: list[str], room: int) -> str:
    """'A, B, C (+2)' fitting in `room` bytes."""
    full = ", ".join(names)
    if len(full.encode()) <= room:
        return full
    out = ""
    for i, n in enumerate(names):
        rest = len(names) - i - 1
        cand = (out + ", " if out else "") + n
        tail = f" (+{rest})" if rest else ""
        if len((cand + tail).encode()) > room:
            more = len(names) - i
            if out:
                return out + f" (+{more})"
            tail = f" (+{more - 1})" if more > 1 else ""
            return fit_bytes(fit_bytes(n, room - len(tail.encode())) + tail, room)
        out = cand
    return out


def mesh_text(changes: list[Change], prefix: str, limit: int) -> str:
    downs = [c.name + (f"+{c.dependents}" if c.dependents else "") for c in changes if c.new == "down"]
    ups = [c.name for c in changes if c.new == "up"]
    parts = []
    head = f"{prefix} " if prefix else ""
    budget = limit - len(head.encode())
    if downs and ups:
        # UP gets at least a third of the room, plus whatever the DOWN names don't need
        up_room = max(budget // 3 - 4, budget - 13 - len(", ".join(downs).encode()))
        up_part = "UP: " + _name_list(ups, up_room)
        parts.append("DOWN: " + _name_list(downs, budget - len(up_part.encode()) - 3 - 6))
        parts.append(up_part)
    elif downs:
        parts.append("DOWN: " + _name_list(downs, budget - 6))
    else:
        parts.append("UP: " + _name_list(ups, budget - 4))
    return fit_bytes(head + " | ".join(parts), limit)


def long_text(changes: list[Change]) -> tuple[str, str]:
    downs = sum(c.new == "down" for c in changes)
    ups = sum(c.new == "up" for c in changes)
    title = ", ".join(p for p in (f"{downs} down" if downs else "", f"{ups} back up" if ups else "") if p)
    lines = []
    for c in changes:
        if c.new == "down":
            extra = f" (+{c.dependents} dependent)" if c.dependents else ""
            lines.append(f"DOWN  {c.name}: {c.msg}{extra}")
        else:
            took = f" after {human_duration(c.duration)}" if c.duration else ""
            lines.append(f"UP    {c.name}{took}")
    return title, "\n".join(lines)


def outage_text(
    start: float, end: float, items: list[dict], limit: int = 20, tz: dt.tzinfo | None = None
) -> tuple[str, str]:
    """One message for an internet outage: how long it lasted and what else went down during it.

    `items` are incidents that started during the outage: {"name", "started", "ended"}, oldest first.
    Clock times are in `tz` (the configured time zone), or the server's local time when it is None.
    """
    took = human_duration(end - start)
    clock = "%H:%M" if end - start < 86400 else "%Y-%m-%d %H:%M"
    lines = [
        f"Internet was down {took}, from {dt.datetime.fromtimestamp(start, tz).strftime(clock)} "
        f"to {dt.datetime.fromtimestamp(end, tz).strftime(clock)}."
    ]
    if not items:
        lines.append("Nothing else went down during it.")
    else:
        lines.append("During it:")
        for it in items[:limit]:
            if it["ended"] is None:
                lines.append(f"- {it['name']}: still down (for {human_duration(end - it['started'])})")
            else:
                lines.append(f"- {it['name']}: down {human_duration(it['ended'] - it['started'])}, back up")
        if len(items) > limit:
            lines.append(f"…and {len(items) - limit} more (see the event log)")
    return f"Internet was down {took}", "\n".join(lines)


def digest_text(
    entries: list[dict], start: float, end: float, still: list[dict], tz: dt.tzinfo | None = None
) -> tuple[str, str]:
    """One summary of what a digest target collected (T-312): counts, each monitor's downtime, what is still down.

    `entries` are digest_entries rows, oldest first; `still` are {"name", "started"} for monitors down at `end`.
    """
    down_at = {d["name"]: d["started"] for d in still}
    per: dict[str, list] = {}
    for e in entries:
        p = per.setdefault(e["name"], [0, 0.0])
        p[0] += e["event"] == "down"
        p[1] += (e["duration"] or 0) if e["event"] == "up" else 0
    downs, ups = sum(p[0] for p in per.values()), sum(e["event"] == "up" for e in entries)
    lines = [f"Since {messages.clock(start, tz)}: {downs} went down, {ups} came back up."]
    for name, (n, took) in per.items():
        took += end - max(start, down_at[name]) if name in down_at else 0
        lines.append(f"- {name}: down {n}x, {human_duration(took)} in all{', still down' if name in down_at else ''}")
    if still:
        lines.append(
            "Still down: " + ", ".join(f"{d['name']} (since {messages.clock(d['started'], tz)})" for d in still)
        )
    elif not entries:
        lines.append("Nothing went down.")
    return f"Digest: {downs} down, {len(still)} still down", "\n".join(lines)


def alert_context(alerts: list[dict], instance: str, prefix: str) -> dict:
    """Template variables (T-312): the first DOWN (else the first) alert's fields at the top, plus the whole list."""
    first = next((a for a in alerts if a["event"] == "down"), alerts[0])
    downs = sum(a["event"] == "down" for a in alerts)
    ups = sum(a["event"] == "up" for a in alerts)
    return (
        first
        | {"instance": instance, "prefix": prefix, "count": len(alerts), "downs": downs, "ups": ups}
        | {"alerts": alerts}
    )


def alert_list(changes: list[Change], mons: dict[int, dict], tz: dt.tzinfo | None) -> list[dict]:
    return [
        {
            "event": c.new,
            "monitor": messages.monitor_vars(mons.get(c.monitor_id), c.name),
            "reason": c.msg,
            "duration": human_duration(c.duration) if c.duration else "",
            "since": messages.clock(c.ts, tz),
            "dependents": c.dependents,
        }
        for c in changes
    ]


SAMPLE_MONITORS = {
    1: {
        "name": "NAS",
        "type": "http",
        "config": '{"url": "https://nas.local/"}',
        "tags": "storage",
        "criticality": "critical",
    },
    2: {"name": "Router", "type": "ping", "config": '{"host": "192.168.1.1"}', "tags": "", "criticality": "normal"},
}


def sample_changes() -> list[Change]:
    ts = 1767650640.0  # a fixed time, so a preview always looks the same
    return [
        Change(1, "NAS", "up", "down", "connection refused", "critical", False, ts=ts),
        Change(2, "Router", "down", "up", "reply in 2 ms", "normal", False, duration=720, ts=ts),
    ]


def sample_context(s: dict) -> dict:
    alerts = alert_list(sample_changes(), SAMPLE_MONITORS, get_zone(s.get("time_zone", "")))
    return alert_context(alerts, s["instance_name"], s.get("mesh_prefix") or "MH")


async def preview(kind: str, cfg: dict, s: dict) -> dict:
    """A target's message for sample alerts: {"title", "body", "bytes", "limit"} or {"error"}. Checks each template
    strictly (an unknown name is an error here, though it renders empty when an alert goes out)."""
    sel, mesh, limit = sample_changes(), kind in MESH_KINDS, int(s["mesh_max_bytes"])
    prefix, ctx = s.get("mesh_prefix") or "MH", sample_context(s)
    for key in messages.FIELDS["mesh" if mesh else "apprise"]:
        if (cfg.get(key) or "").strip() and (err := await messages.check(cfg[key], ctx)):
            return {"error": f"{'Title' if key == 'title_tpl' else 'Text'} template: {err}"}
    if mesh:
        title, body = None, mesh_text(sel, prefix, limit)
    else:
        title, body = long_text(sel)
        title = f"{s['instance_name']}: {title}"
    title, body, err = await messages.apply(kind, cfg, ctx, title, body, None)
    if err:
        return {"error": err}
    return {
        "title": title,
        "body": messages.cut(body, limit) if mesh else body,
        "bytes": len(body.encode()),
        "mesh": mesh,
        "limit": limit,
    }


def human_duration(s: float) -> str:
    s = int(s)
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d"


def in_quiet_hours(spec: str, now: dt.datetime | None = None, tz: dt.tzinfo | None = None) -> bool:
    """Whether the wall clock in `tz` (server local time when None) is inside "HH:MM-HH:MM".

    Going by the wall clock means a window keeps its hours across a DST change: "22:00-07:00"
    still ends at 07:00 local time, and a spring-forward night is simply an hour shorter.
    """
    if not spec or "-" not in spec:
        return False
    now = now or dt.datetime.now(dt.UTC)
    now = now.astimezone(tz) if tz is not None else (now.astimezone() if now.tzinfo else now)
    try:
        a, b = (dt.time.fromisoformat(x.strip()) for x in spec.split("-", 1))
    except ValueError:
        return False
    t = now.time()
    return (a <= t < b) if a < b else (t >= a or t < b)


@dataclass
class Change:
    monitor_id: int
    name: str
    old: str
    new: str
    msg: str
    criticality: str
    is_internet: bool
    duration: float | None = None
    dependents: int = 0
    ts: float = field(default_factory=time.time)


async def enqueue(
    db: DB,
    target_id: int,
    body: str,
    title: str | None = None,
    status: str = "queued",
    link: str | None = None,
    priority: int = 1,
) -> int:
    """Add a message to the outbox. The Hub's worker sends it (at once if woken, else within 5 s). `link`: the page
    a browser push notification opens ("/monitors/3"). `priority`: CRIT_ORDER of the most critical change in it;
    higher goes first, so a critical alert never waits behind others for the hourly mesh budget."""
    return await db.execute(
        "INSERT INTO outbox(target_id, created, title, body, status, next_try, link, priority) VALUES(?,?,?,?,?,?,?,?)",
        (target_id, time.time(), title, body, status, time.time(), link, priority),
    )


async def queue_test(db: DB, target_id: int) -> int:
    """The Send test message, from the Alerts page or `meshhound test-alert`. A target's templates get the sample
    alerts with event "test"."""
    title, body = "MeshHound test", "MeshHound test message"
    t = await db.one("SELECT kind, config FROM targets WHERE id=?", (target_id,))
    if t:
        s = await db.settings()
        ctx = sample_context(s) | {"event": "test"}
        title, body, _ = await messages.apply(t["kind"], loads(t["config"]), ctx, title, body, int(s["mesh_max_bytes"]))
    return await enqueue(db, target_id, body, title=title)


# ----------------------------------------------------------------------------- hub
class Hub:
    def __init__(self, db: DB, data_dir: str = "."):
        self.db = db
        self.data_dir = data_dir
        self.radio = RadioManager(
            on_message=self._on_mesh_message, on_status=self._on_radio_status, on_heard=self._on_node_heard
        )
        self.nodes: dict[str, dict] = {}  # public key -> mesh_nodes row: when MeshHound last heard each node
        self._heard_logged: dict[str, tuple[float, bool]] = {}  # key -> when last logged, whether with a signal
        self._tasks: dict[int, asyncio.Task] = {}
        self._bg: list[asyncio.Task] = []
        self._pending: list[Change] = []
        self._seen_cmds: dict[tuple, float] = {}  # (sender, sender's time, text) -> when; see _stale_or_repeat
        self._enqueued = 0  # messages put in the outbox since start (a failed batch is kept only if none went out)
        self.loop_tick: dict[int, float] = {}  # monitor id -> when its loop last went round (monotonic); /healthz
        self.loop_errors: dict[int, str] = {}  # monitor id -> the error its loop is retrying after
        self._folded: dict[int, str] = {}  # child id -> name of the already-down parent it was folded into
        self._maint: list[dict] = []  # maintenance windows, reloaded when they or the time zone change
        self._maint_tz: dt.tzinfo | None = None
        self._flush_task: asyncio.Task | None = None
        self._outbox_wake = asyncio.Event()
        self._outbox_lock = asyncio.Lock()
        self._release_lock = asyncio.Lock()
        self._stop_sending_at: float | None = None  # shutting down: start no new sends after this (monotonic)
        self.last_push: dict[int, float] = {}
        self._check_now: dict[int, asyncio.Event] = {}
        self._chan_status_at: dict[int, float] = {}  # channel slot -> when !status was last answered there
        self.mqtt = Publisher(self)
        self.started = time.time()

    # --- lifecycle -----------------------------------------------------------
    async def start(self) -> None:
        if not await self.db.get_setting("webhook_token"):
            await self.db.set_setting("webhook_token", secrets.token_urlsafe(24))
        if not await self.db.get_setting("instance_id"):
            await self.db.set_setting("instance_id", secrets.token_hex(4))
        self.nodes = {r["pubkey"]: r for r in await self.db.all("SELECT * FROM mesh_nodes")}
        await self.reload_maintenance()
        await self._recover_outbox()
        try:
            await self.send_digests()  # one whose time passed while MeshHound was off (within 12 h)
        except Exception:
            log.exception("digests")
        await self.apply_radio_settings()
        for m in await self.db.all("SELECT * FROM monitors"):
            self._start_monitor(m)
        self._bg.append(asyncio.create_task(self._outbox_loop(), name="outbox"))
        self._bg.append(asyncio.create_task(self._housekeeping(), name="housekeeping"))
        self._bg.append(asyncio.create_task(self._escalation_loop(), name="escalation"))
        await self.mqtt.configure()
        await self.db.log("system", "MeshHound started")

    ENGINE_TASKS = ("outbox", "housekeeping", "escalation")
    STALL_SLACK = 300.0  # a monitor's loop may run this much past 3 intervals (plus its timeout) before it's stalled

    async def health(self) -> list[str]:
        """What is wrong with the engine, in plain words; empty when all is well. For /healthz and doctor."""
        problems = []
        try:
            await self.db.one("SELECT 1")
            monitors = await self.db.all("SELECT id, name, interval, timeout, paused FROM monitors")
        except Exception as e:
            return [f"the database doesn't answer: {plain.explain(e)}"]
        if not self._bg:
            return problems  # not started (tests, or the command line)
        for t in self._bg:
            if t.get_name() in self.ENGINE_TASKS and t.done():
                problems.append(f"the {t.get_name()} job has stopped")
        now = time.monotonic()
        for m in monitors:
            if m["paused"]:
                continue
            task = self._tasks.get(m["id"])
            if task is None or task.done():
                problems.append(f"monitor '{m['name']}' isn't being checked")
                continue
            tick = self.loop_tick.get(m["id"])
            limit = 3 * float(m["interval"] or 60) + float(m["timeout"] or 10) + self.STALL_SLACK
            if tick is not None and now - tick > limit:
                problems.append(f"monitor '{m['name']}' hasn't been checked for {round(now - tick)} s")
            elif m["id"] in self.loop_errors:
                problems.append(f"monitor '{m['name']}': {self.loop_errors[m['id']]}")
        return problems

    SEND_GRACE = 5.0  # seconds to keep sending on shutdown (Docker stops a container after 10 s)
    STOP_LIMIT = 8.0  # after this, a send still running is cut off

    async def stop(self) -> None:
        """Stop checks, keep the alert batch, finish the send in progress, then stop the rest.

        Alerts still waiting in the batch are written to the outbox so they go out on the next start if not now;
        the outbox keeps sending for a few seconds. A send cut off part-way is marked on the next start
        (see `_recover_outbox`), never sent twice.
        """
        checks = list(self._tasks.values()) + ([self._flush_task] if self._flush_task else [])
        for t in checks:
            t.cancel()
        await asyncio.gather(*checks, return_exceptions=True)
        self._tasks.clear()
        try:
            if self._pending:
                await self.flush_alerts()
            self._stop_sending_at = time.monotonic() + self.SEND_GRACE
            if self._bg:  # started: send what's due for a few more seconds
                self._outbox_wake.set()
                await asyncio.wait_for(self._outbox_idle(), self.STOP_LIMIT)
                left = await self.db.one("SELECT COUNT(*) n FROM outbox WHERE status IN ('queued','held')")
                await self.db.log("system", f"MeshHound stopped ({left['n']} alert(s) waiting to be sent)")
        except Exception:
            log.exception("error while stopping; unsent alerts stay in the outbox")
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        self._bg.clear()
        await self.mqtt.stop()
        await self.radio.stop()

    async def _outbox_idle(self) -> None:
        """Wait for the outbox to send what is due (until the grace time ends), or for the send in progress."""
        while True:
            async with self._outbox_lock:
                await self._process_outbox()
                due = await self.db.one(
                    "SELECT COUNT(*) n FROM outbox WHERE status='queued' AND next_try<=?", (time.time(),)
                )
            if not due["n"] or time.monotonic() >= (self._stop_sending_at or 0):
                return
            await asyncio.sleep(0.1)

    async def _recover_outbox(self) -> None:
        """A row left as 'sending' means MeshHound stopped part-way through sending it. It may have gone out, so it
        isn't sent again (no duplicates); it is marked so the Alerts page and the event log show it."""
        rows = await self.db.all("SELECT id FROM outbox WHERE status='sending'")
        if rows:
            await self.db.execute(
                "UPDATE outbox SET status='interrupted', last_error=? WHERE status='sending'",
                ("MeshHound stopped while sending this; not sent again, so it can't arrive twice",),
            )
            await self.db.log(
                "alerts", f"{len(rows)} alert(s) were being sent when MeshHound stopped; not resent", "warn"
            )

    async def apply_radio_settings(self) -> None:
        cfg = dict(await self.db.get_setting("radio") or {"type": "none"})
        cfg["data_dir"] = self.data_dir
        if cfg.get("pin"):
            try:
                cfg["pin"] = self.db.vault.open(cfg["pin"])
            except VaultError as e:
                await self.db.log("radio", f"Bluetooth PIN: {e}", "warn")
                cfg["pin"] = ""
        await self.radio.configure(cfg)

    # --- monitors ------------------------------------------------------------
    def _start_monitor(self, m: dict) -> None:
        if not m["paused"]:
            self._check_now[m["id"]] = asyncio.Event()
            self._tasks[m["id"]] = asyncio.create_task(self._monitor_loop(m["id"]), name=f"mon{m['id']}")

    async def reload_monitor(self, mid: int) -> None:
        old = self._tasks.pop(mid, None)
        if old:
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
        m = await self.db.one("SELECT * FROM monitors WHERE id=?", (mid,))
        if m is None:
            await self.mqtt.monitor_changed(mid)  # deleted: clears its MQTT topics
            return
        if m["paused"]:
            await self._upsert_state(mid, status="paused", fails=0)
        elif (await self._state(mid)).get("status") == "paused":
            await self._upsert_state(mid, status="pending", fails=0)
        self._start_monitor(m)
        await self.mqtt.monitor_changed(mid)

    def check_now(self, mid: int) -> None:
        ev = self._check_now.get(mid)
        if ev:
            ev.set()

    def push(self, mid: int) -> None:
        self.last_push[mid] = time.time()
        self.check_now(mid)

    async def _state(self, mid: int) -> dict:
        return await self.db.one("SELECT * FROM monitor_state WHERE monitor_id=?", (mid,)) or {}

    async def _upsert_state(self, mid: int, **kw) -> None:
        if not kw.keys() <= STATE_COLS:
            raise ValueError(f"unknown monitor_state column: {sorted(kw.keys() - STATE_COLS)}")
        cols = ", ".join(kw)
        await self.db.execute(
            f"INSERT INTO monitor_state(monitor_id, {cols}) VALUES(?, {', '.join('?' * len(kw))}) "  # nosec B608  # columns checked above
            f"ON CONFLICT(monitor_id) DO UPDATE SET {', '.join(f'{k}=excluded.{k}' for k in kw)}",
            (mid, *kw.values()),
        )

    async def run_check(self, m: dict) -> Result:
        ctx = Ctx(
            last_push=self.last_push.get,
            radio_contacts=self.radio.contacts,
            monitor_id=m["id"],
            interval=m["interval"],
            mesh_node=self.nodes.get,
            listening_since=self.radio.since if self.radio.connected else None,
            node_status=self.node_status if self.radio.connected else None,
            last_stats=await self.db.one(
                "SELECT * FROM node_stats WHERE monitor_id=? ORDER BY ts DESC LIMIT 1", (m["id"],)
            )
            if m["type"] == "mesh_repeater"
            else None,
        )
        res = await self._run(m, ctx)
        if ctx.stats is not None:
            st = ctx.stats
            await self.db.execute(
                "INSERT INTO node_stats(monitor_id, ts, battery_mv, noise_floor, airtime, airtime_pct, tx_queue, "
                "uptime, last_snr, last_rssi, telemetry) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    m["id"],
                    time.time(),
                    st["battery_mv"],
                    st["noise_floor"],
                    st["airtime"],
                    st["airtime_pct"],
                    st["tx_queue"],
                    st["uptime"],
                    st["last_snr"],
                    st["last_rssi"],
                    json.dumps(st["telemetry"]) if st["telemetry"] else None,
                ),
            )
        return res

    async def _run(self, m: dict, ctx: Ctx) -> Result:
        cfg = loads(m["config"])
        for name in secret_fields(m["type"]):
            try:
                cfg[name] = self.db.vault.open(cfg[name]) if cfg.get(name) else ""
            except VaultError:
                return Result(False, None, "saved password can't be read; enter it again on the edit page")
        try:
            async with asyncio.timeout(float(m["timeout"]) + 5):
                return await CHECKS[m["type"]](cfg, float(m["timeout"]), ctx)
        except TimeoutError:
            return Result(False, None, "timeout")
        except Exception as e:
            log.warning("monitor %s: check failed: %r", m["name"], e)
            return Result(False, None, plain.explain(e))

    LOOP_ERROR_WAIT = 30.0  # after an unexpected error in a monitor's loop, wait this long (at most) and go on

    async def _monitor_loop(self, mid: int) -> None:
        await asyncio.sleep(secrets.randbelow(3000) / 1000)  # spread start-up load
        state = {"first_done": False}
        while True:
            self.loop_tick[mid] = time.monotonic()
            try:
                if await self._monitor_step(mid, state) is None:
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # a database or disk error must never stop a monitor for good
                log.exception("monitor %s: error in its loop; trying again", mid)
                self.loop_errors[mid] = plain.explain(e)
                with contextlib.suppress(Exception):
                    await self.db.log("system", f"monitor {mid}: {plain.explain(e)}; trying again", "warn")
                await asyncio.sleep(self.LOOP_ERROR_WAIT)
            else:
                self.loop_errors.pop(mid, None)

    async def _monitor_step(self, mid: int, state: dict) -> bool | None:
        """One check and the wait after it. None when the monitor is gone or paused (the loop ends)."""
        m = await self.db.one("SELECT * FROM monitors WHERE id=?", (mid,))
        if m is None or m["paused"]:
            return None
        if m["type"] == "push" and not state["first_done"]:
            state["first_done"] = True
            # after a (re)start, give the job one full window to check in before judging it
            if self.last_push.get(mid) is None:
                grace = int(loads(m["config"]).get("grace") or m["interval"])
                try:
                    async with asyncio.timeout(grace):  # not wait_for: on 3.11 it can swallow a cancel
                        await self._check_now.setdefault(mid, asyncio.Event()).wait()
                except TimeoutError:
                    pass
                self._check_now[mid].clear()
                return True
        res = await self.run_check(m)
        retrying = await asyncio.shield(self.record(m, res))
        spec = TYPES.get(m["type"], {})
        floor = spec.get("min_interval", 20)  # checks over the air are never retried quickly
        wait = max(floor, min(m["interval"], 20)) if retrying else m["interval"]
        if "min_interval" in spec:  # spread checks over the air: ±10 %, so many repeaters never line up
            wait *= 0.9 + secrets.randbelow(2001) / 10000
        ev = self._check_now.setdefault(mid, asyncio.Event())
        try:
            async with asyncio.timeout(wait):
                await ev.wait()
        except TimeoutError:
            pass
        ev.clear()
        return True

    async def record(self, m: dict, res: Result) -> bool:
        """Store a result and apply the state machine. Returns True while retrying a failure."""
        now = time.time()
        mid = m["id"]
        await self.db.conn.execute(
            "INSERT INTO results(monitor_id, ts, ok, ms, msg) VALUES(?,?,?,?,?)",
            (mid, now, int(res.ok), res.ms, res.msg),
        )
        await self.db.conn.execute(
            "INSERT INTO results_hourly(monitor_id, hour, checks, ok, ms_sum, ms_n) VALUES(?,?,1,?,?,?) "
            "ON CONFLICT(monitor_id, hour) DO UPDATE SET checks=checks+1, ok=ok+excluded.ok, "
            "ms_sum=ms_sum+excluded.ms_sum, ms_n=ms_n+excluded.ms_n",
            (mid, int(now // 3600) * 3600, int(res.ok), res.ms or 0, res.ms is not None),
        )
        await self.db.conn.commit()
        st = await self._state(mid)
        status, fails, since = st.get("status", "pending"), st.get("fails", 0), st.get("since")
        new, retrying = status, False
        if res.ok:
            fails = 0
            new = "up"
        else:
            fails += 1
            if fails > m["retries"]:
                new = "down"
            else:
                retrying = status != "down"
                new = status if status in ("up", "down") else "pending"
        if new != status:
            since = now
        await self._upsert_state(
            mid, status=new, fails=fails, since=since, last_check=now, last_ms=res.ms, last_msg=res.msg
        )
        self.mqtt.monitor_result(m, new, since, now, res.ms, res.msg)
        if new != status and new in ("up", "down"):
            await self._transition(m, status, new, res.msg, now)
        elif new in ("up", "down") and st.get("alerted", new) != new and not self.maintenance_for(m, now):
            # it changed during a maintenance window, or went down while its parent was already down (folded), and is
            # still changed now that the window is over or the parent is back
            if new == "down" and await self._down_parent(mid):
                return retrying  # still folded into the parent
            parent = self._folded.pop(mid, None)
            note = f"still down after {parent} came back" if parent else "after maintenance"
            await self._alert(m, st["alerted"], new, f"{res.msg} ({note})")
        return retrying

    async def _down_parent(self, mid: int) -> str | None:
        """The name of a monitor this one depends on (directly or further up) that is down now, if any."""
        seen = {mid}
        row = await self.db.one("SELECT depends_on FROM monitors WHERE id=?", (mid,))
        p = row and row["depends_on"]
        while p and p not in seen:
            seen.add(p)
            r = await self.db.one(
                "SELECT m.name, m.depends_on, s.status FROM monitors m "
                "LEFT JOIN monitor_state s ON s.monitor_id=m.id WHERE m.id=?",
                (p,),
            )
            if not r:
                return None
            if r["status"] == "down":
                return r["name"]
            p = r["depends_on"]
        return None

    # --- acknowledge and mute ----------------------------------------------------
    MUTE_MAX = 7 * 86400

    async def ack(self, mid: int, who: str) -> bool:
        """Acknowledge the monitor's open outage (someone is on it). False when it isn't down."""
        inc = await self.db.one(
            "SELECT i.id FROM incidents i JOIN monitor_state s ON s.monitor_id=i.monitor_id "
            "WHERE i.monitor_id=? AND i.ended IS NULL AND s.status='down' ORDER BY i.id DESC LIMIT 1",
            (mid,),
        )
        if not inc:
            return False
        await self.db.execute("UPDATE incidents SET acked=?, acked_by=? WHERE id=?", (time.time(), who, inc["id"]))
        name = (await self.db.one("SELECT name FROM monitors WHERE id=?", (mid,)))["name"]
        await self.db.log("monitor", f"{who} acknowledged {name} being down")
        return True

    async def mute(self, mid: int, seconds: float, who: str) -> None:
        """No alerts for this monitor for a while (0 = unmute); a change still holding afterwards is alerted then."""
        seconds = min(seconds, self.MUTE_MAX)
        until = time.time() + seconds if seconds > 0 else None
        await self.db.execute("UPDATE monitors SET muted_until=? WHERE id=?", (until, mid))
        name = (await self.db.one("SELECT name FROM monitors WHERE id=?", (mid,)))["name"]
        what = f"muted {name} for {span_text(seconds)}" if until else f"unmuted {name}"
        await self.db.log("monitor", f"{who} {what}")

    # --- escalation (T-303) -----------------------------------------------------
    async def _escalation_loop(self) -> None:
        """Every 30 s: reminders, and digests that are due."""
        while True:
            await asyncio.sleep(30)
            for job in (self.escalate, self.send_digests):
                try:
                    await job()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(job.__name__)

    async def escalate(self, now: float | None = None) -> int:
        """Remind about critical outages nobody acknowledged. Returns how many reminders were queued.

        Reminder N is due N x escalation_minutes after the outage started, up to escalation_repeats of them. Each
        goes to the alert targets again (unless turned off) and to the Nth target on the on-call list. It stops
        when someone acknowledges, the monitor recovers, or a mute or maintenance window covers it. After a
        restart, missed reminders are not sent in a burst: only the latest one due goes out."""
        s = await self.db.settings()
        every = bounded(s.get("escalation_minutes"), 0, 0, 1440) * 60
        if not every:
            return 0
        steps = bounded(s.get("escalation_repeats"), 2, 1, 5)
        now = time.time() if now is None else now
        rows = await self.db.all(
            "SELECT i.id AS incident_id, i.started, i.escalated, m.*, st.last_msg, p.status AS parent_status "
            "FROM incidents i JOIN monitors m ON m.id=i.monitor_id JOIN monitor_state st ON st.monitor_id=m.id "
            "LEFT JOIN monitor_state p ON p.monitor_id=m.depends_on "
            "WHERE i.ended IS NULL AND i.acked IS NULL AND st.status='down' AND st.alerted='down' "
            "AND m.criticality='critical' AND m.paused=0 AND i.escalated < ?",
            (steps,),
        )
        queued = 0
        for r in rows:
            due = min(steps, int((now - r["started"]) // every))
            if due <= r["escalated"] or self.maintenance_for(r, now) or r["parent_status"] == "down":
                continue  # not yet, held, or covered by the alert about what it depends on
            await self.db.execute("UPDATE incidents SET escalated=? WHERE id=?", (due, r["incident_id"]))
            queued += await self._remind(r, due, steps, now - r["started"], s)
        return queued

    async def _remind(self, m: dict, step: int, steps: int, down_for: float, s: dict) -> int:
        targets = {t["id"]: t for t in await self.db.all("SELECT * FROM targets WHERE enabled=1")}
        outage = await self.internet_down()
        to = []
        if s.get("escalation_repeat", True):
            to = [
                t
                for t in targets.values()
                if t["owner"] is None  # a personal target only hears reminders as an on-call step
                and not (t["kind"] in MESH_KINDS and t["mode"] == "outage_only" and not outage)
                and t["mode"] != "digest"
            ]
        oncall = [int(x) for x in s.get("escalation_targets") or [] if str(x).isdigit()]
        if step <= len(oncall) and oncall[step - 1] in targets and targets[oncall[step - 1]] not in to:
            to.append(targets[oncall[step - 1]])
        mesh = [t for t in to if t["kind"] in MESH_KINDS]
        if mesh:
            sent, _ = await self._mesh_sent_last_hour()
            waiting = await self.db.one(
                "SELECT COUNT(*) n FROM outbox o JOIN targets t ON t.id=o.target_id "
                "WHERE o.status IN ('queued','sending') AND t.kind IN ('mesh_channel','mesh_dm')"
            )
            left = int(s.get("mesh_budget_per_hour") or 10) - sent - waiting["n"]
            if left < len(mesh) + 1:  # a reminder never takes the last message of the hour
                to = [t for t in to if t["kind"] not in MESH_KINDS]
                await self.db.log(
                    "alert", f"Reminder about {m['name']} not sent over the mesh: hourly limit nearly used"
                )
        name, took = m["name"], human_duration(down_for)
        prefix, tz = s.get("mesh_prefix") or "MH", get_zone(s.get("time_zone", ""))
        alert = {"event": "still_down", "monitor": messages.monitor_vars(m), "reason": m.get("last_msg") or ""}
        ctx = alert_context(
            [alert | {"duration": took, "since": messages.clock(m["started"], tz)}], s["instance_name"], prefix
        )
        for t in to:
            if t["kind"] in MESH_KINDS:
                body = fit_bytes(f"{prefix} STILL DOWN {took}: {name}. !ack {name}", int(s["mesh_max_bytes"]))
                await self.enqueue(t["id"], (await self._templated(t, ctx, None, body, s))[1])
            else:
                body = (
                    f"{name} has been down for {took}: {m.get('last_msg') or 'no answer'}. Reminder {step} of {steps}. "
                    f"Acknowledge it on its page in MeshHound, or send !ack {name} over the mesh, to stop reminders."
                )
                title, body = await self._templated(t, ctx, f"{s['instance_name']}: {name} still down", body, s)
                held = "held" if outage else "queued"
                await self.enqueue(t["id"], body, title=title, status=held, link=f"/monitors/{m['id']}")
        if to:
            await self.db.log(
                "alert", f"Reminder {step} of {steps}: {name} still down, sent to {', '.join(t['name'] for t in to)}"
            )
        return len(to)

    # --- maintenance windows ---------------------------------------------------
    async def reload_maintenance(self) -> None:
        self._maint = await self.db.all("SELECT * FROM maintenance ORDER BY id")
        self._maint_tz = get_zone(await self.db.get_setting("time_zone") or "")

    def maintenance_for(self, m: dict, now: float | None = None) -> str | None:
        """The name of a maintenance window covering this monitor now, if any."""
        now = time.time() if now is None else now
        if (m.get("muted_until") or 0) > now:
            return "muted"
        for w in self._maint:
            if maintenance.covers(w, m) and maintenance.is_active(w, now, self._maint_tz):
                return w["name"]
        return None

    async def _transition(self, m: dict, old: str, new: str, msg: str, now: float) -> None:
        mid = m["id"]
        duration = None
        if new == "down":
            await self.db.execute("INSERT INTO incidents(monitor_id, started, cause) VALUES(?,?,?)", (mid, now, msg))
        else:
            inc = await self.db.one(
                "SELECT * FROM incidents WHERE monitor_id=? AND ended IS NULL ORDER BY id DESC LIMIT 1", (mid,)
            )
            if inc:
                await self.db.execute("UPDATE incidents SET ended=? WHERE id=?", (now, inc["id"]))
                duration = now - inc["started"]
        window = self.maintenance_for(m, now)
        note = "; muted, no alert" if window == "muted" else f"; maintenance '{window}', no alert" if window else ""
        await self.db.log("monitor", f"{m['name']}: {old} → {new} ({msg}{note})", "warn" if new == "down" else "info")
        if not window:
            await self._alert(m, old, new, msg, duration)

    async def _alert(self, m: dict, old: str, new: str, msg: str, duration: float | None = None) -> None:
        mid = m["id"]
        told = (await self._state(mid)).get("alerted")
        await self._upsert_state(mid, alerted=new)
        if told == new and new == "up":
            # the down before it was never sent (folded into a parent, or during maintenance): nothing to undo
            self._folded.pop(mid, None)
            return
        if old == "pending" and new == "up":
            return  # first good check: nothing to report
        self._pending.append(Change(mid, m["name"], old, new, msg, m["criticality"], m["type"] == "internet", duration))
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_later(), name="alert-batch")

    # --- alert engine --------------------------------------------------------
    async def _flush_later(self) -> None:
        while self._pending:
            try:
                await asyncio.sleep(float(await self.db.get_setting("batch_seconds") or 0))
                await self.flush_alerts()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the changes are back in _pending (see flush_alerts): try again shortly
                log.exception("alert batch failed; trying again")
                with contextlib.suppress(Exception):
                    await self.db.log("alerts", f"sending alerts failed ({plain.explain(e)}); trying again", "warn")
                await asyncio.sleep(self.LOOP_ERROR_WAIT)

    async def internet_down(self) -> bool:
        row = await self.db.one(
            "SELECT COUNT(*) n FROM monitors m JOIN monitor_state s ON s.monitor_id=m.id "
            "WHERE m.type='internet' AND m.paused=0 AND s.status='down'"
        )
        return bool(row and row["n"])

    async def flush_alerts(self) -> None:
        changes, self._pending = self._pending, []
        if not changes:
            return
        queued = self._enqueued
        try:
            await self._flush(changes)
        except BaseException:
            if self._enqueued == queued:  # nothing went out yet: keep the whole batch for the next try
                self._pending[:0] = changes
            raise

    async def _flush(self, changes: list[Change]) -> None:
        # keep only the latest change per monitor; drop flaps that ended where they started
        latest: dict[int, Change] = {}
        first_old: dict[int, str] = {}
        for c in changes:
            first_old.setdefault(c.monitor_id, c.old)
            latest[c.monitor_id] = c
        changes = [
            c
            for mid, c in latest.items()
            if not (first_old[mid] == c.new or (first_old[mid] == "pending" and c.new == "up"))
        ]
        outage = await self.internet_down()
        if not outage:
            await self.release_held()
        if not changes:
            return
        # dependency grouping: a DOWN child whose parent is also down is folded into the parent
        states = {
            r["id"]: r
            for r in await self.db.all(
                "SELECT m.id, m.name, m.depends_on, m.criticality, s.status, s.alerted "
                "FROM monitors m LEFT JOIN monitor_state s ON s.monitor_id=m.id"
            )
        }

        def root_down(mid: int, seen=()) -> int | None:
            p = states.get(mid, {}).get("depends_on")
            if p and p not in seen and states.get(p, {}).get("status") == "down":
                return root_down(p, (*seen, mid)) or p
            return None

        roots = {c.monitor_id: root_down(c.monitor_id) for c in changes if c.new == "down"}
        # a child going down under a parent that was already reported down earlier is folded in silently: the cause
        # is known and one alert already went out. It is alerted on its own if it is still down once the parent is
        # back up (see record). Never folded into a parent of lower criticality, whose alert some targets skip.
        batch_down = {c.monitor_id for c in changes if c.new == "down"}
        kept = []
        for c in changes:
            r = roots.get(c.monitor_id)
            root = states.get(r, {})
            if (
                r is not None
                and r not in batch_down
                and root.get("alerted") == "down"
                and CRIT_ORDER.get(root.get("criticality"), 1) >= CRIT_ORDER.get(c.criticality, 1)
            ):
                self._folded[c.monitor_id] = root["name"]
                await self._upsert_state(c.monitor_id, alerted=c.old)
                await self.db.log("alerts", f"{c.name}: down, folded into {root['name']} (already down); no alert")
            else:
                kept.append(c)
        changes = kept
        if not changes:
            return

        def fold(sel: list[Change]) -> list[Change]:
            ids = {c.monitor_id for c in sel if c.new == "down"}
            out = {c.monitor_id: dc_replace(c, dependents=0) for c in sel}
            for c in sel:
                r = roots.get(c.monitor_id)
                if r is not None and r in ids:
                    out[r].dependents += 1
                    del out[c.monitor_id]
            return list(out.values())

        s = await self.db.settings()
        quiet = in_quiet_hours(s.get("quiet_hours", ""), tz=get_zone(s.get("time_zone", "")))
        internet_change = any(c.is_internet for c in changes)
        mons = {m["id"]: m for m in await self.db.all("SELECT id, name, type, config, tags, criticality FROM monitors")}
        tz, prefix = get_zone(s.get("time_zone", "")), (await self.db.get_setting("mesh_prefix")) or "MH"
        for t in await self.db.all("SELECT * FROM targets WHERE enabled=1 AND owner IS NULL"):
            sel = [c for c in changes if CRIT_ORDER.get(c.criticality, 1) >= CRIT_ORDER.get(t["min_criticality"], 1)]
            # a digest target collects; quiet hours and the outage hold don't apply to it
            if t["mode"] == "digest" and t["kind"] == "apprise":
                for c in sel:
                    await self.db.execute(
                        "INSERT INTO digest_entries(target_id, ts, monitor_id, name, event, reason, duration) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (t["id"], c.ts, c.monitor_id, c.name, c.new, c.msg, c.duration),
                    )
                continue
            if not loads(t["config"]).get("send_up", True):
                sel = [c for c in sel if c.new != "up"]
            if quiet:
                sel = [c for c in sel if c.criticality == "critical"]
            if t["kind"] not in MESH_KINDS and s.get("outage_summary", True):
                sel = [c for c in sel if not (c.is_internet and c.new == "up")]  # the outage summary says so
            sel = fold(sel)
            if not sel:
                continue
            ctx = alert_context(alert_list(sel, mons, tz), s["instance_name"], prefix)
            prio = max(CRIT_ORDER.get(c.criticality, 1) for c in sel)
            if t["kind"] in MESH_KINDS:
                if t["mode"] == "outage_only" and not (outage or internet_change):
                    continue
                body = mesh_text(sel, prefix, int(s["mesh_max_bytes"]))
                await self.enqueue(t["id"], (await self._templated(t, ctx, None, body, s))[1], priority=prio)
            else:
                title, body = long_text(sel)
                title, body = await self._templated(t, ctx, f"{s['instance_name']}: {title}", body, s)
                link = f"/monitors/{sel[0].monitor_id}" if len(sel) == 1 else "/"
                await self.enqueue(
                    t["id"], body, title=title, status="held" if outage else "queued", link=link, priority=prio
                )

    async def _templated(self, t: dict, ctx: dict, title: str | None, body: str, s: dict) -> tuple[str | None, str]:
        """The target's templates over the built-in text; a template that fails is logged and the built-in text sent."""
        title, body, problem = await messages.apply(
            t["kind"], loads(t["config"]), ctx, title, body, int(s["mesh_max_bytes"])
        )
        if problem:
            log.warning("template of target %s failed (%s); sent the built-in text", t["id"], problem)
            await self.db.log("alerts", f"{t['name']}: template failed ({problem}); sent the built-in text", "warn")
        return title, body

    # --- digests (T-312) -------------------------------------------------------
    DIGEST_CATCH_UP = 12 * 3600  # a digest time missed while MeshHound was off is made up if this recent

    async def send_digests(self, now: float | None = None) -> int:
        """Send each digest target's summary once its time has come. Returns how many were queued.

        A target's first check only notes the latest time, so collecting starts then. A time missed while MeshHound
        was off is made up once if it passed within 12 h; an older one is skipped and its alerts go in the next
        digest. While the internet is down, digests wait (they would otherwise be held and replaced by the outage
        summary)."""
        now = time.time() if now is None else now
        targets = await self.db.all("SELECT * FROM targets WHERE enabled=1 AND mode='digest' AND kind='apprise'")
        if not targets or await self.internet_down():
            return 0
        s = await self.db.settings()
        tz, queued = get_zone(s.get("time_zone", "")), 0
        for t in targets:
            slot, last = messages.last_slot(loads(t["config"]), now, tz), t["digest_sent"]
            if last is not None and slot <= last:
                continue
            await self.db.execute("UPDATE targets SET digest_sent=? WHERE id=?", (slot, t["id"]))
            if last is None:
                continue
            if now - slot > self.DIGEST_CATCH_UP:
                await self.db.log(
                    "alerts", f"{t['name']}: digest of {messages.clock(slot, tz)} skipped (MeshHound was off)"
                )
                continue
            entries = await self.db.all("SELECT * FROM digest_entries WHERE target_id=? ORDER BY id", (t["id"],))
            still = await self.db.all(
                "SELECT m.name, m.criticality, COALESCE(MIN(i.started), st.since, ?) started FROM monitors m "
                "JOIN monitor_state st ON st.monitor_id=m.id LEFT JOIN incidents i ON i.monitor_id=m.id AND "
                "i.ended IS NULL WHERE st.status='down' AND m.paused=0 GROUP BY m.id ORDER BY m.name",
                (now,),
            )
            floor = CRIT_ORDER.get(t["min_criticality"], 1)
            still = [r for r in still if CRIT_ORDER.get(r["criticality"], 1) >= floor]
            start = min([last] + [e["ts"] for e in entries])
            title, body = digest_text(entries, start, now, still, tz)
            await self.enqueue(t["id"], body, title=f"{s['instance_name']}: {title}")
            if entries:
                await self.db.execute(
                    "DELETE FROM digest_entries WHERE target_id=? AND id<=?", (t["id"], entries[-1]["id"])
                )
            queued += 1
        return queued

    async def enqueue(
        self,
        target_id: int,
        body: str,
        title: str | None = None,
        status: str = "queued",
        link: str | None = None,
        priority: int = 1,
    ) -> int:
        oid = await enqueue(self.db, target_id, body, title, status, link, priority)
        self._enqueued += 1
        self._outbox_wake.set()
        return oid

    async def release_held(self) -> None:
        """The internet is back: send what was held, or one outage summary per target instead (setting)."""
        async with self._release_lock:  # flush_alerts and the outbox worker can both get here
            held = await self.db.all(
                "SELECT o.id, o.target_id, o.created, t.min_criticality, t.enabled FROM outbox o "
                "JOIN targets t ON t.id=o.target_id WHERE o.status='held' ORDER BY o.id"
            )
            if not held:
                return
            s = await self.db.settings()
            if not s.get("outage_summary", True):
                await self.db.execute(
                    "UPDATE outbox SET status='queued', next_try=? WHERE status='held'", (time.time(),)
                )
                await self.db.log("alerts", f"internet back: releasing {len(held)} held notification(s)")
                self._outbox_wake.set()
                return
            now = time.time()
            start = await self._outage_start(min(h["created"] for h in held))
            by_target: dict[int, list[dict]] = {}
            for h in held:
                by_target.setdefault(h["target_id"], []).append(h)
            for tid, rows in by_target.items():
                ids = [r["id"] for r in rows]
                await self.db.execute(
                    f"UPDATE outbox SET status='summarized' WHERE id IN ({','.join('?' * len(ids))})",  # nosec B608  # placeholders only
                    ids,
                )
                if rows[0]["enabled"]:
                    title, body = outage_text(
                        start,
                        now,
                        await self._outage_items(start, now, rows[0]["min_criticality"]),
                        tz=get_zone(s.get("time_zone", "")),
                    )
                    await self.enqueue(tid, body, title=f"{s['instance_name']}: {title}")
            await self.db.log(
                "alerts", f"internet back: sent an outage summary in place of {len(held)} held notification(s)"
            )
            self._outbox_wake.set()

    async def _outage_start(self, first_held: float) -> float:
        """When the outage began: the earliest internet monitor incident still open when the first alert was held."""
        row = await self.db.one(
            "SELECT MIN(i.started) start FROM incidents i JOIN monitors m ON m.id=i.monitor_id "
            "WHERE m.type='internet' AND i.started <= ? AND (i.ended IS NULL OR i.ended >= ?)",
            (first_held, first_held),
        )
        return min(row["start"] or first_held, first_held)

    async def _outage_items(self, start: float, end: float, min_criticality: str) -> list[dict]:
        rows = await self.db.all(
            "SELECT m.name, m.criticality, i.started, i.ended FROM incidents i JOIN monitors m ON m.id=i.monitor_id "
            "WHERE m.type!='internet' AND i.started >= ? AND i.started <= ? ORDER BY i.started, i.id",
            (start, end),
        )
        floor = CRIT_ORDER.get(min_criticality, 1)
        return [r for r in rows if CRIT_ORDER.get(r["criticality"], 1) >= floor]

    async def send_test(self, target_id: int) -> None:
        await queue_test(self.db, target_id)
        self.wake_outbox()

    def wake_outbox(self) -> None:
        self._outbox_wake.set()

    async def webhook_message(self, text: str, target_id: int | None = None) -> int:
        """Inbound webhook → mesh targets (or one given target)."""
        limit = int(await self.db.get_setting("mesh_max_bytes"))
        if target_id:
            targets = await self.db.all("SELECT * FROM targets WHERE id=? AND enabled=1", (target_id,))
        else:
            targets = await self.db.all(
                "SELECT * FROM targets WHERE enabled=1 AND owner IS NULL AND kind IN ('mesh_channel','mesh_dm')"
            )
        for t in targets:
            await self.enqueue(t["id"], fit_bytes(text, limit) if t["kind"] in MESH_KINDS else text)
        return len(targets)

    # --- outbox worker -------------------------------------------------------
    REPLY_BUDGET = 10  # command and !status replies an hour: their own allowance, so they never hold up alerts

    async def _mesh_sent_last_hour(self, purpose: str = "") -> tuple[int, float | None]:
        """Transmissions MeshHound made in the last hour, and when the oldest was. Alerts and radio actions share
        the hourly budget; command replies (`purpose="reply"`) have their own. A DM nobody acked counts as many
        times as it was sent."""
        reply = "=" if purpose == "reply" else "!="
        row = await self.db.one(
            "SELECT COALESCE(SUM(cost), 0) n, MIN(ts) first FROM mesh_messages WHERE direction='out' "
            f"AND sender='MeshHound' AND purpose {reply} 'reply' AND ts > ?",  # nosec B608  # one of two fixed strings
            (time.time() - 3600,),
        )
        return row["n"], row["first"]

    async def _log_tx(self, kind: str, cfg: dict, text: str, status: str, cost: int = 1, purpose: str = "") -> None:
        await self.db.execute(
            "INSERT INTO mesh_messages(ts, direction, kind, channel_idx, peer, sender, text, status, cost, purpose) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                time.time(),
                "out",
                kind,
                cfg.get("channel_idx") if kind == "chan" else None,
                cfg.get("contact") if kind == "dm" else None,
                "MeshHound",
                text,
                status,
                cost,
                purpose,
            ),
        )

    async def _outbox_loop(self) -> None:
        while True:
            try:
                await self.process_outbox()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("outbox error")
            try:
                async with asyncio.timeout(5):
                    await self._outbox_wake.wait()
            except TimeoutError:
                pass
            self._outbox_wake.clear()

    async def process_outbox(self) -> None:
        async with self._outbox_lock:
            await self._process_outbox()

    async def _process_outbox(self) -> None:
        now = time.time()
        outage = await self.internet_down()
        if outage:
            await self.db.execute(
                "UPDATE outbox SET status='held' WHERE status='queued' AND target_id IN "
                "(SELECT id FROM targets WHERE kind NOT IN ('mesh_channel','mesh_dm'))"
            )
        else:
            await self.release_held()
        rows = await self.db.all(
            "SELECT o.*, t.kind, t.config tconfig, t.name tname FROM outbox o JOIN targets t ON t.id=o.target_id "
            "WHERE o.status='queued' AND o.next_try<=? ORDER BY o.priority DESC, o.id LIMIT 20",
            (now,),
        )
        budget = int(await self.db.get_setting("mesh_budget_per_hour") or 10)
        expire_h = bounded(await self.db.get_setting("mesh_expire_hours"), 12, 1, 72)
        dm_attempts = bounded(await self.db.get_setting("dm_attempts"), 3, 1, 5)
        for o in rows:
            if self._stop_sending_at is not None and time.monotonic() >= self._stop_sending_at:
                return  # shutting down: what's left is sent on the next start
            cfg = loads(o["tconfig"])
            if o["kind"] in MESH_KINDS:
                if now - o["created"] > expire_h * 3600:
                    await self._finish(o, "dropped", f"older than {expire_h} h")
                    continue
                if not self.radio.connected:
                    await self.db.execute(
                        "UPDATE outbox SET next_try=?, last_error=? WHERE id=?",
                        (now + 15, RADIO_OFF, o["id"]),
                    )
                    continue
                n, first = await self._mesh_sent_last_hour()
                if n >= budget:
                    await self.db.execute(
                        "UPDATE outbox SET next_try=?, last_error=? WHERE id=?",
                        ((first or now) + 3601, "hourly mesh budget used", o["id"]),
                    )
                    continue
                await self._claim(o)
                cost = 1
                try:
                    if o["kind"] == "mesh_channel" and (changed := self._channel_changed(cfg)):
                        ok, info, cost = False, changed, 0  # nothing went on air
                    elif o["kind"] == "mesh_channel":
                        ok, info = await self.radio.send_channel(int(cfg.get("channel_idx", 0)), o["body"])
                    else:
                        ok, info = await self.radio.send_dm(cfg.get("contact", ""), o["body"], attempts=dm_attempts)
                        cost = 1 if ok else dm_attempts  # unacked: every attempt went on air (the later ones flood)
                except Exception as e:
                    ok, info = False, plain.explain(e)
                if cost:
                    await self._log_tx(
                        "chan" if o["kind"] == "mesh_channel" else "dm",
                        cfg,
                        o["body"],
                        info if ok else "failed: " + info,
                        cost=cost,
                    )
                if ok:
                    await self._finish(o, "acked" if info == "acked" else "sent")
                else:
                    await self._retry(o, info)
            elif o["kind"] == "apprise":
                try:
                    url = self.db.vault.open(cfg.get("url", ""))
                except VaultError as e:
                    await self._finish(o, "failed", str(e))
                    continue
                await self._claim(o)
                try:
                    ok, info = await self._apprise(url, o["title"] or "MeshHound", o["body"])
                except Exception as e:
                    ok, info = False, plain.explain(e)
                if ok:
                    await self._finish(o, "sent")
                else:
                    await self._retry(o, info)
            elif o["kind"] == "webpush":
                await self._claim(o)
                try:
                    ok, info = await webpush.deliver(self.db, o["title"] or "MeshHound", o["body"], o["link"])
                except Exception as e:
                    ok, info = False, plain.explain(e)
                if ok is None:
                    await self._finish(o, "dropped", info)
                elif ok:
                    await self._finish(o, "sent")
                else:
                    await self._retry(o, info)
            else:
                await self._finish(o, "failed", f"unknown target kind {o['kind']}")

    async def _claim(self, o: dict) -> None:
        """Mark the row as being sent, so a stop part-way through can be told apart from 'not sent yet'."""
        await self.db.execute("UPDATE outbox SET status='sending' WHERE id=?", (o["id"],))

    async def _finish(self, o: dict, status: str, err: str | None = None) -> None:
        await self.db.execute(
            "UPDATE outbox SET status=?, sent_at=?, last_error=?, attempts=attempts+1 WHERE id=?",
            (status, time.time(), err, o["id"]),
        )
        if status in ("failed", "dropped"):
            await self.db.log("delivery", f"{o['tname']}: {status} ({err})", "warn")

    def _channel_changed(self, cfg: dict) -> str:
        """Why a channel target must not send now ('' if it may): its slot holds another channel than the one saved,
        or a public one it wasn't saved for. Alerts often name hosts; they must never leak to whoever owns the slot
        now. Unknown (radio info not read yet, or a target saved before this check): sent as before."""
        idx = int(cfg.get("channel_idx", 0))
        chans = getattr(self.radio, "channels", None) or []
        if not chans:
            return ""
        now = next((c for c in chans if c["idx"] == idx), None)
        saved = cfg.get("channel_name")
        if now is None:
            return f"channel slot {idx} is empty now: check the alert target"
        if saved and now["name"] != saved:
            return f"channel slot {idx} now holds '{now['name']}', not '{saved}': check the alert target"
        if now.get("open") and not cfg.get("public_ok"):
            return f"channel slot {idx} ('{now['name']}') is public: check the alert target"
        return ""

    async def _retry(self, o: dict, err: str) -> None:
        attempts = o["attempts"] + 1
        if attempts >= bounded(await self.db.get_setting("outbox_max_tries"), 5, 1, 20):
            await self._finish(o, "failed", err)
            return
        await self.db.execute(
            "UPDATE outbox SET status='queued', attempts=?, next_try=?, last_error=? WHERE id=?",
            (attempts, time.time() + min(RETRY_WAIT_MAX, 30 * 2**attempts), err, o["id"]),
        )

    @staticmethod
    async def _apprise(url: str, title: str, body: str) -> tuple[bool, str]:
        from . import notify

        return await notify.send(url, title, body)

    # --- radio events --------------------------------------------------------
    async def _on_radio_status(self, state: str, detail: str) -> None:
        self.mqtt.radio_changed()
        if state in ("connected", "waiting", "error"):
            await self.db.log(
                "radio", f"{state}{': ' + detail if detail else ''}", "info" if state == "connected" else "warn"
            )
        if state == "connected":
            # messages that were waiting for the radio are due now, not at their next 15 s retry
            await self.db.execute(
                "UPDATE outbox SET next_try=? WHERE status='queued' AND last_error IN (?, 'radio not connected')",
                (time.time(), RADIO_OFF),
            )
            self._outbox_wake.set()
            if self._bg and (await self.db.get_setting("room_passwords") or {}):
                self._bg = [t for t in self._bg if not t.done()]
                self._bg.append(asyncio.create_task(self._room_relogin(), name="room-login"))

    # --- room servers ----------------------------------------------------------
    ROOM_LOGIN_GAP = 2.0  # seconds between automatic logins, so a reconnect doesn't burst the mesh

    async def room_login(self, pubkey: str, password: str, remember: bool, who: str) -> tuple[bool, str]:
        """Log in to a room server; with `remember`, keep the password (encrypted) to log in again after a reconnect."""
        ok, info = await self.radio.login(pubkey, password)
        c = self.radio.contact_by_prefix(pubkey) or {}
        name, key = c.get("adv_name") or pubkey[:12], (c.get("public_key") or pubkey).lower()
        saved = dict(await self.db.get_setting("room_passwords") or {})
        if ok and remember:
            saved[key] = self.db.vault.seal(password)
        elif not remember:
            saved.pop(key, None)
        await self.db.set_setting("room_passwords", saved)
        await self.db.log(
            "radio",
            f"{who} logged in to room '{name}'{' (password saved)' if ok and remember else ''}"
            if ok
            else f"{who} couldn't log in to room '{name}': {info}",
            "info" if ok else "warn",
        )
        return ok, info

    async def node_status(self, pubkey: str, password: str, telemetry: bool) -> tuple[dict | None, list | None, str]:
        """A repeater's status (and telemetry), logging in first when this radio isn't logged in to it.

        A node forgets logins when it restarts, so an unanswered request after an earlier login logs in once more."""
        fresh = False
        if password and pubkey[:12] not in self.radio.room_logins:
            ok, why = await self.radio.login(pubkey, password)
            if not ok:
                return None, None, f"login: {why}"
            fresh = True
        st, why = await self.radio.request_status(pubkey)
        if st is None and why == "no answer" and password and not fresh:
            ok, again = await self.radio.login(pubkey, password)
            if not ok:
                return None, None, f"login: {again}"
            st, why = await self.radio.request_status(pubkey)
        if st is None:
            return None, None, why
        readings = None
        if telemetry:
            readings, _ = await self.radio.request_telemetry(pubkey)  # optional: the status alone decides
        return st, readings, "ok"

    async def _room_relogin(self) -> None:
        for key, sealed in (await self.db.get_setting("room_passwords") or {}).items():
            await asyncio.sleep(self.ROOM_LOGIN_GAP)
            try:
                password = self.db.vault.open(sealed)
            except VaultError as e:
                await self.db.log("radio", f"saved room password can't be read: {e}", "warn")
                continue
            ok, info = await self.radio.login(key, password)
            if not ok:
                name = (self.radio.contact_by_prefix(key) or {}).get("adv_name") or key[:12]
                await self.db.log("radio", f"couldn't log in again to room '{name}': {info}", "warn")

    async def _on_mesh_message(self, msg: dict) -> None:
        await self.db.execute(
            "INSERT INTO mesh_messages(ts, direction, kind, channel_idx, peer, sender, text, snr) VALUES(?,?,?,?,?,?,?,?)",
            (
                msg["ts"],
                "in",
                msg["kind"],
                msg.get("channel_idx"),
                msg.get("peer"),
                msg.get("sender"),
                msg["text"],
                msg.get("snr"),
            ),
        )
        text = msg["text"].strip()
        is_command = text.split(" ", 1)[0].lower() in MESH_COMMANDS and msg["kind"] == "dm"
        if not is_command and text.lower() not in STATUS_COMMANDS:
            return
        if msg.get("room"):
            return  # a room server passing on someone's post: the author isn't who the room's key says
        if why := self._stale_or_repeat(msg, text):
            who = msg.get("sender") or msg.get("peer") or "?"
            await self.db.log("mesh", f"'{text[:40]}' from {who} not run: {why}", "warn")
            return
        if is_command:
            await self._dm_command(msg, text)
            return
        if msg["kind"] == "dm":
            await self._dm_status(msg)
        elif msg["kind"] == "chan":
            await self._channel_status(msg)

    async def _status_budget_left(self, s: dict, where: str) -> bool:
        n, _ = await self._mesh_sent_last_hour("reply")
        if n >= min(self.REPLY_BUDGET, int(s.get("mesh_budget_per_hour") or 10)):
            await self.db.log("mesh", f"!status {where} ignored: hourly allowance for replies used", "warn")
            return False
        return True

    def _trusted(self, s: dict, peer: str) -> bool:
        """The sender is on the allow-list. Both sides must be at least 12 hex characters (6 bytes of the key, what
        the radio reports): a short entry would trust a large part of the mesh, an empty sender nobody."""
        if not s.get("mesh_commands") or not TRUSTED_KEY_RE.fullmatch(peer or ""):
            return False
        allowed = [a.lower() for a in s.get("mesh_command_contacts") or [] if TRUSTED_KEY_RE.fullmatch(a.lower())]
        return any(peer.startswith(a) or a.startswith(peer) for a in allowed)

    COMMAND_MAX_AGE = 600  # a command or !status sent longer ago than this (by the sender's clock) isn't run
    _SEEN_KEEP = 3600  # how long a command is remembered, so a repeat of it isn't run twice

    def _stale_or_repeat(self, msg: dict, text: str) -> str:
        """Why a command can't be run ('' if it can): sent too long ago, or the same message again (a replay, or
        the sender's retry after a lost ACK)."""
        now, sent = time.time(), msg.get("sent_ts")
        self._seen_cmds = {k: t for k, t in self._seen_cmds.items() if now - t < self._SEEN_KEEP}
        if isinstance(sent, int | float) and sent > 0:
            if abs(now - sent) > self.COMMAND_MAX_AGE:
                return f"sent {round(abs(now - sent) / 60)} min ago by its clock (old, or replayed)"
            seen = (msg.get("peer") or msg.get("sender") or "", int(sent), text)
            if msg.get("kind") == "dm" and seen in self._seen_cmds:  # channels have their own 5-minute gap
                return "a repeat of one already answered"
            self._seen_cmds[seen] = now
        return ""

    async def _dm_command(self, msg: dict, text: str) -> None:
        """!help, !ack <name>, !mute <name> [1h], !unmute <name>: direct messages from the listed contacts only.

        On a channel anyone with the key could send them, so channels never get these."""
        s = await self.db.settings()
        peer = (msg.get("peer") or "").lower()
        if not self._trusted(s, peer):
            return
        cmd, _, rest = text.partition(" ")
        cmd, rest = cmd.lower(), rest.strip()
        who = f"{msg.get('sender') or peer[:12]} (mesh)"
        if cmd == "!help":
            reply = "MH: !status, !ack <name>, !mute <name> 1h, !unmute <name>"
        else:
            words = rest.rsplit(" ", 1)
            span = parse_span(words[1]) if cmd == "!mute" and len(words) == 2 else None
            name = words[0] if span is not None else rest
            m = await self._monitor_named(name)
            if m is None:
                reply = f"MH: no monitor called {name}" if name else f"MH: which one? {cmd} <name>"
            elif cmd == "!ack":
                reply = f"MH: acked {m['name']}" if await self.ack(m["id"], who) else f"MH: {m['name']} isn't down"
            elif cmd == "!mute":
                await self.mute(m["id"], span or 3600, who)
                reply = f"MH: muted {m['name']} for {span_text(min(span or 3600, self.MUTE_MAX))}"
            else:
                await self.mute(m["id"], 0, who)
                reply = f"MH: unmuted {m['name']}"
        if not await self._status_budget_left(s, f"{cmd} from {peer[:12]}"):
            return
        reply = fit_bytes(reply, int(s["mesh_max_bytes"]))
        ok, info = await self.radio.send_dm(peer, reply)
        await self._log_tx("dm", {"contact": peer}, reply, info if ok else "failed: " + info, purpose="reply")

    async def _monitor_named(self, name: str) -> dict | None:
        """A monitor by its name (any case), or by the start of exactly one name."""
        if not name:
            return None
        rows = await self.db.all("SELECT * FROM monitors")
        low = name.lower()
        exact = [r for r in rows if r["name"].lower() == low]
        starts = [r for r in rows if r["name"].lower().startswith(low)]
        return exact[0] if exact else starts[0] if len(starts) == 1 else None

    async def _dm_status(self, msg: dict) -> None:
        s = await self.db.settings()
        peer = (msg.get("peer") or "").lower()
        if self._trusted(s, peer):
            if not await self._status_budget_left(s, f"from {peer[:12]}"):
                return
            line = await self.status_line(int(s["mesh_max_bytes"]))
            ok, info = await self.radio.send_dm(peer, line)
            await self._log_tx("dm", {"contact": peer}, line, info if ok else "failed: " + info, purpose="reply")

    async def _channel_status(self, msg: dict) -> None:
        """Answer !status on a private channel that MeshHound already sends alerts to, at most every few minutes."""
        s = await self.db.settings()
        idx = msg.get("channel_idx")
        if not s.get("mesh_channel_commands") or idx is None:
            return
        idx = int(idx)
        chan = next((c for c in self.radio.status().get("channels") or [] if c.get("idx") == idx), None)
        if chan is None or chan.get("open", idx == 0):
            return  # Public, hashtag or unknown channel: never answer where anyone can read and ask
        targets = await self.db.all("SELECT config FROM targets WHERE enabled=1 AND kind='mesh_channel'")
        if not any(int(loads(t["config"]).get("channel_idx", -1)) == idx for t in targets):
            return  # only the channel alerts already go to
        where = f"on channel '{chan.get('name') or idx}'"
        since = time.monotonic() - self._chan_status_at.get(idx, -1e9)
        if since < CHANNEL_STATUS_GAP:
            await self.db.log("mesh", f"!status {where} ignored: answered {int(since)} s ago")
            return
        if not await self._status_budget_left(s, where):
            return
        self._chan_status_at[idx] = time.monotonic()
        line = await self.status_line(int(s["mesh_max_bytes"]))
        ok, info = await self.radio.send_channel(idx, line)
        await self._log_tx("chan", {"channel_idx": idx}, line, info if ok else "failed: " + info, purpose="reply")

    async def status_line(self, limit: int = 130) -> str:
        rows = await self.db.all(
            "SELECT m.name, s.status FROM monitors m LEFT JOIN monitor_state s ON s.monitor_id=m.id WHERE m.paused=0"
        )
        down = [r["name"] for r in rows if r["status"] == "down"]
        up = sum(r["status"] == "up" for r in rows)
        if not down:
            return fit_bytes(f"MH: all {up} OK", limit)
        return fit_bytes(f"MH: {up} OK, DOWN: " + _name_list(down, limit - 20), limit)

    HEARD_LOG_GAP = 60.0  # the heard log keeps one row a minute per node (the same advert arrives over many paths)

    async def _on_node_heard(self, h: dict) -> None:
        now = time.time()
        pk = h["public_key"]
        n = self.nodes.get(pk) or {"pubkey": pk, "first_heard": now}
        n.update({k: h[k] for k in ("name", "type", "snr", "rssi", "path_len") if h.get(k) is not None})
        if h.get("lat") is not None and h.get("lon") is not None:  # only what the node itself advertised
            n["lat"], n["lon"] = round(float(h["lat"]), 6), round(float(h["lon"]), 6)
        n["last_heard"] = now
        self.nodes[pk] = n
        cols = ("pubkey", "name", "type", "first_heard", "last_heard", "snr", "rssi", "path_len", "lat", "lon")
        await self.db.execute(
            f"INSERT INTO mesh_nodes({', '.join(cols)}) VALUES({', '.join('?' * len(cols))}) "  # nosec B608
            "ON CONFLICT(pubkey) DO UPDATE SET name=excluded.name, type=excluded.type, last_heard=excluded.last_heard, "
            "snr=excluded.snr, rssi=excluded.rssi, path_len=excluded.path_len, lat=excluded.lat, lon=excluded.lon",
            [n.get(k) for k in cols],
        )
        signal = h.get("snr") is not None or h.get("rssi") is not None
        last, had_signal = self._heard_logged.get(pk, (0.0, False))
        if now - last >= self.HEARD_LOG_GAP or (signal and not had_signal):
            self._heard_logged[pk] = (now, signal)
            snr, rssi = h.get("snr"), h.get("rssi")
            await self.db.conn.execute(
                "INSERT INTO mesh_heard(pubkey, ts, kind, snr, rssi, hops) VALUES(?, ?, ?, ?, ?, ?)",
                (pk, now, str(h.get("kind") or "answer")[:8], snr, rssi, h.get("path_len")),
            )
            await self.db.conn.execute(  # the charts read these: at most 24 rows a day per node, however busy
                "INSERT INTO mesh_heard_hourly(pubkey, hour, n, snr_sum, snr_n, rssi_sum, rssi_n) "
                "VALUES(?, ?, 1, ?, ?, ?, ?) ON CONFLICT(pubkey, hour) DO UPDATE SET n=n+1, "
                "snr_sum=snr_sum+excluded.snr_sum, snr_n=snr_n+excluded.snr_n, "
                "rssi_sum=rssi_sum+excluded.rssi_sum, rssi_n=rssi_n+excluded.rssi_n",
                (pk, int(now // 3600 * 3600), snr or 0, int(snr is not None), rssi or 0, int(rssi is not None)),
            )
            await self.db.conn.commit()

    async def mesh_budget_left(self) -> int:
        """Messages and radio actions still allowed over the mesh this hour."""
        s = await self.db.settings()
        n, _ = await self._mesh_sent_last_hour()
        return max(0, int(s.get("mesh_budget_per_hour") or 10) - n)

    async def radio_transmit(self, what: str, who: str, run: Callable[[], Awaitable[tuple[Any, str]]]):
        """A radio action that transmits (T-308): advert, path discovery or trace. Refused when the hourly mesh budget
        is used up; otherwise run, counted against the budget whether or not an answer came (the airtime was spent),
        and written to the event log. Returns (the action's result or None, why)."""
        if await self.mesh_budget_left() <= 0:
            return None, "budget"
        res, why = await run()
        await self._log_tx("radio", {}, what[:60], "sent" if res is not None else f"failed: {why}"[:60])
        await self.db.log("admin", f"{who}: {what}: {'done' if res is not None else why}")
        return res, why

    async def ask_neighbours(self, pubkey: str, who: str) -> tuple[bool, str]:
        """Ask a repeater for its neighbour list (T-307): one request over the mesh, so it counts against the hourly
        budget. Logs in first with the password of a repeater health monitor for it, when there is one."""
        if await self.mesh_budget_left() <= 0:
            return False, "budget"
        password = ""
        contact = self.radio.contact_by_prefix(pubkey) or {}
        name = (self.nodes.get(pubkey) or {}).get("name") or contact.get("adv_name") or pubkey[:12]
        for m in await self.db.all("SELECT config FROM monitors WHERE type='mesh_repeater'"):
            cfg = loads(m["config"])
            node = str(cfg.get("node") or "").strip().lower()
            if node and (pubkey.startswith(node) or node == name.lower()) and cfg.get("password"):
                try:
                    password = self.db.vault.open(cfg["password"])
                except VaultError:
                    pass
                break
        if password and pubkey[:12] not in self.radio.room_logins:
            ok, why = await self.radio.login(pubkey, password)
            if not ok:
                return False, f"login: {why}"
        res, why = await self.radio.request_neighbours(pubkey)
        await self._log_tx("radio", {}, f"neighbours? {name}"[:60], "answered" if res else "failed: " + why)
        await self.db.log("admin", f"{who} asked {name} for its neighbours: {'answered' if res else why}")
        if res is None:
            return False, why
        asked = time.time()
        await self.db.execute("DELETE FROM mesh_neighbours WHERE pubkey=?", (pubkey,))
        for nb in res["neighbours"]:
            await self.db.conn.execute(
                "INSERT OR REPLACE INTO mesh_neighbours(pubkey, prefix, snr, secs_ago, asked) VALUES(?, ?, ?, ?, ?)",
                (pubkey, nb["prefix"][:64], nb["snr"], nb["secs_ago"], asked),
            )
        await self.db.conn.commit()
        return True, str(res["total"])

    # --- housekeeping --------------------------------------------------------
    async def _housekeeping(self) -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                s = await self.db.settings()
                await self.db.prune(int(s["retention_days"]), int(s["raw_retention_days"]))
                await self.radio.refresh()
                await backup.scheduled(self.db)  # the copy runs in a thread; checks carry on
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("housekeeping")

    # --- dashboard data ------------------------------------------------------
    async def uptime(self, seconds: float, monitor_id: int | None = None) -> dict[int, tuple[float | None, int | None]]:
        """Uptime % and average response ms per monitor over roughly the last `seconds`, from the hourly summaries.

        Whole hours are counted, so "24 h" covers the current hour and the 24 before it.
        """
        since = int((time.time() - seconds) // 3600) * 3600
        ids = "?" if monitor_id is not None else "SELECT id FROM monitors"
        rows = await self.db.all(
            "SELECT monitor_id, SUM(ok) ok, SUM(checks) n, SUM(ms_sum) ms_sum, SUM(ms_n) ms_n FROM results_hourly "
            f"WHERE monitor_id IN ({ids}) AND hour >= ? GROUP BY monitor_id",  # nosec B608  # fixed text
            (monitor_id, since) if monitor_id is not None else (since,),
        )
        return {
            r["monitor_id"]: (
                round(r["ok"] * 100 / r["n"], 2) if r["n"] else None,
                round(r["ms_sum"] / r["ms_n"]) if r["ms_n"] else None,
            )
            for r in rows
        }

    async def dashboard(self) -> list[dict]:
        # One query for every monitor and its last 30 results (newest first, read through the (monitor_id, ts)
        # index), instead of one query per monitor, which queued behind the checks' writes with many monitors.
        mons = await self.db.all(
            "SELECT m.*, s.status, s.since, s.last_check, s.last_ms, s.last_msg, "
            "(SELECT group_concat(ok, '') FROM "
            "(SELECT ok FROM results WHERE monitor_id=m.id ORDER BY ts DESC, id DESC LIMIT 30)) recent "
            "FROM monitors m LEFT JOIN monitor_state s ON s.monitor_id=m.id "
            "ORDER BY m.position, m.criticality='critical' DESC, m.name COLLATE NOCASE"
        )
        stats = await self.uptime(86400)
        for m in mons:
            m["uptime24"], m["avg_ms"] = stats.get(m["id"], (None, None))
            m["bars"] = [int(c) for c in reversed(m.pop("recent") or "")]  # oldest first
            m["status"] = m["status"] or ("paused" if m["paused"] else "pending")
            m["config"] = json.loads(m["config"])
            m["maintenance"] = self.maintenance_for(m)
        return mons
