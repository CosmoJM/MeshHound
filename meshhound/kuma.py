"""Import monitors from an Uptime Kuma backup (Settings → Backup → Export, JSON).

Kuma's JSON export (v1.x) has a top-level "monitorList"; newer versions may wrap it. Unsupported monitor types are
reported, not guessed. Notifications are not imported (Kuma stores them per service; re-add them as Apprise URLs).
"""

from __future__ import annotations

import json
import secrets
import time

from .db import DB
from .monitors import clean_config


def _monitors(data) -> list[dict]:
    if isinstance(data, dict):
        for key in ("monitorList", "monitors"):
            v = data.get(key)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                return list(v.values())
    if isinstance(data, list):
        return data
    raise ValueError("No monitor list found. Use Uptime Kuma → Settings → Backup → Export (JSON).")


def convert(km: dict) -> tuple[dict | None, str]:
    """Kuma monitor → MeshHound monitor dict, or (None, reason)."""
    t = km.get("type")
    name = str(km.get("name") or "").strip()[:80] or "Imported"
    cfg: dict
    if t in ("http", "keyword", "json-query"):
        if t == "json-query":
            return None, "JSON-query monitors aren't supported yet"
        codes = km.get("accepted_statuscodes") or ["200-299"]
        if isinstance(codes, str):
            try:
                codes = json.loads(codes)
            except ValueError:
                codes = [codes]
        if not isinstance(codes, list):
            codes = [codes]
        cfg = {
            "url": km.get("url") or "",
            "method": (km.get("method") or "GET").upper()
            if (km.get("method") or "GET").upper() in ("GET", "HEAD")
            else "GET",
            "status_codes": ",".join(str(c) for c in codes),
            "keyword": (km.get("keyword") or "") if t == "keyword" else "",
            "keyword_invert": bool(km.get("invertKeyword")) if t == "keyword" else False,
            "ignore_tls": bool(km.get("ignoreTls")),
            "tls_expiry_days": 14 if km.get("expiryNotification") else 0,
        }
        mtype = "http"
    elif t == "port":
        cfg, mtype = {"host": km.get("hostname") or "", "port": int(km.get("port") or 0)}, "tcp"
    elif t == "ping":
        cfg, mtype = {"host": km.get("hostname") or ""}, "ping"
    elif t == "dns":
        server = km.get("dns_resolve_server") or ""
        cfg, mtype = (
            {
                "hostname": km.get("hostname") or "",
                "record": km.get("dns_resolve_type") or "A",
                "server": server,
                "expect": "",
            },
            "dns",
        )
    elif t == "push":
        cfg, mtype = {"grace": ""}, "push"
    else:
        return None, f"type '{t}' isn't supported yet"
    # the same checks and bounds as the monitor form
    interval = max(20, min(86400, int(km.get("interval") or 60)))
    return {
        "name": name,
        "type": mtype,
        "config": clean_config(mtype, cfg),
        "interval": interval,
        "retries": max(0, min(20, int(km.get("maxretries") or 0))),
        "timeout": max(1.0, min(120.0, float(km.get("timeout") or min(48, interval * 0.8)))),
        "paused": 0 if km.get("active", True) in (True, 1, "1") else 1,
        "tags": ",".join(
            sorted({(tg.get("name") or "") for tg in km.get("tags") or [] if isinstance(tg, dict)} - {""})
        ),
    }, ""


async def import_backup(db: DB, raw: bytes | str) -> dict:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as e:
        raise ValueError("That file isn't JSON. Use Uptime Kuma → Settings → Backup → Export.") from e
    added, skipped = [], []
    existing = {r["name"] for r in await db.all("SELECT name FROM monitors")}
    for km in _monitors(data):
        if not isinstance(km, dict):
            continue
        if km.get("type") == "group":
            continue
        try:
            m, why = convert(km)
        except ValueError as e:  # the monitor form's own checks, e.g. "Host or IP is required"
            m, why = None, str(e)[:200]
        except (TypeError, AttributeError, OverflowError) as e:  # a field of the wrong kind
            m, why = None, f"can't read it ({e})"[:200]
        if m is None:
            skipped.append(f"{km.get('name', '?')}: {why}")
            continue
        if m["name"] in existing:
            skipped.append(f"{m['name']}: a monitor with that name already exists")
            continue
        await db.execute(
            "INSERT INTO monitors(name, type, config, interval, retries, timeout, criticality, tags, paused, "
            "push_token, created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                m["name"],
                m["type"],
                json.dumps(m["config"]),
                m["interval"],
                m["retries"],
                m["timeout"],
                "normal",
                m["tags"],
                m["paused"],
                secrets.token_urlsafe(16) if m["type"] == "push" else None,
                time.time(),
            ),
        )
        existing.add(m["name"])
        added.append(m["name"])
    return {"added": added, "skipped": skipped}
