"""HTTP checks: the website monitor and the JSON query monitor, with the request options they share."""

from __future__ import annotations

import asyncio
import functools
import json
import re
import socket
import ssl
import time
from typing import Any

import httpx

from .. import plain
from . import Ctx, Field, Result, _ms
from .reach import family, mismatch, why_no_address

# the source address an HTTP check connects from when it must use one family (it binds no listening socket)
LOCAL = {socket.AF_INET: "0.0.0.0", socket.AF_INET6: "::"}  # nosec B104
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
OPERATORS = ("==", "!=", "<", "<=", ">", ">=", "contains")

# the request options both HTTP types offer
REQUEST_FIELDS = [
    Field("method", "Method", "select", "GET", options=METHODS),
    Field("headers", "Request headers (optional)", "textarea", help="One per line, for example Accept: text/plain"),
    Field("body", "Request body (optional)", "textarea"),
    Field(
        "body_encoding",
        "Body encoding",
        "select",
        "JSON",
        options=("JSON", "raw"),
        help="JSON sends Content-Type: application/json unless a header above sets one.",
    ),
    Field("auth", "Authentication", "select", "none", options=("none", "basic", "bearer")),
    Field("auth_user", "Username (basic authentication)"),
    Field("auth_password", "Password or token", "secret", help="Stored encrypted."),
    Field("max_ms", "Down if slower than (ms, 0 = off)", "int", 0),
]


def parse_headers(text: str) -> list[tuple[str, str]]:
    """'Name: value' lines -> pairs; blank lines are skipped. Raises ValueError naming the first bad line."""
    out = []
    for n, line in enumerate((text or "").splitlines(), 1):
        if not line.strip():
            continue
        name, sep, value = line.partition(":")
        name = name.strip()
        if not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise ValueError(f"Request headers: line {n} isn't 'Name: value'")
        out.append((name, value.strip()))
    return out


def validate_request(cfg: dict) -> None:
    """The checks the monitor form makes on the request options (clean_config calls it)."""
    parse_headers(cfg.get("headers") or "")
    if cfg.get("body") and cfg.get("body_encoding") == "JSON":
        try:
            json.loads(cfg["body"])
        except (ValueError, RecursionError):
            raise ValueError("Request body isn't valid JSON; fix it or choose raw") from None
    if (cfg.get("max_ms") or 0) < 0:
        raise ValueError("Down if slower than: use 0 or more")


def _status_ok(code: int, spec: str) -> bool:
    for part in (spec or "200-399").split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            if int(lo) <= code <= int(hi):
                return True
        elif part and int(part) == code:
            return True
    return False


@functools.cache
def _tls(verify: bool) -> ssl.SSLContext:
    """One TLS context for all HTTP checks, with or without certificate checks.

    A new HTTP client otherwise builds its own context and loads the CA bundle into it (about 1.4 MB of native
    memory each), so with many checks due at once the process grows by hundreds of megabytes. Contexts are safe to
    share: per-connection state lives in the connection, not the context.
    """
    return httpx.create_ssl_context(verify=verify)


async def _fetch(cfg: dict, timeout: float) -> tuple[httpx.Response | None, float | None, Result | None]:
    """Send the configured request: (response, ms, None), or (None, None, failed Result) when it couldn't."""
    headers = {"User-Agent": "MeshHound"}
    for name, value in parse_headers(cfg.get("headers") or ""):
        headers = {k: v for k, v in headers.items() if k.lower() != name.lower()} | {name: value}
    body = cfg.get("body") or ""
    if body and cfg.get("body_encoding", "JSON") == "JSON" and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/json"
    auth = None
    secret = cfg.get("auth_password") or ""
    if cfg.get("auth") == "basic":
        auth = httpx.BasicAuth(cfg.get("auth_user") or "", secret)
    elif cfg.get("auth") == "bearer":
        headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        headers["Authorization"] = f"Bearer {secret}"
    url = cfg["url"].strip()
    want = family(cfg)
    try:
        host = httpx.URL(url).host
    except httpx.InvalidURL:
        host = ""
    if why := mismatch(host, want):
        return None, None, Result(False, None, why)
    verify = _tls(not cfg.get("ignore_tls"))
    # binding the local end to 0.0.0.0 or :: makes httpx look up and connect to that family only
    one = {"transport": httpx.AsyncHTTPTransport(verify=verify, local_address=LOCAL[want])} if want else {}
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(
            verify=verify, timeout=timeout, follow_redirects=True, headers=headers, **one
        ) as c:
            r = await c.request(cfg.get("method") or "GET", url, content=body or None, auth=auth)
    except httpx.TimeoutException:
        return None, None, Result(False, None, "timeout")
    except httpx.HTTPError as e:
        why = await why_no_address(host, want) if isinstance(e, httpx.ConnectError) and want else None
        return None, None, Result(False, None, why or plain.explain(e, 120))
    ms = _ms(t0)
    if not _status_ok(r.status_code, cfg.get("status_codes", "")):
        return None, None, Result(False, ms, f"HTTP {r.status_code}")
    limit = cfg.get("max_ms") or 0
    if limit and ms > limit:
        return None, None, Result(False, ms, f"slow: {ms:.0f} ms (limit {limit} ms)")
    return r, ms, None


