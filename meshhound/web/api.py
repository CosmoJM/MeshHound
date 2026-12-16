"""Read-only JSON API, API tokens, the /api docs page and Prometheus /metrics (T-311).

Tokens (`Authorization: Bearer mh_...`) are read only by `reader()`, which only GET routes under /api/ and /metrics
call: pages and every POST look at the session cookie alone.
"""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, PlainTextResponse

from .. import __version__, auth
from ..i18n import N_, _
from ..mqtt_out import battery_pct

METRICS_MODES = {
    "token": N_("On, with an API token or a login"),
    "open": N_("On, without a login"),
    "off": N_("Off"),
}
INCIDENTS_MAX = 500
PENDING = ("queued", "held", "sending")  # outbox rows still to go out

MONITOR_EXAMPLE = {
    "id": 1,
    "name": "NAS",
    "type": "http",
    "state": "up",
    "since": 1765000000.0,
    "last_check": 1765003600.0,
    "ms": 42.0,
    "message": "200 OK",
    "tags": ["home"],
    "paused": False,
    "criticality": "normal",
}


def example(value: Any) -> dict:
    return {200: {"content": {"application/json": {"example": value}}}}


def monitor_json(m: dict) -> dict:
    """A monitor for the API: its state, never its settings (which hold sealed secrets and push tokens)."""
    return {
        "id": m["id"],
        "name": m["name"],
        "type": m["type"],
        "state": m["status"] or ("paused" if m["paused"] else "pending"),
        "since": m["since"],
        "last_check": m["last_check"],
        "ms": m["last_ms"],
        "message": m["last_msg"],
        "tags": [t.strip() for t in (m["tags"] or "").split(",") if t.strip()],
        "paused": bool(m["paused"]),
        "criticality": m["criticality"],
    }


MONITOR_SQL = (
    "SELECT m.id, m.name, m.type, m.tags, m.paused, m.criticality, m.interval, "
    "s.status, s.since, s.last_check, s.last_ms, s.last_msg FROM monitors m LEFT JOIN monitor_state s ON s.monitor_id=m.id"
)


# --- Prometheus ---------------------------------------------------------------------------------------------------
def label(value: Any) -> str:
    """A label value in the text exposition format: backslash, double quote and newline escaped."""
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def number(value: float | int | bool) -> str:
    return str(int(value)) if isinstance(value, bool | int) else repr(float(value))


class Metrics:
    def __init__(self):
        self.lines: list[str] = []

    def add(self, name: str, help_: str, samples: list[tuple[dict, Any]], kind: str = "gauge") -> None:
        self.lines += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
        for labels, value in samples:
            if value is None:
                continue
            text = ",".join(f'{k}="{label(v)}"' for k, v in labels.items())
            self.lines.append(f"{name}{{{text}}} {number(value)}" if text else f"{name} {number(value)}")

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


async def metrics_text(db, hub, names: bool = True) -> str:
    """Five indexed queries and no per-monitor work, so a 15 s scrape stays cheap on a Pi Zero.

    `names=False` (metrics open to anyone) leaves monitor names out: they often name hosts and services."""
    mons = await db.all(
        "SELECT m.id, m.name, m.type, m.paused, s.status, s.last_check, s.last_ms FROM monitors m "
        "LEFT JOIN monitor_state s ON s.monitor_id=m.id ORDER BY m.id"
    )
    open_ = (await db.one("SELECT COUNT(*) n FROM incidents WHERE ended IS NULL"))["n"]
    pending = (await db.one("SELECT COUNT(*) n FROM outbox WHERE status IN (?,?,?)", PENDING))["n"]
    sent = await db.one(
        "SELECT COUNT(*) n FROM mesh_messages WHERE ts > ? AND direction='out' AND sender='MeshHound'",
        (time.time() - 3600,),
    )
    ids = [({"id": m["id"], **({"name": m["name"]} if names else {}), "type": m["type"]}, m) for m in mons]
    up = {"up": 1, "down": 0}
    out = Metrics()
    out.add(
        "meshhound_monitor_up",
        "1 if the monitor is up, 0 if it is down; missing while pending or paused.",
        [(k, None if m["paused"] else up.get(m["status"])) for k, m in ids],
    )
    out.add(
        "meshhound_monitor_response_ms",
        "Response time of the last check in milliseconds.",
        [(k, m["last_ms"]) for k, m in ids],
    )
    out.add(
        "meshhound_monitor_last_check_timestamp_seconds",
        "When the monitor was last checked (Unix time).",
        [(k, m["last_check"]) for k, m in ids],
    )
    out.add("meshhound_monitor_paused", "1 if the monitor is paused.", [(k, bool(m["paused"])) for k, m in ids])
    out.add("meshhound_incidents_open", "Outages that haven't ended.", [({}, open_)])
    out.add("meshhound_radio_connected", "1 if the companion radio is connected.", [({}, bool(hub.radio.connected))])
    out.add(
        "meshhound_radio_battery_percent",
        "Rough battery charge of the companion radio.",
        [({}, battery_pct(hub.radio.battery_mv))],
    )
    out.add("meshhound_outbox_pending", "Alerts waiting to be sent (queued, held or sending).", [({}, pending)])
    out.add(
        "meshhound_mesh_messages_sent_last_hour", "Mesh messages MeshHound sent in the last hour.", [({}, sent["n"])]
    )
    out.add("meshhound_build_info", "The running MeshHound version.", [({"version": __version__}, 1)])
    return out.text()


