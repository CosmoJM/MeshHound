"""Managing the companion radio itself (T-308): its name, TX power and position, its contact list, path discovery and
traces, the clock, and its own counters.

Mixed into RadioManager. Nothing here checks roles or the hourly mesh budget: the web routes and the hub do that.
What transmits and what doesn't is marked on each method, so the callers know which ones to count.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Any

log = logging.getLogger("meshhound.radio")

CLOCK_SKEW = 600  # seconds off before the radio's clock counts as clearly wrong
SANE_EPOCH = 1767225600  # 2026-01-01 UTC: a host clock before this has not been set yet (no RTC, no network time)
NAME_BYTES = 31
PENDING_SHOWN = 50
TRACE_WAIT = (5.0, 30.0)  # least and most seconds to wait for a trace or a path discovery to come back


class RadioAdmin:
    mc: Any
    self_info: dict
    _send_lock: Any

    async def _command(self, method: str, *args, **kw) -> tuple[bool, Any]:
        """One command to the radio: (True, its answer) or (False, why)."""
        from meshcore import EventType

        mc = self.mc
        if mc is None:
            return False, "the radio isn't connected"
        try:
            async with self._send_lock:
                r = await getattr(mc.commands, method)(*args, **kw)
        except Exception as e:
            return False, str(e) or type(e).__name__
        if r is None:
            return False, "no answer"
        if r.type == EventType.ERROR:
            return False, f"radio refused: {r.payload}"
        return True, r.payload

    # --- the node's own settings (local, nothing transmitted) --------------
    def max_tx_power(self) -> int | None:
        v = self.self_info.get("max_tx_power")
        return v if isinstance(v, int) and v > 0 else None

    async def set_node_name(self, name: str) -> tuple[bool, str]:
        name = name.strip()
        if not name or len(name.encode()) > NAME_BYTES:
            return False, f"the name must be 1 to {NAME_BYTES} bytes"
        ok, why = await self._command("set_name", name)
        if ok:
            self.self_info["name"] = name
        return ok, "ok" if ok else str(why)

    async def set_node_tx_power(self, dbm: int) -> tuple[bool, str]:
        top = self.max_tx_power()
        if top is None:
            return False, "the radio didn't report the most power it allows"
        if not 1 <= dbm <= top:
            return False, f"this radio allows 1 to {top} dBm"
        ok, why = await self._command("set_tx_power", dbm)
        if ok:
            self.self_info["tx_power"] = dbm
        return ok, "ok" if ok else str(why)

    async def set_node_position(self, lat: float, lon: float) -> tuple[bool, str]:
        """0, 0 clears it. The radio puts its position in its adverts, so what is set here is public."""
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return False, "latitude is -90 to 90 and longitude -180 to 180"
        ok, why = await self._command("set_coords", lat, lon)
        if ok:
            self.self_info["adv_lat"], self.self_info["adv_lon"] = lat, lon
        return ok, "ok" if ok else str(why)

    async def set_auto_add(self, on: bool) -> tuple[bool, str]:
        ok, why = await self._command("set_manual_add_contacts", not on)
        if ok:
            self.self_info["manual_add_contacts"] = not on
        return ok, "ok" if ok else str(why)

    # --- contacts (local) ---------------------------------------------------
    def pending_contacts(self) -> list[dict]:
        """Nodes heard while the radio adds contacts by hand only, newest last, waiting to be added."""
        mc = self.mc
        if mc is None:
            return []
        rows = list(getattr(mc, "pending_contacts", {}).values())[-PENDING_SHOWN:]
        return [{"key": c["public_key"], "name": c.get("adv_name") or "", "type": c.get("type")} for c in rows]

    async def add_pending_contact(self, key: str) -> tuple[bool, str]:
        mc = self.mc
        c = (getattr(mc, "pending_contacts", {}) or {}).get(key) if mc is not None else None
        if c is None:
            return False, "that node is no longer waiting to be added"
        ok, why = await self._command("add_contact", c)
        if ok:
            mc.pop_pending_contact(key)
            mc.contacts[key] = c
        return ok, "ok" if ok else str(why)

    async def remove_contact(self, key: str) -> tuple[bool, str]:
        ok, why = await self._command("remove_contact", key)
        if ok and self.mc is not None:
            self.mc.contacts.pop(key, None)
        return ok, "ok" if ok else str(why)

    async def reset_path(self, key: str) -> tuple[bool, str]:
        """Forget the stored route: the next message to this node floods and learns a new one."""
        ok, why = await self._command("reset_path", key)
        return ok, "ok" if ok else str(why)

    # --- over the mesh (each one transmits) ---------------------------------
    async def discover_path(self, key: str) -> tuple[dict | None, str]:
        """Transmits: a flood request that the node answers with its route both ways."""
        mc = self.mc
        contact = (mc.contacts if mc is not None else {}).get(key)
        if contact is None:
            return None, "not in the radio's contacts"
        try:
            async with self._send_lock:
                r = await mc.commands.send_path_discovery_sync(contact, min_timeout=TRACE_WAIT[0])
        except Exception as e:
            return None, str(e) or type(e).__name__
        if r is None:
            return None, "no answer"
        p = r.payload or {}
        out = p.get("out_path_len")
        if isinstance(out, int) and out >= 0:
            contact["out_path"], contact["out_path_len"] = p.get("out_path", ""), out
            size = p.get("out_path_hash_len")
            contact["out_path_hash_mode"] = size - 1 if isinstance(size, int) and 1 <= size <= 3 else 0
        return {"out": out, "back": p.get("in_path_len")}, "ok"

    def trace_route(self, key: str) -> list[str] | None:
        """The repeater hashes a trace to this node goes through: there along the stored route and back. None when
        the radio has no route stored (a trace can't flood)."""
        c = (self.mc.contacts if self.mc is not None else {}).get(key) or {}
        hops = c.get("out_path_len")
        if not isinstance(hops, int) or hops < 0:
            return None
        mode = c.get("out_path_hash_mode")
        size = mode + 1 if isinstance(mode, int) and 0 <= mode <= 2 else 1
        path = str(c.get("out_path") or "")[: hops * size * 2]
        there = [path[i : i + size * 2] for i in range(0, len(path), size * 2)]
        return [*there, key[: size * 2], *reversed(there)]

    async def trace(self, key: str) -> tuple[list[dict] | None, str]:
        """Transmits: one packet along the stored route and back; every repeater on the way adds the SNR it heard."""
        from meshcore import EventType

        route = self.trace_route(key)
        if route is None:
            return None, "no stored route to this node: run a path discovery first"
        if len(route[0]) not in (2, 4):
            return None, "a trace can't follow 3-byte path hashes"
        mc = self.mc
        tag = random.randint(1, 0xFFFFFFFF)  # nosec B311  # matches the answer to the request, no secrecy
        flags = 0 if len(route[0]) == 2 else 1  # bytes per hash: 1 << flags
        try:
            async with self._send_lock:
                sent = await mc.commands.send_trace(tag=tag, flags=flags, path=",".join(route))
                if sent is None or sent.type == EventType.ERROR:
                    return None, f"radio refused: {getattr(sent, 'payload', None)}"
                wait = (sent.payload or {}).get("suggested_timeout", 0) / 800
                wait = min(max(wait, TRACE_WAIT[0]), TRACE_WAIT[1])
                r = await mc.dispatcher.wait_for_event(EventType.TRACE_DATA, {"tag": tag}, wait)
        except Exception as e:
            return None, str(e) or type(e).__name__
        if r is None:
            return None, "no answer"
        hops = [{"hash": h.get("hash", ""), "snr": h.get("snr")} for h in (r.payload or {}).get("path", [])]
        return hops, "ok"

    # --- clock and counters (local) -----------------------------------------
    async def check_clock(self, now: float | None = None) -> dict:
        """Read the radio's clock and set it from this computer's only when it is clearly wrong: more than
        CLOCK_SKEW off, and this computer's own clock has been set. Called once per connection."""
        now = time.time() if now is None else now
        ok, p = await self._command("get_time")
        if not ok or not isinstance(p, dict) or not isinstance(p.get("time"), int):
            return {"state": "unknown"}
        off = p["time"] - now
        if abs(off) <= CLOCK_SKEW:
            return {"state": "ok", "offset": round(off)}
        if now < SANE_EPOCH:
            log.warning("radio clock is %ss off, but this computer's clock isn't set either: left alone", round(off))
            return {"state": "host_unset", "offset": round(off)}
        done, why = await self._command("set_time", int(now))
        if done:
            log.warning("radio clock was %ss off: set from this computer's clock", round(off))
        else:
            log.warning("radio clock is %ss off and couldn't be set: %s", round(off), why)
        return {"state": "synced" if done else "failed", "offset": round(off)}

    async def read_stats(self) -> dict:
        """The radio's own counters, on firmware that has them: uptime, airtime, noise floor, packets. Each group is
        left out when the radio doesn't answer it."""
        out: dict = {}
        for group in ("core", "radio", "packets"):
            ok, p = await self._command(f"get_stats_{group}")
            if ok and isinstance(p, dict):
                out[group] = p
        return out
