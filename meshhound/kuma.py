"""Import monitors from an Uptime Kuma backup (Settings → Backup → Export, JSON).

Kuma's JSON export (v1.x) has a top-level "monitorList"; newer versions may wrap it. Unsupported monitor types are
reported, not guessed. Common notification providers become Apprise alert targets (see kuma_notify); Kuma's per-monitor
notification links are ignored, as MeshHound's targets apply to every monitor.
"""

from __future__ import annotations

import json
import secrets
import time

from .db import DB
from .kuma_notify import Unmapped, notifications, to_apprise
from .monitors import clean_config, secret_fields
from .monitors.web import METHODS, OPERATORS
from .vault import VaultError

# Kuma's smtpSecurity -> MeshHound's TLS mode. Kuma has no TLS-certificate or domain-expiry monitor types to import,
# and no Home Assistant (only through an HTTP or JSON query monitor, which import as those) or NUT UPS types.
# MQTT over WebSocket and SNMPv3 monitors are skipped with a reason.
SMTP_SECURITY = {"secure": "implicit", "starttls": "starttls", "nostarttls": "none"}
# Kuma's ipFamily (HTTP monitors in 2.x; null = auto-select) -> MeshHound's address family
IP_FAMILY = {"ipv4": "IPv4 only", "ipv6": "IPv6 only"}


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


def _docker_hosts(data) -> dict:
    """Kuma keeps Docker hosts in their own table: id -> {dockerDaemon, dockerType}, when the backup lists them."""
    found = {}
    for key in ("dockerHostList", "dockerHosts", "docker_host", "dockerHost"):
        v = data.get(key) if isinstance(data, dict) else None
        for h in v.values() if isinstance(v, dict) else v if isinstance(v, list) else ():
            if isinstance(h, dict) and h.get("id") is not None:
                found[str(h["id"])] = h
    return found


def _docker_daemon(km: dict, hosts: dict) -> str | None:
    """The socket path or http:// URL of a Kuma docker monitor's host, or None when the backup doesn't say."""
    h = km.get("docker_host")
    h = h if isinstance(h, dict) else hosts.get(str(h)) if h is not None else None
    daemon = _text((h or {}).get("dockerDaemon") or (h or {}).get("docker_daemon")).strip()
    if not daemon:
        return None
    return "http://" + daemon[6:] if daemon.startswith("tcp://") else daemon  # Kuma reads tcp:// as http:// too