async def check_http(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    url = cfg["url"].strip()
    r, ms, failed = await _fetch(cfg, timeout)
    if failed:
        return failed
    kw = (cfg.get("keyword") or "").strip()
    if kw:
        found = kw in r.text
        if found == bool(cfg.get("keyword_invert")):
            return Result(False, ms, f"keyword {'found' if found else 'missing'}")
    days = int(cfg.get("tls_expiry_days") or 0)
    if days and url.startswith("https://") and not cfg.get("ignore_tls"):
        left = await _tls_days_left(url, timeout, family(cfg))
        if left is not None and left < days:
            return Result(False, ms, f"TLS cert expires in {left} days")
    return Result(True, ms, f"HTTP {r.status_code}")


async def _tls_days_left(url: str, timeout: float, family: int = 0) -> int | None:
    host = httpx.URL(url).host
    port = httpx.URL(url).port or 443
    try:
        _, w = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=_tls(True), server_hostname=host, family=family), timeout
        )
        cert = w.get_extra_info("peercert")
        w.close()
        exp = ssl.cert_time_to_seconds(cert["notAfter"])
        return int((exp - time.time()) // 86400)
    except Exception:
        return None


# --- JSON query -------------------------------------------------------------------
_KEY = re.compile(r"\s*([A-Za-z0-9_-]+|`[^`]+`)\s*")
_INDEX = re.compile(r"\s*\[\s*(-?\d{1,9})\s*\]\s*")


def parse_path(path: str) -> list[str | int]:
    """`data.items[0].status`, `$.data.status` or `` `odd key`.x `` -> keys and indexes; `$` alone is the whole
    document. The dotted and indexed subset of JSONata (what Uptime Kuma uses): no filters, functions or wildcards.
    """
    p = (path or "").strip()
    bad = ValueError(f"JSON path: can't read '{p[:40]}'; use keys and [index], like data.items[0].status")
    if p.startswith("$"):
        p = p[1:].lstrip()
        if p.startswith("."):
            p = p[1:]
        elif p and not p.startswith("["):  # `$name` is a JSONata variable or function
            raise bad
    steps: list[str | int] = []
    pos = 0
    while pos < len(p):
        if m := _INDEX.match(p, pos):
            steps.append(int(m.group(1)))
        else:
            if pos:  # a key after the first step needs its dot
                if p[pos] != ".":
                    raise bad
                pos += 1
            if not (m := _KEY.match(p, pos)):
                raise bad
            steps.append(m.group(1).strip("`"))
        pos = m.end()
    return steps


_MISSING = object()


def lookup(doc: Any, steps: list[str | int]) -> Any:
    for s in steps:
        found = (isinstance(s, int) and isinstance(doc, list) and -len(doc) <= s < len(doc)) or (
            isinstance(s, str) and isinstance(doc, dict) and s in doc
        )
        if found:
            doc = doc[s]
        else:
            return _MISSING
    return doc


def as_text(v: Any) -> str:
    if isinstance(v, bool) or v is None:
        return json.dumps(v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(",", ":"), ensure_ascii=False)
    return str(v)


def _number(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError, OverflowError):
        return None


def compare(value: Any, op: str, expected: str) -> bool:
    """Numbers compare as numbers when both sides are numbers; == and != otherwise compare the text."""
    if op == "contains":
        if isinstance(value, list):
            return any(as_text(v) == expected for v in value)
        return expected in as_text(value)
    a, b = _number(value), _number(expected)
    if op in ("==", "!="):
        same = a == b if a is not None and b is not None else as_text(value) == expected
        return same == (op == "==")
    if a is None or b is None:
        return False
    return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]


def validate_json_query(cfg: dict) -> None:
    validate_request(cfg)
    parse_path(cfg.get("json_path") or "")


async def check_json_query(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    try:
        steps = parse_path(cfg.get("json_path") or "")
    except ValueError as e:
        return Result(False, None, str(e))
    r, ms, failed = await _fetch(cfg, timeout)
    if failed:
        return failed
    try:
        doc = await asyncio.to_thread(json.loads, r.content) if len(r.content) > 65536 else r.json()
    except (ValueError, RecursionError):
        return Result(False, ms, "response isn't JSON")
    name = next((s for s in reversed(steps) if isinstance(s, str)), "value")[:30]
    value = lookup(doc, steps)
    if value is _MISSING:
        return Result(False, ms, f"{name} not found")
    op, expected = cfg.get("operator") or "==", (cfg.get("expected") or "").strip()
    shown = f"{name} = {as_text(value)[:60]}"
    if compare(value, op, expected):
        return Result(True, ms, shown)
    return Result(False, ms, f"{shown}, expected {'' if op == '==' else op + ' '}{expected}"[:150])
