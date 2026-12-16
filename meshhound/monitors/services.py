"""Checks that ask a home-lab service directly: a Docker container, a Home Assistant entity and a UPS through NUT."""

from __future__ import annotations

import asyncio
import re
import time
from urllib.parse import quote

import httpx

from . import Ctx, Result, _ms
from .net import Refused, _close, _failed, _host, validate_port
from .web import _tls, compare

DOCKER_SOCKET = "/var/run/docker.sock"
HA_URL = "http://homeassistant.local:8123"


def _http_failed(e: httpx.HTTPError) -> Result:
    if isinstance(e, httpx.TimeoutException):
        return Result(False, None, "timeout")
    cause: BaseException | None = e
    while cause is not None and not getattr(cause, "strerror", None):  # the OSError says it best
        cause = cause.__cause__ or cause.__context__
    why = getattr(cause, "strerror", None) or str(e) or type(e).__name__
    return Result(False, None, why[:120])


# --- Docker container -------------------------------------------------------------------
_CONTAINER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DOCKER_URL = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]+/?")


def validate_docker(cfg: dict) -> None:
    name = (cfg.get("container") or "").strip().removeprefix("/")
    if not _CONTAINER.fullmatch(name):
        raise ValueError("Container: use its name or ID, like nextcloud or 3f2a9c1b7d4e")
    cfg["container"] = name
    where = (cfg.get("docker_host") or DOCKER_SOCKET).strip()
    if where.startswith("tcp://"):  # how the Docker CLI writes it; the API is plain HTTP
        where = "http://" + where[6:]
    if not where.startswith("/") and not _DOCKER_URL.fullmatch(where):
        raise ValueError(
            "Docker: use the socket path, like /var/run/docker.sock, or a URL like http://192.168.1.20:2375"
        )
    cfg["docker_host"] = where.rstrip("/") if where.startswith("http") else where


async def check_docker(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """Ask the Docker Engine API about one container: GET /containers/{name}/json."""
    name = (cfg.get("container") or "").strip().removeprefix("/")
    where = (cfg.get("docker_host") or DOCKER_SOCKET).strip()
    if where.startswith("/"):
        client = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=where), base_url="http://docker")
    else:
        client = httpx.AsyncClient(base_url=where.replace("tcp://", "http://", 1), verify=_tls(True))
    t0 = time.monotonic()
    try:
        async with client:
            r = await client.get(f"/containers/{quote(name, safe='')}/json", timeout=timeout)
    except httpx.HTTPError as e:
        failed = _http_failed(e)
        return Result(False, None, f"can't reach Docker: {failed.msg}"[:120]) if failed.msg != "timeout" else failed
    ms = _ms(t0)
    if r.status_code == 404:
        return Result(False, ms, f"no container called {name}"[:120])
    if r.status_code != 200:
        return Result(False, ms, f"Docker API: HTTP {r.status_code}")
    try:
        state = r.json().get("State") or {}
    except (ValueError, AttributeError):
        return Result(False, ms, "Docker's answer isn't JSON")
    status = str(state.get("Status") or "stopped")
    if not state.get("Running"):
        code = state.get("ExitCode")
        return Result(False, ms, f"{status} (code {code})" if status == "exited" and code is not None else status)
    if state.get("Paused") or state.get("Restarting"):
        return Result(False, ms, "paused" if state.get("Paused") else "restarting")
    health = str((state.get("Health") or {}).get("Status") or "")
    if not health or health == "none":
        return Result(True, ms, "running")
    if health == "healthy":
        return Result(True, ms, "running, healthy")
    shown = "health check starting" if health == "starting" else health
    if cfg.get("require_healthy", True):
        return Result(False, ms, shown)
    return Result(True, ms, f"running, {shown}")


# --- Home Assistant entity --------------------------------------------------------------
_ENTITY = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")


def validate_homeassistant(cfg: dict) -> None:
    url = (cfg.get("url") or "").strip().rstrip("/")
    if not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", url):
        raise ValueError(f"Home Assistant URL: use the address you open it at, like {HA_URL}")
    cfg["url"] = url
    entity = (cfg.get("entity_id") or "").strip().lower()
    if not _ENTITY.fullmatch(entity):
        raise ValueError("Entity ID: use the domain and name, like sensor.ups_load")
    cfg["entity_id"] = entity