# --- OpenAPI ------------------------------------------------------------------------------------------------------
def in_schema(path: str) -> bool:
    return path.startswith("/api/") or path == "/metrics"


def api_schema(app: FastAPI) -> dict:
    """The OpenAPI schema of /api/* and /metrics only (every other route is a page or a form)."""
    if not getattr(app.state, "api_schema", None):
        routes = [r for r in app.routes if in_schema(getattr(r, "path", ""))]
        app.state.api_schema = get_openapi(
            title="MeshHound API", version=__version__, routes=routes, description=API_INTRO
        )
    return app.state.api_schema


API_INTRO = (
    "Read-only JSON for scripts and dashboards. Send a logged-in session cookie or an API token "
    "(Settings → API and metrics) as `Authorization: Bearer mh_...`. Tokens work only on GET requests to /api/ and "
    "/metrics. Without either, /api/ answers 401."
)


def endpoints(schema: dict) -> list[dict]:
    """The schema as rows for the docs page: method, path, summary, parameters and an example response."""
    out = []
    for path, ops in sorted(schema.get("paths", {}).items()):
        for method, op in ops.items():
            ok = op.get("responses", {}).get("200", {}).get("content", {})
            ex = next((c["example"] for c in ok.values() if "example" in c), None)
            out.append(
                {
                    "method": method.upper(),
                    "path": path,
                    "summary": op.get("summary", ""),
                    "description": op.get("description", ""),
                    "params": [
                        {
                            "name": p["name"],
                            "in": p["in"],
                            "required": p.get("required", False),
                            "type": p.get("schema", {}).get("type")
                            or "/".join(s.get("type", "") for s in p.get("schema", {}).get("anyOf", [])),
                            "description": p.get("description", ""),
                        }
                        for p in op.get("parameters", [])
                    ],
                    "example": json.dumps(ex, indent=2) if ex is not None else "",
                }
            )
    return out


