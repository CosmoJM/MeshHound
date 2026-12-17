"""Admin commands: `meshhound monitor ...`, `test-alert`, `export`, `import`, `config check|reload`.

How a change reaches a running server: the command writes to the SQLite database (WAL, so it can while the server
runs), then asks the server to reload what changed with a POST to /api/local/reload. `meshhound serve` writes the
address and a fresh random token to local-api.json in the data folder (mode 0600, so only the service user and
root can read it), and the endpoint answers only loopback requests that carry that token. When nothing answers, the
change is in the database and the server applies it when it starts; the command says which happened.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.request

from . import configfile, configio, plain
from .core import queue_test
from .db import DB
from .monitors import TYPES, clean_config
from .vault import VaultError

LOCAL_FILE = "local-api.json"
WHO = "command line"


class CliError(Exception):
    """A plain message for stderr; the command exits 1."""


# --- the local endpoint -------------------------------------------------------------------------------
def write_local_file(data: str, scheme: str, host: str, port: int) -> str:
    """Called by `serve`: a new token each start, in a file only the service user can read. Returns the token."""
    if host in ("", "0.0.0.0", "::", "localhost") or host.startswith("127."):  # nosec B104  # comparing, not binding
        host = "127.0.0.1"
    elif host == "::1":
        host = "[::1]"
    token = secrets.token_urlsafe(32)
    path = os.path.join(data, LOCAL_FILE)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # an older file may have had other bits
    with os.fdopen(fd, "w") as f:
        json.dump({"url": f"{scheme}://{host}:{port}", "token": token}, f)
    return token


def remove_local_file(data: str) -> None:
    try:
        os.remove(os.path.join(data, LOCAL_FILE))
    except OSError:
        pass


def local_url(data: str) -> tuple[str, str] | None:
    """(base URL, token) of the server running from this data folder, if it left a local-api.json."""
    try:
        with open(os.path.join(data, LOCAL_FILE), encoding="utf-8") as f:
            d = json.load(f)
        return str(d["url"]), str(d["token"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def http(url: str, body: bytes | None = None, headers: dict | None = None, timeout: float = 5) -> int:
    """POST (with a body) or GET to this machine's own server; the HTTP status. Blocking: run it in a thread."""
    req = urllib.request.Request(url, data=body, headers=headers or {}, method="POST" if body is not None else "GET")
    # our own server on loopback: its certificate is self-signed or names the public host
    ctx = ssl._create_unverified_context() if url.startswith("https:") else None  # nosec B323  # loopback only
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:  # nosec B310  # URL from our own file
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def poke(data: str, monitors: list[int] = ()) -> str:
    """Tell the running server what changed; a sentence saying whether it did."""
    found = local_url(data)
    later = "It takes effect when MeshHound next starts (sudo systemctl restart meshhound)."
    if not found:
        return f"MeshHound isn't running from {data} (or isn't reachable on this machine). {later}"
    url, token = found
    body = json.dumps({"monitors": list(monitors)}).encode()
    try:
        status = http(url + "/api/local/reload", body, {"Content-Type": "application/json", "X-MeshHound-Local": token})
    except OSError:
        return f"MeshHound isn't answering at {url}. {later}"
    if status != 200:
        return f"The running server refused the reload ({status}). {later}"
    return "The running server has it now."


# --- opening the database -------------------------------------------------------------------------------
def check_data(data: str) -> str:
    """The database path, or CliError saying why it can't be used. Before any async work: plain file system calls."""
    path = os.path.join(data, "meshhound.db")
    if os.path.isdir(data) and not os.access(data, os.R_OK | os.X_OK):
        raise CliError(f"Can't read the data folder {data}. {run_as(data)}")
    if not os.path.exists(path):
        raise CliError(
            f"No MeshHound database in {data}. Point to it with --data or MESHHOUND_DATA "
            "(the installer uses /var/lib/meshhound)."
        )
    return path


def run_as(data: str) -> str:
    return f"Run it as the service user: sudo -u meshhound meshhound --data {data} ..."


