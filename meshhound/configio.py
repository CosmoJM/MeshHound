"""Config export/import (the YAML file from Settings) and saving a monitor, shared by the web app and the command line.

Nothing here touches the running Hub: callers reload what they changed (the web app directly, the command line
through the local reload endpoint, see meshhound/cli.py).
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

import yaml

from . import __version__
from .core import CRIT_ORDER
from .db import DB, DEFAULT_SETTINGS, loads
from .i18n import N_
from .monitors import TYPES, secret_fields
from .vault import VaultError

TARGET_KINDS = {  # N_: the pages translate these; stored names and log lines keep the English
    "mesh_channel": N_("MeshCore channel"),
    "mesh_dm": N_("MeshCore direct message"),
    "apprise": N_("Regular notification (Apprise URL)"),
    "webpush": N_("Browser push (subscribed browsers)"),
}
TARGET_MODES = {
    "always": N_("Always"),
    "outage_only": N_("Only while the internet is down"),
    "digest": N_("Collect into a daily or weekly digest (Apprise only)"),
}
IMPORT_NOTE = N_("Radio settings are not imported; set them on the Radio page.")


def open_or_blank(db: DB, value: str) -> str:
    try:
        return db.vault.open(value)
    except VaultError:
        return ""


def seal_secrets(db: DB, mtype: str, cfg: dict, old: dict | None) -> None:
    """Seal each secret setting in place; a blank field keeps the value already saved on this monitor."""
    keep = old if old and old.get("type") == mtype else None
    old_cfg = loads(keep["config"]) if keep else {}
    for f in TYPES[mtype]["fields"]:
        if f.kind != "secret":
            continue
        if cfg.get(f.name):
            cfg[f.name] = db.vault.seal(cfg[f.name])
        else:
            cfg[f.name] = old_cfg.get(f.name, "")
        if f.required and not cfg[f.name]:
            raise ValueError(f"{f.label} is required")


def timing(mtype: str, f: dict) -> tuple[int, int, float]:
    """(interval, retries, timeout) from form values, kept within the type's limits. ValueError if not numbers."""
    spec = TYPES[mtype]
    interval = max(spec.get("min_interval", 20), min(86400, int(f.get("interval") or 60)))
    retries = max(0, min(20, int(f.get("retries") or 0)))
    timeout = max(float(spec.get("min_timeout", 1)), min(120.0, float(f.get("timeout") or 10)))
    return interval, retries, timeout


def criticality(value: Any) -> str:
    return value if value in CRIT_ORDER else "normal"


async def insert_monitor(
    db: DB, name, mtype, cfg, interval=60, retries=0, timeout=10.0, crit="normal", tags="", dep=None
) -> int:
    return await db.execute(
        "INSERT INTO monitors(name, type, config, interval, retries, timeout, criticality, tags, depends_on, "
        "push_token, created, position) VALUES(?,?,?,?,?,?,?,?,?,?,?,"
        "(SELECT COALESCE(NULLIF(MAX(position), 0) + 1, 0) FROM monitors))",  # last, once arranged
        (
            name,
            mtype,
            json.dumps(cfg),
            interval,
            retries,
            timeout,
            crit,
            tags,
            dep,
            secrets.token_urlsafe(16) if mtype == "push" else None,
            time.time(),
        ),
    )


# --- the config file --------------------------------------------------------------------------------
async def export_config(db: DB, with_secrets: bool) -> dict:
    s = await db.settings()
    s.pop("webhook_token", None)
    s.pop("room_passwords", None)  # sealed with this install's key; useless anywhere else
    s.pop("setup_step", None)  # this install's own progress
    s.pop("push_vapid", None)  # browsers subscribed to this install's key, not a copy's
    s.pop("instance_id", None)  # names this install to Home Assistant; a copy must not reuse it
    if isinstance(s.get("mqtt"), dict):
        pw = s["mqtt"].get("password") or ""
        s["mqtt"] = s["mqtt"] | {"password": open_or_blank(db, pw) if with_secrets else ""}
    if isinstance(s.get("radio"), dict):
        radio = {k: v for k, v in s["radio"].items() if k != "pin"}
        if with_secrets and s["radio"].get("pin"):
            radio["pin"] = open_or_blank(db, s["radio"]["pin"])
        s["radio"] = radio
    mons = await db.all(
        "SELECT id, name, type, config, interval, retries, timeout, criticality, tags, paused, "
        "depends_on, position FROM monitors ORDER BY id"
    )
    for m in mons:
        m["config"] = loads(m["config"])
        for name in secret_fields(m["type"]):
            if name in m["config"]:
                m["config"][name] = open_or_blank(db, m["config"][name]) if with_secrets else ""
    targets = await db.all(
        "SELECT id, name, kind, config, enabled, min_criticality, mode FROM targets WHERE owner IS NULL ORDER BY id"
    )
    for t in targets:
        t["config"] = loads(t["config"])
        if "url" in t["config"]:
            t["config"]["url"] = open_or_blank(db, t["config"]["url"]) if with_secrets else ""
    return {
        "meshhound": __version__,
        "exported": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "includes_secrets": with_secrets,
        "settings": s,
        "monitors": mons,
        "targets": targets,
    }