async def check_homeassistant(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """GET /api/states/{entity_id} with the long-lived token, then compare the state."""
    entity = (cfg.get("entity_id") or "").strip()
    headers = {"User-Agent": "MeshHound", "Authorization": f"Bearer {cfg.get('token') or ''}"}
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(
            verify=_tls(not cfg.get("ignore_tls")), timeout=timeout, follow_redirects=True, headers=headers
        ) as c:
            r = await c.get(f"{(cfg.get('url') or '').strip().rstrip('/')}/api/states/{entity}")
    except httpx.HTTPError as e:
        return _http_failed(e)
    ms = _ms(t0)
    if r.status_code == 401:
        return Result(False, ms, "401: check the token")
    if r.status_code == 404:
        return Result(False, ms, f"no entity {entity}")
    if r.status_code != 200:
        return Result(False, ms, f"HTTP {r.status_code}")
    try:
        doc = r.json()
        state, unit = str(doc["state"]), str((doc.get("attributes") or {}).get("unit_of_measurement") or "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return Result(False, ms, "Home Assistant's answer has no state")
    if state == "unavailable":
        return Result(False, ms, "unavailable")
    shown = f"{entity} = {state[:60]}{' ' + unit[:12] if unit else ''}"
    op, expected = cfg.get("operator") or "==", (cfg.get("expected") or "").strip()
    if not expected or compare(state, op, expected):  # blank: up whenever the entity is available
        return Result(True, ms, shown)
    return Result(False, ms, f"{shown}, expected {'' if op == '==' else op + ' '}{expected}"[:150])


# --- UPS through NUT ----------------------------------------------------------------
_UPS = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_VAR = re.compile(r'VAR (\S+) (\S+) "((?:[^"\\]|\\.)*)"')
NUT_ERRORS = {
    "UNKNOWN-UPS": "no UPS called {ups} on this server",
    "ACCESS-DENIED": "access denied: check the username and password",
    "DATA-STALE": "the UPS driver has stale data (lost contact with the UPS?)",
    "DRIVER-NOT-CONNECTED": "the UPS driver isn't running",
}
UPS_STATUS = {  # ups.status flags, in the order they're shown
    "OL": "on mains",
    "OB": "on battery",
    "LB": "low battery",
    "FSD": "forced shutdown",
    "RB": "replace battery",
    "OVER": "overloaded",
    "BYPASS": "on bypass",
    "OFF": "output off",
    "CAL": "calibrating",
    "CHRG": "charging",
    "TRIM": "trimming voltage",
    "BOOST": "boosting voltage",
}


def validate_nut(cfg: dict) -> None:
    validate_port(cfg)
    if not _UPS.fullmatch((cfg.get("ups") or "ups").strip()):
        raise ValueError("UPS name: letters, digits, dot, dash or underscore, like ups")
    for key, label in (("username", "Username"), ("password", "Password")):
        if any(c in (cfg.get(key) or "") for c in "\r\n\0"):
            raise ValueError(f"{label} can't contain line breaks")
    if (cfg.get("min_runtime") or 0) < 0:
        raise ValueError("Runtime: use 0 or more minutes")


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def _ask(r: asyncio.StreamReader, w: asyncio.StreamWriter, line: str) -> str:
    w.write(line.encode() + b"\n")
    await w.drain()
    answer = await r.readline()
    if not answer:
        raise Refused("upsd closed the connection")
    return answer.decode("utf-8", "replace").strip()


def _nut_error(answer: str, ups: str) -> Refused:
    code = answer.removeprefix("ERR ").split(" ")[0]
    return Refused(NUT_ERRORS.get(code, f"upsd: {answer[:60]}").format(ups=ups))


async def nut_vars(host: str, port: int, ups: str, user: str, password: str) -> dict[str, str]:
    """All of a UPS's variables from upsd (LIST VAR). The password is sent to upsd only, never logged."""
    r, w = await asyncio.open_connection(host, port)
    try:
        if user:
            for line in (f"USERNAME {_quoted(user)}", f"PASSWORD {_quoted(password)}"):
                if (answer := await _ask(r, w, line)).startswith("ERR"):
                    raise _nut_error(answer, ups)
        first = await _ask(r, w, f"LIST VAR {ups}")
        if first.startswith("ERR"):
            raise _nut_error(first, ups)
        if first != f"BEGIN LIST VAR {ups}":
            raise Refused(f"unexpected answer: {first[:60]}")
        found: dict[str, str] = {}
        for _ in range(2000):
            raw = await r.readline()
            if not raw:
                raise Refused("upsd closed the connection")
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("END LIST VAR"):
                break
            if m := _VAR.fullmatch(line):
                found[m.group(2)] = re.sub(r"\\(.)", r"\1", m.group(3))
        try:
            await asyncio.wait_for(_ask(r, w, "LOGOUT"), 1)
        except (OSError, TimeoutError, Refused):
            pass
        return found
    finally:
        await _close(w)


def _num(text: str | None) -> float | None:
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


async def check_nut(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    ups = (cfg.get("ups") or "ups").strip()
    t0 = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            v = await nut_vars(
                _host(cfg), int(cfg.get("port") or 3493), ups, cfg.get("username") or "", cfg.get("password") or ""
            )
    except (OSError, TimeoutError, Refused) as e:
        return _failed(e)
    ms = _ms(t0)
    flags = (v.get("ups.status") or "").split()
    if not flags:
        return Result(False, ms, "the UPS reports no status")
    parts = [UPS_STATUS[f] for f in UPS_STATUS if f in flags] or [f"status {' '.join(flags)[:30]}"]
    down = "LB" in flags or "FSD" in flags or ("OB" in flags and cfg.get("on_battery", True))
    if (charge := _num(v.get("battery.charge"))) is not None:
        parts.append(f"battery {charge:.0f}%")
    if (runtime := _num(v.get("battery.runtime"))) is not None:
        least = cfg.get("min_runtime") or 0
        parts.append(f"runtime {runtime // 60:.0f} min")
        if least and runtime < least * 60:
            down, parts[-1] = True, f"{parts[-1]} (below {least} min)"
    if (load := _num(v.get("ups.load"))) is not None:
        parts.append(f"load {load:.0f}%")
    return Result(not down, ms, ", ".join(parts)[:150])