# --- routes -------------------------------------------------------------------------------------------------------
def register(app: FastAPI, *, reader, user, form, page, go) -> None:
    """Add the API, token and metrics routes. `reader` accepts a session or an API token (GET only)."""

    @app.get("/api/monitors", summary="All monitors and their state", responses=example([MONITOR_EXAMPLE]))
    async def api_monitors(request: Request):
        await reader(request)
        rows = await request.app.state.db.all(MONITOR_SQL + " ORDER BY m.position, m.name COLLATE NOCASE")
        return [monitor_json(m) for m in rows]

    @app.get(
        "/api/monitors/{mid}",
        summary="One monitor, with its uptime over the last 24 hours",
        responses=example(MONITOR_EXAMPLE | {"interval": 60, "uptime_24h": 99.86}),
    )
    async def api_monitor(request: Request, mid: int):
        await reader(request)
        m = await request.app.state.db.one(MONITOR_SQL + " WHERE m.id=?", (mid,))
        if not m:
            raise HTTPException(404, _("No such monitor"))
        uptime, _ms = (await request.app.state.hub.uptime(86400, mid)).get(mid, (None, None))
        return monitor_json(m) | {"interval": m["interval"], "uptime_24h": uptime}

    @app.get(
        "/api/incidents",
        summary="Outages, newest first",
        description=f"Incidents that started, ended or were still open after `since` (Unix time; default 7 days "
        f"ago). Up to `limit` per page (at most {INCIDENTS_MAX}); pass `next` back as `before` for the next page.",
        responses=example(
            {
                "incidents": [
                    {
                        "id": 7,
                        "monitor_id": 1,
                        "monitor": "NAS",
                        "started": 1765000000.0,
                        "ended": None,
                        "cause": "timed out",
                        "acked": None,
                        "acked_by": None,
                    }
                ],
                "next": None,
            }
        ),
    )
    async def api_incidents(request: Request, since: float | None = None, limit: int = 100, before: int | None = None):
        await reader(request)
        since = time.time() - 7 * 86400 if since is None else since
        limit = max(1, min(INCIDENTS_MAX, limit))
        rows = await request.app.state.db.all(
            "SELECT i.id, i.monitor_id, m.name monitor, i.started, i.ended, i.cause, i.acked, i.acked_by "
            "FROM incidents i JOIN monitors m ON m.id=i.monitor_id "
            "WHERE (i.started >= ? OR i.ended >= ? OR i.ended IS NULL) AND i.id < ? ORDER BY i.id DESC LIMIT ?",
            (since, since, before if before is not None else 2**62, limit + 1),
        )
        more = len(rows) > limit
        return {"incidents": rows[:limit], "next": rows[limit - 1]["id"] if more else None}

    @app.get(
        "/api/radio",
        summary="The companion radio",
        responses=example(
            {"type": "tcp", "state": "connected", "connected": True, "since": 1765000000.0, "battery_mv": 4012}
            | {"battery_percent": 84, "protocol": 3, "firmware": "v1.9.0", "model": "Heltec V3", "error": None}
        ),
    )
    async def api_radio(request: Request):
        await reader(request)
        r = request.app.state.hub.radio.status()
        keep = ("type", "state", "connected", "since", "battery_mv", "protocol", "firmware", "model", "error")
        return {k: r.get(k) for k in keep} | {"battery_percent": battery_pct(r.get("battery_mv"))}

    @app.get("/api/openapi.json", include_in_schema=False)
    async def api_openapi(request: Request):
        await reader(request)
        return JSONResponse(api_schema(request.app))

    @app.get("/api/docs", include_in_schema=False)
    async def api_docs(request: Request):
        u = await user(request)
        return page(request, "api_docs.html", u, endpoints=endpoints(api_schema(request.app)))

    @app.get(
        "/metrics",
        summary="Prometheus metrics",
        description="Text exposition format. Settings → API and metrics turns it off, or lets it answer without a "
        "token.",
        response_class=PlainTextResponse,
    )
    async def metrics(request: Request):
        db = request.app.state.db
        mode = await db.get_setting("metrics")
        if mode == "off":
            return PlainTextResponse(_("Metrics are turned off in Settings.") + "\n", 404)
        if mode != "open":
            try:
                await reader(request)
            except HTTPException:
                return PlainTextResponse(
                    _("Send an API token: Authorization: Bearer mh_...") + "\n",
                    401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        text = await metrics_text(db, request.app.state.hub, names=mode != "open")
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4; charset=utf-8")

    # --- admin: tokens and the metrics setting ------------------------------------------------------------------
    @app.post("/settings/api-tokens/new", include_in_schema=False)
    async def token_new(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = request.app.state.db
        try:
            tid, token = await auth.create_api_token(db, str(f.get("name") or ""), u["username"])
        except ValueError as e:
            return go("/settings#api", str(e))
        name = (await db.one("SELECT name FROM api_tokens WHERE id=?", (tid,)))["name"]
        await db.log("admin", f"{u['username']} made the API token '{name}'")
        # shown on this one response, never stored or sent again (not in a redirect or a flash cookie)
        r = page(request, "api_token_new.html", u, token=token, name=name)
        r.headers["Cache-Control"] = "no-store"
        return r

    @app.post("/settings/api-tokens/{tid}/revoke", include_in_schema=False)
    async def token_revoke(request: Request, tid: int):
        u = await user(request, "admin")
        await form(request, u)
        db = request.app.state.db
        row = await db.one("SELECT name FROM api_tokens WHERE id=?", (tid,))
        if not row:
            return go("/settings#api", _("That token was already revoked."))
        await db.execute("DELETE FROM api_tokens WHERE id=?", (tid,))
        await db.log("admin", f"{u['username']} revoked the API token '{row['name']}'")
        return go("/settings#api", _("Revoked '%(name)s'. It stops working now.", name=row["name"]))

    @app.post("/settings/metrics", include_in_schema=False)
    async def settings_metrics(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        mode = f.get("metrics")
        if mode not in METRICS_MODES:
            return go("/settings#api", _("Choose how /metrics answers."))
        db = request.app.state.db
        await db.set_setting("metrics", mode)
        await db.log("admin", f"{u['username']} set /metrics to: {METRICS_MODES[mode].lower()}")
        return go("/settings#api", _("Saved."))