async def open_db(path: str) -> DB:
    db = DB(path)
    try:
        await db.open()
    except (OSError, sqlite3.Error, VaultError) as e:
        await db.close()
        data = os.path.dirname(path)
        raise CliError(f"Can't open the MeshHound database in {data} ({e}). {run_as(data)}") from None
    return db


async def find(db: DB, table: str, ref: str) -> dict:
    """A monitor or target by id or exact name."""
    what = "monitor" if table == "monitors" else "alert target"
    if ref.isdigit():
        rows = await db.all(f"SELECT * FROM {table} WHERE id=?", (int(ref),))  # nosec B608  # literal table names
    else:
        rows = await db.all(f"SELECT * FROM {table} WHERE name=?", (ref,))  # nosec B608
    if not rows:
        raise CliError(f"No {what} {ref!r}.")
    if len(rows) > 1:
        raise CliError(f"{len(rows)} {what}s are called {ref!r}; use the id ({', '.join(str(r['id']) for r in rows)}).")
    return rows[0]


# --- commands -------------------------------------------------------------------------------------------
async def monitor_list(db: DB, as_json: bool) -> str:
    rows = await db.all(
        "SELECT m.id, m.name, m.type, m.paused, s.status, s.last_check, s.last_msg FROM monitors m "
        "LEFT JOIN monitor_state s ON s.monitor_id=m.id ORDER BY m.id"
    )
    out = [
        {
            "id": r["id"],
            "name": r["name"],
            "type": r["type"],
            "state": "paused" if r["paused"] else (r["status"] or "pending"),
            "last_check": r["last_check"],
            "message": r["last_msg"] or "",
        }
        for r in rows
    ]
    if as_json:
        return json.dumps(out, indent=2)
    if not out:
        return "No monitors yet. Add one with `meshhound monitor add` or on the web page."
    lines = [f"{'ID':>4}  {'NAME':<24} {'TYPE':<10} {'STATE':<8} LAST CHECK"]
    for m in out:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["last_check"])) if m["last_check"] else "never"
        lines.append(f"{m['id']:>4}  {m['name'][:24]:<24} {m['type']:<10} {m['state']:<8} {when}")
    return "\n".join(lines)


def parse_sets(pairs: list[str]) -> dict:
    out = {}
    for p in pairs:
        key, eq, value = p.partition("=")
        if not eq or not key.strip():
            raise CliError(f"--set {p!r}: write it as key=value")
        out[key.strip()] = value
    return out


async def monitor_add(db: DB, name: str, mtype: str, pairs: list[str]) -> int:
    """Checked like the web form: the same clean_config/validate messages for a bad value."""
    if mtype not in TYPES:
        raise CliError(f"Unknown type {mtype!r}. Types: {', '.join(TYPES)}")
    f = parse_sets(pairs)
    known = {fl.name for fl in TYPES[mtype]["fields"]} | {"interval", "retries", "timeout", "criticality", "tags"}
    if unknown := sorted(f.keys() - known):
        raise CliError(f"{mtype} monitors have no setting {', '.join(unknown)}. Settings: {', '.join(sorted(known))}")
    try:
        if not name.strip():
            raise ValueError("Name is required")
        cfg = clean_config(mtype, f)
        configio.seal_secrets(db, mtype, cfg, None)
        interval, retries, timeout = configio.timing(mtype, f)
    except ValueError as e:
        raise CliError(str(e)) from None
    tags = ",".join(t.strip() for t in (f.get("tags") or "").split(",") if t.strip())
    crit = configio.criticality(f.get("criticality"))
    mid = await configio.insert_monitor(db, name.strip(), mtype, cfg, interval, retries, timeout, crit, tags)
    await db.log("admin", f"{WHO} added monitor '{name.strip()}'")
    return mid


