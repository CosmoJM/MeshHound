"""Mesh network insight (T-307): every node this radio has heard, its signal over time, a map and its neighbours.

Positions are personal data. The pages show only what a node advertises itself (MeshCore adverts carry a position
only when its owner set one), the map is drawn here as SVG with no outside requests, and online map tiles are off
until an admin turns them on, with a note on what the viewer's browser then sends to the tile server.
"""

from __future__ import annotations

import math
import re
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from ..i18n import N_, _
from ..radio.manager import advertised_position
from .charts import sparkline

KEY_RE = re.compile(r"^[0-9a-f]{64}$")
NODE_TYPES = {1: N_("companion"), 2: N_("repeater"), 3: N_("room server"), 4: N_("sensor")}
TREND_DAYS = 7
OSM_TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
TILE_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:\d{1,5})?/[\w./{}%-]*\{z\}[\w./{}%-]*$")
MAP_W, MAP_H, MAP_PAD, TILE = 640, 400, 36, 256
MAX_ZOOM = 16  # closer than this would place a node more exactly than most owners mean to share


def valid_tile_url(url: str) -> bool:
    """An https tile template with {z}, {x} and {y}, and nothing that could leave the URL (quotes, spaces)."""
    return bool(TILE_RE.fullmatch(url)) and all(p in url for p in ("{z}", "{x}", "{y}"))


def type_name(t: Any) -> str:
    return _(NODE_TYPES[t]) if t in NODE_TYPES else _("unknown")


