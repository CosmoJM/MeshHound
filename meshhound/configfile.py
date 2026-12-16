"""Config as code (T-314): monitors, alert targets and a few settings defined in meshhound.yaml, applied at start.

The file has the shape of the config export (Settings > Download, `meshhound export`), so an export is a starting
point. It is applied in three steps: the whole file is checked (`validate`, no database), then every row to write is
worked out and its secrets sealed (`apply`, reads only), and only then is anything written. A bad file changes nothing.

Monitors and targets are matched by name: a name is what people see and edit, and ids differ from one install to the
next. Rows the file made are marked `managed` and are read-only in the web app (pause/resume and "check now" still
work). Rows the file made that it no longer lists are removed; rows made in the web app are left alone unless the file
says `managed: exclusive`, which makes it the whole list. The radio, users, MQTT and the webhook token stay out of it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

import yaml

from . import configio
from .core import CRIT_ORDER
from .db import DB, loads
from .i18n import N_
from .monitors import TYPES, clean_config
from .tz import valid_zone

log = logging.getLogger("meshhound.config")
FILE_NAME = "meshhound.yaml"
NOTE = N_("Set in meshhound.yaml: change it there.")
# settings the file may set: (kind, low, high). Others in an export (radio, MQTT, ...) are ignored with a warning.
FILE_SETTINGS = {
    "instance_name": ("text", 1, 60),
    "mesh_prefix": ("text", 0, 12),
    "batch_seconds": ("int", 0, 600),
    "mesh_budget_per_hour": ("int", 1, 60),
    "mesh_max_bytes": ("int", 40, 150),
    "outbox_max_tries": ("int", 1, 20),
    "mesh_expire_hours": ("int", 1, 72),
    "dm_attempts": ("int", 1, 5),
    "retention_days": ("int", 1, 3650),
    "raw_retention_days": ("int", 1, 3650),
    "quiet_hours": ("quiet", 0, 0),
    "time_zone": ("zone", 0, 0),
    "outage_summary": ("bool", 0, 0),
}
MONITOR_KEYS = {"id", "name", "type", "config", "interval", "retries", "timeout", "criticality", "tags", "paused",
                "depends_on", "position"}  # fmt: skip
TOP_KEYS = {"managed", "settings", "monitors", "targets", "meshhound", "exported", "includes_secrets"}  # + export's
TARGET_KEYS = {"id", "name", "kind", "config", "enabled", "min_criticality", "mode"}
TARGET_FIELDS = {
    "mesh_channel": {"channel_idx", "send_up", "text_tpl"},
    "mesh_dm": {"contact", "send_up", "text_tpl"},
    "apprise": {"url", "send_up", "title_tpl", "body_tpl", "digest_every", "digest_at", "digest_day"},
    "webpush": {"send_up", "title_tpl", "body_tpl"},  # sends to every subscribed browser; nothing else to set
}
VAR = re.compile(r"\$(\$?)\{([^}]*)\}")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ConfigError(ValueError):
    """What is wrong with the file, naming the item and the field."""


@dataclass
class Plan:
    exclusive: bool = False
    monitors: list[dict] = field(default_factory=list)
    targets: list[dict] = field(default_factory=list)
    settings: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def default_path(data_dir: str) -> str:
    return os.path.join(data_dir, FILE_NAME)


# --- checking the file (no database) -----------------------------------------------------------------
def substitute(value, where: str, env: Mapping[str, str]):
    """${NAME} in any string becomes that environment variable (only the environment: no shell, no defaults); $${
    writes a literal ${. An unset or malformed variable is an error."""
    if isinstance(value, dict):
        return {k: substitute(v, f"{where}, {k}", env) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, where, env) for v in value]
    if not isinstance(value, str):
        return value

    def one(m: re.Match) -> str:
        if m.group(1):
            return "${" + m.group(2) + "}"
        if not NAME.fullmatch(m.group(2)):
            raise ConfigError(f"{where}: ${{{m.group(2)}}} isn't a variable name")
        if m.group(2) not in env:
            raise ConfigError(f"{where}: ${{{m.group(2)}}} isn't set in the environment")
        return env[m.group(2)]

    return VAR.sub(one, value)


def validate(raw: bytes | str, env: Mapping[str, str] | None = None) -> Plan:
    """The checked file as a Plan, or ConfigError for the first problem found."""
    env = os.environ if env is None else env
    try:
        doc = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise ConfigError(f"not valid YAML{f' (line {mark.line + 1})' if mark else ''}") from None
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise ConfigError("the file must be a mapping with monitors: and targets: lists")
    if unknown := sorted(map(str, doc.keys() - TOP_KEYS)):
        raise ConfigError(f"unknown section {unknown[0]!r} (sections: managed, settings, monitors, targets)")
    managed = doc.get("managed", "merge")
    if managed not in ("merge", "exclusive"):
        raise ConfigError(f"managed: is merge or exclusive, not {managed!r}")
    plan = Plan(exclusive=managed == "exclusive")
    for key in ("monitors", "targets"):
        if not isinstance(doc.get(key) or [], list):
            raise ConfigError(f"{key}: must be a list")
    plan.monitors = [_monitor(m, i, env, plan.warnings) for i, m in enumerate(doc.get("monitors") or [], 1)]
    plan.targets = [_target(t, i, env, plan.warnings) for i, t in enumerate(doc.get("targets") or [], 1)]
    for what, items in (("monitors", plan.monitors), ("alert targets", plan.targets)):
        seen: set[str] = set()
        for it in items:
            if it["name"] in seen:
                raise ConfigError(f"two {what} are called {it['name']!r}; names must be unique")
            seen.add(it["name"])
    ids = {m["id"]: m["name"] for m in plan.monitors if m["id"] is not None}
    names = {m["name"] for m in plan.monitors}
    for m in plan.monitors:
        dep = m["depends_on"]
        if dep is not None:
            dep = ids.get(dep) if isinstance(dep, int) else str(dep)
            if dep not in names:
                raise ConfigError(f"monitor {m['name']!r}, depends_on: no monitor {m['depends_on']!r} in the file")
            if dep == m["name"]:
                raise ConfigError(f"monitor {m['name']!r}, depends_on: a monitor can't depend on itself")
        m["depends_on"] = dep
    settings = doc.get("settings") or {}
    if not isinstance(settings, dict):
        raise ConfigError("settings: must be a mapping")
    if ignored := sorted(k for k in settings if k not in FILE_SETTINGS):
        plan.warnings.append(f"settings ignored (set them in the web app): {', '.join(map(str, ignored))}")
    for k in settings.keys() & FILE_SETTINGS.keys():
        plan.settings[k] = _setting(k, substitute(settings[k], f"setting {k}", env))
    return plan


def _item(item, i: int, what: str, keys: set, env) -> tuple[str, dict, dict]:
    """(label for messages, the item with ${VAR}s filled in, its config)."""
    if not isinstance(item, dict):
        raise ConfigError(f"{what}s item {i} isn't a mapping")
    if not isinstance(item.get("name"), str) or not item["name"].strip():
        raise ConfigError(f"{what}s item {i} has no name")
    label = f"{what} {item['name'].strip()!r}"
    if unknown := sorted(map(str, item.keys() - keys)):
        raise ConfigError(f"{label}: unknown key {unknown[0]!r} (keys: {', '.join(sorted(keys))})")
    item = substitute(item, label, env)
    item["name"] = item["name"].strip()
    if not isinstance(item.get("config") or {}, dict):
        raise ConfigError(f"{label}, config: must be a mapping")
    return label, item, dict(item.get("config") or {})


def _monitor(item, i: int, env, warnings: list[str]) -> dict:
    label, m, raw = _item(item, i, "monitor", MONITOR_KEYS, env)
    mtype = m.get("type")
    if mtype not in TYPES:
        raise ConfigError(f"{label}, type: unknown type {mtype!r} (types: {', '.join(TYPES)})")
    fields = {f.name: f for f in TYPES[mtype]["fields"]}
    if unknown := sorted(map(str, raw.keys() - fields.keys())):
        raise ConfigError(
            f"{label}, config: {mtype} monitors have no field {unknown[0]!r} (fields: {', '.join(fields)})"
        )
    try:
        cfg = clean_config(mtype, raw)
    except ValueError as e:
        raise ConfigError(f"{label}, config: {e}") from None
    for f in fields.values():
        if f.kind == "secret" and f.required and not cfg[f.name]:
            warnings.append(f"{label}: {f.name} is blank; the value saved in MeshHound is kept (an error if none is)")
    try:
        interval, retries, timeout = configio.timing(mtype, m)
    except (TypeError, ValueError):
        raise ConfigError(f"{label}: interval, retries and timeout must be numbers") from None
    if m.get("criticality", "normal") not in CRIT_ORDER:
        raise ConfigError(f"{label}, criticality: pick one of {', '.join(CRIT_ORDER)}")
    tags = m.get("tags") or ""
    tags = tags if isinstance(tags, list) else str(tags).split(",")
    dep = m.get("depends_on")
    if dep is not None and not isinstance(dep, (int, str)):
        raise ConfigError(f"{label}, depends_on: give the name of another monitor in the file")
    return {
        "id": m.get("id"),  # an export's id, only to find depends_on
        "name": m["name"],
        "type": mtype,
        "config": cfg,
        "interval": interval,
        "retries": retries,
        "timeout": timeout,
        "criticality": m.get("criticality", "normal"),
        "tags": ",".join(str(t).strip() for t in tags if str(t).strip()),
        "paused": int(bool(m.get("paused"))),  # only when the monitor is made; then pause/resume belong to the web
        "depends_on": dep,
    }


def _target(item, i: int, env, warnings: list[str]) -> dict:
    label, t, raw = _item(item, i, "alert target", TARGET_KEYS, env)
    kind = t.get("kind")
    if kind not in configio.TARGET_KINDS:
        raise ConfigError(f"{label}, kind: pick one of {', '.join(configio.TARGET_KINDS)}")
    if unknown := sorted(map(str, raw.keys() - TARGET_FIELDS[kind])):
        raise ConfigError(
            f"{label}, config: unknown field {unknown[0]!r} (fields: {', '.join(sorted(TARGET_FIELDS[kind]))})"
        )
    cfg: dict = {}
    if kind == "mesh_channel":
        if not isinstance(raw.get("channel_idx"), int) or raw["channel_idx"] < 0:
            raise ConfigError(f"{label}, channel_idx: the channel slot number (0, 1, 2, ...)")
        cfg["channel_idx"] = raw["channel_idx"]
    elif kind == "mesh_dm":
        if len(str(raw.get("contact") or "").strip()) < 12:
            raise ConfigError(f"{label}, contact: at least 12 characters of the contact's public key")
        cfg["contact"] = str(raw["contact"]).strip().lower()
    elif kind == "apprise":
        cfg["url"] = str(raw.get("url") or "").strip()
        if not cfg["url"]:
            warnings.append(f"{label}: url is blank; the URL saved in MeshHound is kept (an error if none is)")
        every, at, day = raw.get("digest_every", "daily"), str(raw.get("digest_at", "08:00")), raw.get("digest_day", 0)
        if every not in ("daily", "weekly") or not isinstance(day, int) or not 0 <= day <= 6:
            raise ConfigError(f"{label}: digest_every is daily or weekly, digest_day 0 (Monday) to 6")
        try:
            dt.time.fromisoformat(at)
        except ValueError:
            raise ConfigError(f"{label}, digest_at: a time like 08:00") from None
        cfg |= {"digest_every": every, "digest_at": at, "digest_day": day}
    for key in sorted(k for k in TARGET_FIELDS[kind] if k.endswith("_tpl")):
        if not isinstance(raw.get(key) or "", str) or len(raw.get(key) or "") > 1000:
            raise ConfigError(f"{label}, {key}: text of at most 1000 characters")
        if raw.get(key):
            cfg[key] = raw[key]
    cfg["send_up"] = raw.get("send_up", True) is not False
    crit, mode = t.get("min_criticality", "normal"), t.get("mode", "always")
    if crit not in CRIT_ORDER or mode not in configio.TARGET_MODES:
        raise ConfigError(f"{label}: min_criticality is one of {', '.join(CRIT_ORDER)}; mode one of "
                          f"{', '.join(configio.TARGET_MODES)}")  # fmt: skip
    if mode == "digest" and kind != "apprise":
        raise ConfigError(f"{label}, mode: digests go to Apprise targets only")
    return {"name": t["name"], "kind": kind, "config": cfg, "enabled": int(t.get("enabled", True) not in (False, 0)),
            "min_criticality": crit, "mode": mode}  # fmt: skip


def _setting(key: str, v):
    kind, low, high = FILE_SETTINGS[key]
    if kind == "int":
        if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
            raise ConfigError(f"setting {key}: a whole number from {low} to {high}")
    elif kind == "bool":
        if not isinstance(v, bool):
            raise ConfigError(f"setting {key}: true or false")
    elif not isinstance(v, str):
        raise ConfigError(f"setting {key}: text")
    elif kind == "text" and not low <= len(v.strip()) <= high:
        raise ConfigError(f"setting {key}: {low} to {high} characters")
    elif kind == "zone" and v and not valid_zone(v):
        raise ConfigError(f"setting time_zone: unknown time zone {v!r} (a name like America/New_York)")
    elif kind == "quiet" and v:
        try:
            a, b = v.split("-", 1)
            dt.time.fromisoformat(a.strip()), dt.time.fromisoformat(b.strip())
        except ValueError:
            raise ConfigError("setting quiet_hours: like 22:00-07:00") from None
    return v.strip() if isinstance(v, str) else v


# --- applying it -----------------------------------------------------------------------------------
def _seal(db: DB, plain: str, old: str) -> str:
    """The sealed value; the saved one when the file leaves it blank or it already holds this value, so applying an
    unchanged file writes nothing."""
    if not plain or (old and configio.open_or_blank(db, old) == plain):
        return old
    return db.vault.seal(plain)


def _pick(rows: list[dict]) -> dict[str, dict]:
    """Each name's row: the one the file already manages, else the oldest (a row made in the web app is adopted)."""
    out: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: (not r["managed"], r["id"])):
        out.setdefault(r["name"], r)
    return out


async def apply(db: DB, plan: Plan) -> list[int]:
    """Make the database match the plan. Returns the ids of monitors added, changed or removed, to reload."""
    mrows = await db.all("SELECT * FROM monitors ORDER BY id")
    trows = await db.all("SELECT * FROM targets WHERE owner IS NULL ORDER BY id")  # personal targets aren't ours
    mby, tby = _pick(mrows), _pick(trows)
    mons, targets = [], []
    for m in plan.monitors:  # first everything that can still fail: no write before the plan is whole
        old = mby.get(m["name"])
        old_cfg = loads(old["config"]) if old and old["type"] == m["type"] else {}
        cfg = dict(m["config"])
        for f in TYPES[m["type"]]["fields"]:
            if f.kind == "secret":
                cfg[f.name] = _seal(db, cfg[f.name], old_cfg.get(f.name, ""))
                if f.required and not cfg[f.name]:
                    raise ConfigError(f"monitor {m['name']!r}, {f.name}: blank; put it in the file or use ${{VAR}}")
        mons.append((m, old, cfg))
    for t in plan.targets:
        old = tby.get(t["name"])
        cfg = dict(t["config"])
        if t["kind"] == "apprise":
            saved = loads(old["config"]).get("url", "") if old and old["kind"] == "apprise" else ""
            cfg["url"] = _seal(db, cfg["url"], saved)
            if not cfg["url"]:
                raise ConfigError(f"alert target {t['name']!r}, url: blank; put it in the file or use ${{VAR}}")
        targets.append((t, old, cfg))
    changed: list[int] = []  # monitors to reload
    writes = 0
    for m, old, cfg in mons:
        values = (m["name"], m["type"], json.dumps(cfg), m["interval"], m["retries"], m["timeout"], m["criticality"],
                  m["tags"])  # fmt: skip
        if old is None:
            m["row"] = await configio.insert_monitor(db, *values[:2], cfg, *values[3:])
            await db.execute("UPDATE monitors SET managed=1, paused=? WHERE id=?", (m["paused"], m["row"]))
            changed.append(m["row"])
            continue
        m["row"] = old["id"]
        was = (old["name"], old["type"], json.dumps(loads(old["config"])), old["interval"], old["retries"],
               old["timeout"], old["criticality"], old["tags"])  # fmt: skip
        if was != values or not old["managed"]:
            token = old["push_token"] or (secrets.token_urlsafe(16) if m["type"] == "push" else None)
            await db.execute(
                "UPDATE monitors SET name=?, type=?, config=?, interval=?, retries=?, timeout=?, criticality=?, tags=?, "
                "push_token=?, managed=1 WHERE id=?",
                (*values, token, old["id"]),
            )
            writes += 1
            changed += [old["id"]] if was != values else []
    rows = {m["name"]: m["row"] for m, _, _ in mons}
    for m, old, _ in mons:
        if (old["depends_on"] if old else None) != (dep := rows.get(m["depends_on"])):
            await db.execute("UPDATE monitors SET depends_on=? WHERE id=?", (dep, m["row"]))
            changed.append(m["row"])
    for r in mrows:
        if r["id"] not in rows.values() and (r["managed"] or plan.exclusive):
            await db.execute("DELETE FROM monitors WHERE id=?", (r["id"],))
            changed.append(r["id"])
    kept = set()
    for t, old, cfg in targets:
        values = (t["name"], t["kind"], json.dumps(cfg), t["enabled"], t["min_criticality"], t["mode"])
        if old is None:
            await db.execute(
                "INSERT INTO targets(name, kind, config, enabled, min_criticality, mode, managed, created) "
                "VALUES(?,?,?,?,?,?,1,?)",
                (*values, time.time()),
            )
            writes += 1
            continue
        kept.add(old["id"])
        if (old["name"], old["kind"], old["config"], old["enabled"], old["min_criticality"], old["mode"],
                old["managed"]) != (*values, 1):  # fmt: skip
            await db.execute(
                "UPDATE targets SET name=?, kind=?, config=?, enabled=?, min_criticality=?, mode=?, managed=1 WHERE id=?",
                (*values, old["id"]),
            )
            writes += 1
    for r in trows:
        if r["id"] not in kept and (r["managed"] or plan.exclusive):
            await db.execute("DELETE FROM targets WHERE id=?", (r["id"],))
            writes += 1
    for k, v in plan.settings.items():
        if await db.get_setting(k) != v:
            await db.set_setting(k, v)
            writes += 1
    if changed or writes:
        await db.log("config", f"{FILE_NAME} applied: {len(plan.monitors)} monitor(s), {len(plan.targets)} target(s)")
    return list(dict.fromkeys(changed))


def read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read(5_000_000)


async def apply_file(db: DB, path: str, explicit: bool) -> list[int]:
    """Apply the file at start or on reload; never raises. A bad file is logged and changes nothing; with no file
    (and none asked for) the rows it made become ordinary rows again. Returns the monitor ids to reload."""
    try:
        if not await asyncio.to_thread(os.path.exists, path):
            if explicit:
                raise ConfigError("the file isn't there")
            n = await db.one("SELECT (SELECT COUNT(*) FROM monitors WHERE managed=1) + "
                             "(SELECT COUNT(*) FROM targets WHERE managed=1) AS n")  # fmt: skip
            if n["n"]:
                await db.execute("UPDATE monitors SET managed=0 WHERE managed=1")
                await db.execute("UPDATE targets SET managed=0 WHERE managed=1")
                await db.log("config", f"{FILE_NAME} is gone: what it set can be edited in the web app again")
            return []
        plan = validate(await asyncio.to_thread(read, path))
        for w in plan.warnings:
            log.warning("%s: %s", path, w)
        return await apply(db, plan)
    except (ConfigError, OSError) as e:
        msg = f"{path}: {e}. Nothing in it was applied; MeshHound keeps its previous config."
    except Exception as e:  # never stop MeshHound from starting
        log.exception("applying %s", path)
        msg = f"{path}: couldn't finish applying it ({type(e).__name__}); see the log."
    log.error(msg)
    await db.log("config", msg, "error")
    return []