def convert(km: dict, docker_hosts: dict | None = None) -> tuple[dict | None, str]:
    """Kuma monitor → MeshHound monitor dict, or (None, reason). A monitor that imported with a guess has a "note"."""
    note = ""
    t = km.get("type")
    name = str(km.get("name") or "").strip()[:80] or "Imported"
    cfg: dict
    if t in ("http", "keyword", "json-query"):
        codes = km.get("accepted_statuscodes") or ["200-299"]
        if isinstance(codes, str):
            try:
                codes = json.loads(codes)
            except ValueError:
                codes = [codes]
        if not isinstance(codes, list):
            codes = [codes]
        method = _text(km.get("method")).upper()
        cfg = {
            "url": km.get("url") or "",
            "method": method if method in METHODS else "GET",
            "status_codes": ",".join(str(c) for c in codes),
            "keyword": (km.get("keyword") or "") if t == "keyword" else "",
            "keyword_invert": bool(km.get("invertKeyword")) if t == "keyword" else False,
            "ignore_tls": bool(km.get("ignoreTls")),
            "tls_expiry_days": 14 if km.get("expiryNotification") else 0,
            "body": _text(km.get("body")),
            "body_encoding": "JSON" if _text(km.get("httpBodyEncoding")).lower() in ("", "json") else "raw",
        }
        try:
            cfg["headers"] = _headers(km.get("headers"))
        except (ValueError, RecursionError):
            return None, "its request headers aren't a JSON object"
        how = _text(km.get("authMethod")).lower()
        if how == "basic" or (not how and km.get("basic_auth_user")):
            cfg |= {"auth": "basic", "auth_user": _text(km.get("basic_auth_user"))}
            cfg["auth_password"] = _text(km.get("basic_auth_pass"))
        elif how not in ("", "none", "null"):
            return None, f"{how[:20]} authentication isn't supported"
        mtype = "http"
        if t == "json-query":
            op = _text(km.get("jsonPathOperator")) or "=="
            if op not in OPERATORS:
                return None, f"JSON query condition '{op[:10]}' isn't supported"
            cfg |= {"json_path": _text(km.get("jsonPath")), "operator": op, "expected": _text(km.get("expectedValue"))}
            mtype = "json_query"
    elif t == "port":
        cfg, mtype = {"host": km.get("hostname") or "", "port": int(km.get("port") or 0)}, "tcp"
    elif t == "ping":
        cfg, mtype = {"host": km.get("hostname") or ""}, "ping"
    elif t == "dns":  # Kuma asks its resolver servers on the monitor's port
        port = int(km.get("port") or 53)
        server = ", ".join(
            s if port == 53 else f"[{s}]:{port}" if ":" in s else f"{s}:{port}"
            for s in (x.strip() for x in _text(km.get("dns_resolve_server")).split(","))
            if s
        )
        cfg, mtype = (
            {
                "hostname": km.get("hostname") or "",
                "record": km.get("dns_resolve_type") or "A",
                "server": server,
                "expect": "",
            },
            "dns",
        )
    elif t == "smtp":  # Kuma 2.x: connects and greets (nodemailer's verify); MeshHound reads the greeting
        mode = SMTP_SECURITY.get(_text(km.get("smtpSecurity")))
        if mode is None:
            return None, "its SMTP security setting isn't one MeshHound knows"
        cfg, mtype = (
            {"host": km.get("hostname") or "", "port": int(km.get("port") or 25), "protocol": "smtp", "tls": mode},
            "mail",
        )
    elif t == "push":
        cfg, mtype = {"grace": ""}, "push"
    elif t == "docker":  # Kuma's up rule matches "require healthy": running, and healthy if it has a health check
        daemon = _docker_daemon(km, docker_hosts or {})
        if daemon is None:
            note = "its Docker host isn't in the backup, so it uses /var/run/docker.sock; check it"
        cfg = {"container": _text(km.get("docker_container")), "docker_host": daemon or "", "require_healthy": True}
        mtype = "docker"
    elif t == "mqtt":
        found = _mqtt(km)
        if isinstance(found, str):
            return None, found
        cfg, mtype = found, "mqtt"
    elif t == "snmp":
        version = {"1": "v1", "2c": "v2c"}.get(_text(km.get("snmpVersion")) or "2c")
        if version is None:
            return None, "SNMPv3 isn't supported (only v1 and v2c)"
        op = _text(km.get("jsonPathOperator")) or "=="
        if op not in OPERATORS:
            return None, f"SNMP condition '{op[:10]}' isn't supported"
        # Kuma's form keeps the community string in the radiusPassword column
        community = next((_text(km.get(k)) for k in ("radiusPassword", "snmpCommunityString") if _text(km.get(k))), "")
        if not community:
            note = "the backup has no community string, so it uses public; check it"
        cfg = {
            "host": _text(km.get("hostname")),
            "port": int(km.get("port") or 161),
            "version": version,
            "community": community,
            "oid": _text(km.get("snmpOid")),
            "operator": op,
            "expected": _text(km.get("expectedValue")),
        }
        mtype = "snmp"
    else:
        return None, f"type '{t}' isn't supported yet"
    if mtype in ("http", "json_query", "tcp", "ping"):
        cfg["family"] = IP_FAMILY.get(_text(km.get("ipFamily")).lower(), "Any")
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
        **({"note": note} if note else {}),
    }, ""