def dump(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def parse(raw: bytes | str) -> dict:
    """The export as a dict, or ValueError when it isn't one."""
    try:
        doc = yaml.safe_load(raw)
    except Exception:
        doc = None
    if not isinstance(doc, dict) or "monitors" not in doc:
        raise ValueError("That isn't a MeshHound config export.")
    return doc


# settings an import never changes: security switches and who may command MeshHound are set by hand, in the app
IMPORT_SKIPS = {"radio", "webhook_token", "setup_step", "instance_id", "device_secret"}


async def import_config(db: DB, doc: dict, skipped: list[str] | None = None) -> list[int]:
    """Add the file's monitors (skipping names already here) and targets (skipping ones already here), and apply its
    settings, each checked as the app and meshhound.yaml check them. Returns the new monitor ids, for the caller to
    start; settings left out are added to `skipped`. KeyError/TypeError/ValueError/AttributeError on a damaged file."""
    from .configfile import FILE_SETTINGS, TARGET_FIELDS, _setting
    from .monitors import clean_config

    skipped = [] if skipped is None else skipped
    existing = {r["name"] for r in await db.all("SELECT name FROM monitors")}
    idmap = {}
    for m in doc.get("monitors") or []:
        if m.get("type") not in TYPES or m.get("name") in existing:
            continue
        raw = dict(m.get("config") or {})
        cfg = clean_config(m["type"], raw)  # the same checks as the form: unknown keys dropped, values typed
        for name in secret_fields(m["type"]):
            cfg[name] = db.vault.seal(str(raw[name])) if raw.get(name) else ""
        interval, retries, timeout = timing(m["type"], m)
        new_id = await db.execute(
            "INSERT INTO monitors(name, type, config, interval, retries, timeout, criticality, tags, paused, "
            "push_token, created, position) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                m["name"],
                m["type"],
                json.dumps(cfg),
                interval,
                retries,
                timeout,
                criticality(m.get("criticality")),
                str(m.get("tags") or "")[:200],
                int(bool(m.get("paused"))),
                secrets.token_urlsafe(16) if m["type"] == "push" else None,
                time.time(),
                int(m["position"]) if str(m.get("position", "")).isdigit() else 0,  # the Status page order
            ),
        )
        idmap[m.get("id")] = (new_id, m.get("depends_on"))
    for new_id, old_dep in idmap.values():
        if old_dep in idmap:
            await db.execute("UPDATE monitors SET depends_on=? WHERE id=?", (idmap[old_dep][0], new_id))
    tmap: dict[Any, int] = {}  # exported target id -> new id, for the on-call list
    have = {
        (r["name"], r["kind"]): r["id"] for r in await db.all("SELECT id, name, kind FROM targets WHERE owner IS NULL")
    }
    for t in doc.get("targets") or []:
        if t.get("kind") in TARGET_KINDS and (t.get("name") or t["kind"], t["kind"]) in have:
            tmap[t.get("id")] = have[(t.get("name") or t["kind"], t["kind"])]  # imported before: not added again
        elif t.get("kind") in TARGET_KINDS:
            cfg = {k: v for k, v in dict(t.get("config") or {}).items() if k in TARGET_FIELDS.get(t["kind"], ())}
            enabled = int(t.get("enabled", 1))
            if t["kind"] == "apprise":
                cfg["url"] = db.vault.seal(str(cfg.get("url") or ""))
                enabled = enabled if cfg["url"] else 0  # exported without secrets: add the URL, then turn it on
            tmap[t.get("id")] = await db.execute(
                "INSERT INTO targets(name, kind, config, enabled, min_criticality, mode, created) VALUES(?,?,?,?,?,?,?)",
                (
                    t.get("name") or t["kind"],
                    t["kind"],
                    json.dumps(cfg),
                    enabled,
                    criticality(t.get("min_criticality")),
                    t.get("mode") if t.get("mode") in TARGET_MODES else "always",
                    time.time(),
                ),
            )
    for k, v in (doc.get("settings") or {}).items():
        if k in FILE_SETTINGS:
            await db.set_setting(k, _setting(k, v))  # ConfigError (a ValueError) names the setting and its range
        elif k == "escalation_targets" and isinstance(v, list):
            await db.set_setting(k, [tmap[i] for i in v if i in tmap])  # targets have new ids here
        elif k == "mqtt" and isinstance(v, dict):
            old = await db.get_setting("mqtt") or {}
            pw = db.vault.seal(str(v["password"])) if v.get("password") else old.get("password", "")  # kept if blank
            known = {
                x: v[x]
                for x in DEFAULT_SETTINGS["mqtt"]
                if x in v and isinstance(v[x], type(DEFAULT_SETTINGS["mqtt"][x]))
            }
            await db.set_setting(k, DEFAULT_SETTINGS["mqtt"] | old | known | {"password": pw})
        elif k not in IMPORT_SKIPS:
            skipped.append(k)  # security switches and anything else: set by hand in the app
    return [new_id for new_id, _ in idmap.values()]