async def monitor_pause(db: DB, ref: str, pause: bool) -> dict:
    m = await find(db, "monitors", ref)
    await db.execute("UPDATE monitors SET paused=? WHERE id=?", (int(pause), m["id"]))
    # what the server's reload does too, so the list is right even while it isn't running
    if pause:
        await db.execute("UPDATE monitor_state SET status='paused', fails=0 WHERE monitor_id=?", (m["id"],))
    else:
        await db.execute(
            "UPDATE monitor_state SET status='pending', fails=0 WHERE monitor_id=? AND status='paused'", (m["id"],)
        )
    await db.log("admin", f"{WHO} {'paused' if pause else 'resumed'} monitor '{m['name']}'")
    return m


async def test_alert(db: DB, ref: str) -> dict:
    t = await find(db, "targets", ref)
    await queue_test(db, t["id"])
    return t


async def export(db: DB, with_secrets: bool) -> str:
    doc = await configio.export_config(db, with_secrets)
    if with_secrets:
        await db.log("admin", f"{WHO} exported the config with secrets")
    return configio.dump(doc)


async def import_file(db: DB, raw: bytes) -> list[int]:
    try:
        doc = configio.parse(raw)
    except ValueError as e:
        raise CliError(str(e)) from None
    try:
        ids = await configio.import_config(db, doc)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise CliError(
            f"Couldn't read that config file ({plain.explain(e)}). Nothing after the error was imported."
        ) from None
    await db.log("admin", f"{WHO} imported a config file ({len(ids)} monitors)")
    return ids


async def _run(args, path: str, raw: bytes | None) -> tuple[str, list[int] | None]:
    """(text to print, monitors changed); None when there is nothing to tell the running server."""
    db = await open_db(path)
    try:
        if args.cmd == "monitor" and args.action == "list":
            return await monitor_list(db, args.json), None
        if args.cmd == "monitor" and args.action == "add":
            mid = await monitor_add(db, args.name, args.type, args.set or [])
            return f"Added monitor {mid} ({args.name}).", [mid]
        if args.cmd == "monitor":
            m = await monitor_pause(db, args.ref, args.action == "pause")
            return f"{args.action.capitalize()}d monitor {m['id']} ({m['name']}).", [m["id"]]
        if args.cmd == "test-alert":
            t = await test_alert(db, args.ref)
            return f"Test message queued for {t['name']}; the Alerts page shows how it went.", []
        if args.cmd == "export":
            return await export(db, args.secrets), None
        ids = await import_file(db, raw or b"")
        return f"Imported {len(ids)} monitor(s). {configio.IMPORT_NOTE}", ids
    finally:
        await db.close()


def main(args, data: str) -> int:
    """Run one of the commands above; prints the result and whether the running server has it."""
    try:
        path, raw = check_data(data), None
        if args.cmd == "import":
            try:
                with open(args.file, "rb") as f:
                    raw = f.read()
            except OSError as e:
                raise CliError(f"Can't read {args.file}: {e.strerror}") from None
        text, changed = asyncio.run(_run(args, path, raw))
    except CliError as e:
        print(e, file=sys.stderr)
        return 1
    if args.cmd == "export" and args.output and args.output != "-":
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"Wrote {args.output}" + (" (with secrets: keep it safe)." if args.secrets else "."))
    elif changed is None:
        print(text, end="" if args.cmd == "export" else "\n")
    else:
        print(text, poke(os.path.dirname(path), changed))
    return 0


def config_main(args, data: str) -> int:
    """`config check [PATH]` and `config reload`: check meshhound.yaml (with this shell's environment for ${VAR}s);
    reload then asks the running server to apply its own file again."""
    path = getattr(args, "path", None) or os.environ.get("MESHHOUND_CONFIG") or configfile.default_path(data)
    try:
        plan = configfile.validate(configfile.read(path))
    except OSError as e:
        print(f"Can't read {path}: {e.strerror}", file=sys.stderr)
        return 1
    except configfile.ConfigError as e:
        print(f"{path}: {e}", file=sys.stderr)
        return 1
    for w in plan.warnings:
        print(f"warning: {w}", file=sys.stderr)
    mode = "exclusive: it is the whole list" if plan.exclusive else "merge"
    print(f"{path} is valid: {len(plan.monitors)} monitor(s), {len(plan.targets)} alert target(s), {mode}.")
    if args.action == "reload":
        print(poke(data))
    return 0