def _mqtt(km: dict) -> dict | str:
    """A Kuma MQTT monitor's settings, or why it can't be imported. Kuma's hostname may start with mqtt:// or
    mqtts://; its keyword check passes when the message contains the success message (blank = any message)."""
    host = _text(km.get("hostname")).strip()
    scheme, sep, rest = host.partition("://")
    scheme = scheme.lower() if sep else "mqtt"
    if scheme not in ("mqtt", "mqtts"):
        return "MQTT over WebSocket isn't supported"
    host = (rest if sep else host).split("/")[0]
    if host.count(":") == 1:  # mqtt://host:port
        host = host.split(":")[0]
    cfg = {
        "host": host,
        "port": int(km.get("port") or 0) or "",
        "topic": _text(km.get("mqttTopic")),
        "username": _text(km.get("mqttUsername")),
        "password": _text(km.get("mqttPassword")),
        "tls": scheme == "mqtts",
    }
    how = _text(km.get("mqttCheckType")) or "keyword"
    if how == "keyword":
        return cfg | {"operator": "contains", "expected": _text(km.get("mqttSuccessMessage"))}
    if how != "json-query":
        return f"MQTT check '{how[:20]}' isn't supported"
    op = _text(km.get("jsonPathOperator")) or "=="  # Kuma 1.x compares the text: ==
    if op not in OPERATORS:
        return f"JSON query condition '{op[:10]}' isn't supported"
    return cfg | {"json_path": _text(km.get("jsonPath")), "operator": op, "expected": _text(km.get("expectedValue"))}


def _text(v) -> str:
    """A Kuma string setting, or "" when it holds something else (numbers are written out)."""
    if isinstance(v, bool) or v is None:
        return ""
    return str(v) if isinstance(v, (str, int, float)) else ""


def _headers(raw) -> str:
    """Kuma keeps request headers as a JSON object in a string; MeshHound as 'Name: value' lines."""
    if isinstance(raw, str):
        raw = json.loads(raw) if raw.strip() else {}
    if raw is None:
        return ""
    if not isinstance(raw, dict):
        raise ValueError("not an object")
    return "\n".join(f"{k}: {_text(v)}" for k, v in raw.items())


async def import_backup(db: DB, raw: bytes | str) -> dict:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as e:
        raise ValueError("That file isn't JSON. Use Uptime Kuma → Settings → Backup → Export.") from e
    added, skipped, notes = [], [], []
    hosts = _docker_hosts(data)
    existing = {r["name"] for r in await db.all("SELECT name FROM monitors")}
    for km in _monitors(data):
        if not isinstance(km, dict):
            continue
        if km.get("type") == "group":
            continue
        try:
            m, why = convert(km, hosts)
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
        for key in secret_fields(m["type"]):  # sealed like the monitor form does
            m["config"][key] = db.vault.seal(m["config"][key]) if m["config"].get(key) else ""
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
        if m.get("note"):
            notes.append(f"{m['name']}: {m['note']}")
    t_added, t_skipped = await _import_targets(db, data, notes)
    return {"added": added, "skipped": skipped, "notes": notes, "targets_added": t_added, "targets_skipped": t_skipped}


async def _import_targets(db: DB, data, notes: list[str]) -> tuple[list[str], list[str]]:
    """One Apprise alert target per Kuma notification that maps; an off one is added turned off."""
    added, skipped = [], []
    have = set()
    for t in await db.all("SELECT config FROM targets WHERE kind='apprise'"):
        try:
            have.add(db.vault.open(str(json.loads(t["config"]).get("url") or "")))
        except (ValueError, AttributeError, VaultError):
            continue
    for n in notifications(data):
        label = (_text(n.get("name")).strip() or "?")[:80]
        try:
            name, url = to_apprise(n)
        except Unmapped as e:
            skipped.append(f"{label}: {e}")
            continue
        if url in have:
            skipped.append(f"{name}: an alert target with the same URL already exists")
            continue
        on = n.get("active", True) in (True, 1, "1")
        await db.execute(
            "INSERT INTO targets(name, kind, config, enabled, min_criticality, mode, created) VALUES(?,?,?,?,?,?,?)",
            (name, "apprise", json.dumps({"url": db.vault.seal(url)}), int(on), "normal", "always", time.time()),
        )
        have.add(url)
        added.append(name)
        if not on:
            notes.append(f"{name}: this notification was off in Uptime Kuma, so its alert target was added turned off")
    return added, skipped