def mercator(lat: float, lon: float, z: int) -> tuple[float, float]:
    """World pixel coordinates of a position at zoom z (Web Mercator, as map tiles use)."""
    size = TILE * 2**z
    lat = max(-85.05, min(85.05, lat))
    s = math.sin(math.radians(lat))
    return (lon + 180) / 360 * size, (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * size


def layout(points: list[dict], tiles: str = "") -> dict | None:
    """Place nodes with a position ({key, name, lat, lon, ...}) on a MAP_W x MAP_H canvas: the closest zoom that fits
    them all, the canvas position of each, a scale bar and, with a tile template, the tiles that cover it."""
    if not points:
        return None
    z = MAX_ZOOM
    while z > 0:
        xs, ys = zip(*(mercator(p["lat"], p["lon"], z) for p in points), strict=True)
        if max(xs) - min(xs) <= MAP_W - 2 * MAP_PAD and max(ys) - min(ys) <= MAP_H - 2 * MAP_PAD:
            break
        z -= 1
    xs, ys = zip(*(mercator(p["lat"], p["lon"], z) for p in points), strict=True)
    ox, oy = (max(xs) + min(xs) - MAP_W) / 2, (max(ys) + min(ys) - MAP_H) / 2
    placed = [p | {"x": round(x - ox, 1), "y": round(y - oy, 1)} for p, x, y in zip(points, xs, ys, strict=True)]
    # scale bar: a round distance about a fifth of the canvas wide, at the middle latitude
    mid = sum(p["lat"] for p in points) / len(points)
    m_per_px = 156543.03392 * math.cos(math.radians(mid)) / 2**z
    want = m_per_px * MAP_W / 5
    step = 10 ** math.floor(math.log10(want))
    metres = next(step * k for k in (5, 2, 1) if step * k <= want)
    scale = {"px": round(metres / m_per_px, 1), "text": f"{metres / 1000:g} km" if metres >= 1000 else f"{metres:g} m"}
    out = {"w": MAP_W, "h": MAP_H, "zoom": z, "nodes": placed, "scale": scale, "tiles": []}
    if tiles:
        n = 2**z
        for ty in range(max(0, int(oy // TILE)), min(n - 1, int((oy + MAP_H) // TILE)) + 1):
            for tx in range(int(ox // TILE), int((ox + MAP_W) // TILE) + 1):
                url = tiles.replace("{z}", str(z)).replace("{x}", str(tx % n)).replace("{y}", str(ty))
                out["tiles"].append(
                    {
                        "url": url,
                        "left": round((tx * TILE - ox) / MAP_W * 100, 3),
                        "top": round((ty * TILE - oy) / MAP_H * 100, 3),
                        "w": round(TILE / MAP_W * 100, 3),
                        "h": round(TILE / MAP_H * 100, 3),
                    }
                )
    return out


def links(placed: list[dict], neighbours: list[dict]) -> list[dict]:
    """Lines between a repeater and each neighbour it reported, where both are on the map (prefix = key start)."""
    by_key = {p["key"]: p for p in placed}
    out, seen = [], set()
    for nb in neighbours:
        a = by_key.get(nb["pubkey"])
        b = next((p for k, p in by_key.items() if nb["prefix"] and k.startswith(nb["prefix"])), None)
        if a and b and a is not b and (pair := tuple(sorted((a["key"], b["key"])))) not in seen:
            seen.add(pair)
            out.append({"x1": a["x"], "y1": a["y"], "x2": b["x"], "y2": b["y"]})
    return out


def register(app: FastAPI, *, user, form, page, go) -> None:
    """Add the nodes list, one node's page, the map and the neighbours request."""

    def hub(request: Request):
        return request.app.state.hub

    def db(request: Request):
        return request.app.state.db

    @app.get("/nodes")
    async def nodes_page(request: Request):
        u = await user(request)
        rows = await db(request).all("SELECT * FROM mesh_nodes ORDER BY last_heard DESC LIMIT 500")
        heard = await db(request).all(  # 6-hour averages: at most 28 points a node, however busy the mesh
            "SELECT pubkey, hour / 21600 * 21600 AS ts, SUM(snr_sum) / SUM(snr_n) AS snr FROM mesh_heard_hourly "
            "WHERE hour > ? AND snr_n > 0 GROUP BY 1, 2 ORDER BY 1, 2",
            (time.time() - TREND_DAYS * 86400,),
        )
        trend: dict[str, list[dict]] = {}
        for h in heard:
            trend.setdefault(h["pubkey"], []).append(h)
        nodes = [
            r
            | {
                "type_name": type_name(r["type"]),
                "spark": sparkline(trend.get(r["pubkey"], []), "snr", "SNR", "dB", w=120, h=28),
                "located": advertised_position(r["lat"], r["lon"]),
            }
            for r in rows
        ]
        return page(request, "nodes.html", u, nodes=nodes, days=TREND_DAYS, radio=hub(request).radio.status())

    @app.get("/nodes/map")
    async def nodes_map(request: Request):
        u = await user(request)
        h = hub(request)
        tiles = str(await db(request).get_setting("map_tiles") or "")
        rows = await db(request).all("SELECT pubkey, name, type, lat, lon, last_heard FROM mesh_nodes")
        points = [
            {
                "key": r["pubkey"],
                "name": r["name"] or r["pubkey"][:8],
                "type": r["type"],
                "lat": r["lat"],
                "lon": r["lon"],
            }
            for r in rows
            if advertised_position(r["lat"], r["lon"])
        ]
        me = h.radio.self_info or {}
        if h.radio.connected and advertised_position(me.get("adv_lat"), me.get("adv_lon")):
            points.append(
                {
                    "key": str(me.get("public_key") or ""),
                    "name": me.get("name") or "MeshHound",
                    "type": 1,
                    "lat": me["adv_lat"],
                    "lon": me["adv_lon"],
                    "own": True,
                }
            )
        m = layout(points, tiles)
        lines = links(m["nodes"], await db(request).all("SELECT pubkey, prefix FROM mesh_neighbours")) if m else []
        without = len(rows) - sum(1 for p in points if not p.get("own"))
        return page(
            request, "nodes_map.html", u, m=m, lines=lines, without=without, tiles=tiles, osm=tiles == OSM_TILES
        )

    @app.post("/nodes/map/tiles")
    async def nodes_map_tiles(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        choice = f.get("tiles") or "off"
        url = OSM_TILES if choice == "osm" else (f.get("url") or "").strip() if choice == "custom" else ""
        if url and not valid_tile_url(url):
            return go("/nodes/map", _("That isn't a tile address MeshHound can use: https, with {z}, {x} and {y}."))
        await db(request).set_setting("map_tiles", url)
        await db(request).log("admin", f"{u['username']} turned online map tiles {'on' if url else 'off'}")
        return go("/nodes/map", _("Online map tiles are on.") if url else _("Online map tiles are off."))

    @app.get("/nodes/{key}")
    async def node_page(request: Request, key: str):
        u = await user(request)
        key = key.lower()
        n = await db(request).one("SELECT * FROM mesh_nodes WHERE pubkey=?", (key,)) if KEY_RE.match(key) else None
        if n is None:
            raise HTTPException(404, _("No node with that key has been heard"))
        since = time.time() - TREND_DAYS * 86400
        hourly = await db(request).all(
            "SELECT hour AS ts, CASE WHEN snr_n THEN snr_sum / snr_n END AS snr, "
            "CASE WHEN rssi_n THEN rssi_sum / rssi_n END AS rssi FROM mesh_heard_hourly "
            "WHERE pubkey=? AND hour > ? ORDER BY hour",
            (key, since),
        )
        charts = [
            c
            for c in (sparkline(hourly, "snr", "SNR", "dB"), sparkline(hourly, "rssi", "RSSI", "dBm"))
            if c is not None
        ]
        recent = await db(request).all("SELECT * FROM mesh_heard WHERE pubkey=? ORDER BY ts DESC LIMIT 20", (key,))
        day = await db(request).one(
            "SELECT COUNT(*) AS n FROM mesh_heard WHERE pubkey=? AND ts > ?", (key, time.time() - 86400)
        )
        known = await db(request).all("SELECT pubkey, name FROM mesh_nodes")
        neighbours = [
            nb | {"node": next((k for k in known if nb["prefix"] and k["pubkey"].startswith(nb["prefix"])), None)}
            for nb in await db(request).all("SELECT * FROM mesh_neighbours WHERE pubkey=? ORDER BY secs_ago", (key,))
        ]
        s = await db(request).settings()
        sent, _first = await hub(request)._mesh_sent_last_hour()
        return page(
            request,
            "node.html",
            u,
            n=n | {"type_name": type_name(n["type"]), "located": advertised_position(n["lat"], n["lon"])},
            charts=charts,
            recent=recent,
            heard_day=day["n"],
            neighbours=neighbours,
            asked=max((nb["asked"] for nb in neighbours), default=None),
            budget_left=max(0, int(s["mesh_budget_per_hour"]) - sent),
            connected=hub(request).radio.connected,
            days=TREND_DAYS,
        )

    @app.post("/nodes/{key}/neighbours")
    async def node_neighbours(request: Request, key: str):
        u = await user(request, "admin")
        await form(request, u)
        key = key.lower()
        if not KEY_RE.match(key) or await db(request).one("SELECT 1 FROM mesh_nodes WHERE pubkey=?", (key,)) is None:
            raise HTTPException(404, _("No node with that key has been heard"))
        ok, info = await hub(request).ask_neighbours(key, u["username"])
        if ok:
            msg = _("The repeater reports %(n)s neighbours.", n=info)
        elif info == "budget":
            msg = _("Not sent: the hourly mesh budget is used up. Try again later.")
        else:
            msg = _("No neighbour list: %(why)s", why=info)
        return go(f"/nodes/{key}", msg)
