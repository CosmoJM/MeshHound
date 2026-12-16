"""Radio management routes (T-308): the node's name, TX power and position, contacts, path discovery and traces.

Every route here changes the radio or transmits, so every one needs an admin and a CSRF token. Actions that
transmit go through Hub.radio_transmit, which refuses them once the hourly mesh budget is used and counts them
against it. The Radio page itself (GET /radio) stays in app.py.
"""

from __future__ import annotations

import re

from fastapi import FastAPI, HTTPException, Request

from ..i18n import _

KEY_RE = re.compile(r"[0-9a-f]{64}")
BACK = "/radio"


def number(text, kind=float):
    try:
        return kind(str(text).strip())
    except (TypeError, ValueError):
        return None


def trace_text(hops: list[dict]) -> str:
    """'6.25 → 4.5 → 7 dB': the SNR each repeater heard the trace at, then this radio."""
    snrs = [f"{h['snr']:g}" for h in hops if isinstance(h.get("snr"), int | float)]
    return " → ".join(snrs) + " dB" if snrs else "–"


def register(app: FastAPI, *, user, form, go) -> None:
    def hub_(request: Request):
        return request.app.state.hub

    async def admin(request: Request) -> tuple[dict, dict]:
        u = await user(request, "admin")
        return u, await form(request, u)

    async def audit(request: Request, text: str) -> None:
        await request.app.state.db.log("admin", text)

    @app.post("/radio/node/name")
    async def node_name(request: Request):
        u, f = await admin(request)
        name = (f.get("name") or "").strip()
        ok, why = await hub_(request).radio.set_node_name(name)
        if not ok:
            return go(BACK, _("Couldn't rename the radio: %(why)s", why=why))
        await audit(request, f"{u['username']} renamed the radio to '{name}'")
        return go(BACK, _("Renamed. Other nodes see the new name with the radio's next advert."))

    @app.post("/radio/node/power")
    async def node_power(request: Request):
        u, f = await admin(request)
        dbm = number(f.get("tx_power"), int)
        if dbm is None:
            return go(BACK, _("Enter the TX power in dBm."))
        ok, why = await hub_(request).radio.set_node_tx_power(dbm)
        if not ok:
            return go(BACK, _("Couldn't change the TX power: %(why)s", why=why))
        await audit(request, f"{u['username']} set the radio's TX power to {dbm} dBm")
        return go(BACK, _("TX power set to %(dbm)s dBm.", dbm=dbm))

    @app.post("/radio/node/position")
    async def node_position(request: Request):
        u, f = await admin(request)
        if f.get("clear") == "1" or not ((f.get("lat") or "").strip() or (f.get("lon") or "").strip()):
            lat = lon = 0.0
        else:
            lat, lon = number(f.get("lat")), number(f.get("lon"))
            if lat is None or lon is None:
                return go(BACK, _("Enter the latitude and longitude as numbers, e.g. 45.123 and -100.456."))
        ok, why = await hub_(request).radio.set_node_position(lat, lon)
        if not ok:
            return go(BACK, _("Couldn't set the position: %(why)s", why=why))
        shared = bool(lat or lon)
        await audit(request, f"{u['username']} {'set' if shared else 'cleared'} the radio's advertised position")
        return go(BACK, _("Position saved: the next advert shares it.") if shared else _("Position cleared."))

    @app.post("/radio/node/autoadd")
    async def node_autoadd(request: Request):
        u, f = await admin(request)
        on = f.get("on") == "1"
        ok, why = await hub_(request).radio.set_auto_add(on)
        if not ok:
            return go(BACK, _("Couldn't change it: %(why)s", why=why))
        await audit(request, f"{u['username']} turned the radio's automatic contact adding {'on' if on else 'off'}")
        return go(BACK, _("New nodes are added to contacts as they're heard.") if on else _("New nodes wait below."))

    @app.post("/radio/contacts/{key}/{action}")
    async def contact_action(request: Request, key: str, action: str):
        u, _f = await admin(request)
        if not KEY_RE.fullmatch(key):
            raise HTTPException(404)
        hub = hub_(request)
        radio = hub.radio
        c = radio.contacts().get(key) or {}
        name = c.get("adv_name") or key[:12]
        who = u["username"]
        if action == "add":
            ok, why = await radio.add_pending_contact(key)
            if ok:
                await audit(request, f"{who} added {name} to the radio's contacts")
            return go(BACK, _("Added.") if ok else _("Couldn't add it: %(why)s", why=why))
        if not c:
            return go(BACK, _("That node isn't in the radio's contacts any more."))
        if action == "remove":
            ok, why = await radio.remove_contact(key)
            if ok:
                await audit(request, f"{who} removed {name} from the radio's contacts")
            return go(BACK, _("Removed %(name)s.", name=name) if ok else _("Couldn't remove it: %(why)s", why=why))
        if action == "reset":
            ok, why = await radio.reset_path(key)
            if ok:
                await audit(request, f"{who} reset the stored route to {name}")
            return go(
                BACK,
                _("Route forgotten: the next message to %(name)s floods and finds a new one.", name=name)
                if ok
                else _("Couldn't reset it: %(why)s", why=why),
            )
        if action == "discover":
            res, why = await hub.radio_transmit(f"route? {name}", who, lambda: radio.discover_path(key))
            if res is None:
                return go(BACK, failed(why))
            return go(BACK, _("Route to %(name)s: %(out)s there, %(back)s back.", name=name, **hops(res)))
        if action == "trace":
            if radio.trace_route(key) is None:
                return go(BACK, _("No stored route to %(name)s yet. Find a route first.", name=name))
            res, why = await hub.radio_transmit(f"trace {name}", who, lambda: radio.trace(key))
            if res is None:
                return go(BACK, failed(why))
            return go(
                BACK, _("Trace to %(name)s came back. SNR along the way: %(snr)s", name=name, snr=trace_text(res))
            )
        raise HTTPException(404)

    def failed(why: str) -> str:
        if why == "budget":
            return _("Not sent: the hourly mesh budget is used up. Try again later.")
        return _("No answer: %(why)s", why=why)

    def hops(res: dict) -> dict:
        def text(n):
            if not isinstance(n, int) or n < 0:
                return _("unknown")
            return _("direct") if n == 0 else _("%(n)s hops", n=n)

        return {"out": text(res.get("out")), "back": text(res.get("back"))}
