"""Per-target message templates and digest times (T-312).

A target can replace the built-in alert text with its own Jinja template: title and body for Apprise, the short
text for the mesh. Templates run in Jinja's immutable sandbox with autoescaping off and only see the variables built
in core.alert_context, never a monitor's secrets. A template that fails while an alert goes out is skipped for the
built-in text, so a bad template never loses an alert.

The limits below stop templates that grow by accident (a huge repeat, a long loop). Only admins write templates.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from contextvars import ContextVar
from functools import lru_cache
from urllib.parse import urlsplit

from jinja2 import ChainableUndefined, StrictUndefined, TemplateSyntaxError
from jinja2.sandbox import ImmutableSandboxedEnvironment, SecurityError

from .db import loads
from .monitors import secret_fields

MAX_SOURCE = 1000  # characters in one template
MAX_OUTPUT = 4000  # characters one template may produce
MAX_RANGE = 200  # items range() may give
TIME_LIMIT = 0.5  # seconds one render may take
FIELDS = {"mesh": ("text_tpl",), "apprise": ("title_tpl", "body_tpl")}
_deadline: ContextVar[float] = ContextVar("deadline", default=0.0)


def _tick() -> None:
    if time.monotonic() > _deadline.get():
        raise SecurityError("the template took too long")


def _range(*args):
    r = range(*args)
    if len(r) > MAX_RANGE:
        raise SecurityError(f"range() is limited to {MAX_RANGE} items")
    for i in r:
        _tick()
        yield i


class _Env(ImmutableSandboxedEnvironment):
    intercepted_binops = frozenset({"*", "**"})

    def call_binop(self, context, operator, left, right):
        for x in (left, right):
            big_int = isinstance(x, int) and x.bit_length() > 256
            if big_int or (isinstance(x, str | list | tuple) and len(x) > MAX_OUTPUT):
                raise SecurityError("a value in the template is too large")
        if operator == "**" and isinstance(right, int | float) and abs(right) > 64:
            raise SecurityError("the power is too large")
        seq = [len(x) for x in (left, right) if isinstance(x, str | list | tuple)]
        num = [x for x in (left, right) if isinstance(x, int)]
        if operator == "*" and seq and num and seq[0] * num[0] > MAX_OUTPUT:
            raise SecurityError("the repeat is too large")
        return super().call_binop(context, operator, left, right)

    def call(self, context, obj, /, *args, **kwargs):
        _tick()
        if any(isinstance(a, int) and abs(a) > MAX_OUTPUT for a in (*args, *kwargs.values())):
            raise SecurityError("a number passed to a function is too large")
        return super().call(context, obj, *args, **kwargs)


def _env(undefined) -> _Env:
    env = _Env(autoescape=False, undefined=undefined, keep_trailing_newline=False)
    env.globals = {"range": _range}  # no cycler, joiner, namespace or lipsum: nothing a message needs
    return env


_ENVS = {False: _env(ChainableUndefined), True: _env(StrictUndefined)}  # unknown names render empty / are errors


@lru_cache(maxsize=64)
def _compile(src: str, strict: bool):
    return _ENVS[strict].from_string(src)


def render(src: str, ctx: dict, strict: bool = False) -> str:
    """The template's text. Raises on any error, or when it runs too long; the text is cut at MAX_OUTPUT."""
    token = _deadline.set(time.monotonic() + TIME_LIMIT)
    try:
        out, n = [], 0
        for chunk in _compile(src, strict).generate(**ctx):
            out.append(chunk)
            n += len(chunk)
            if n > MAX_OUTPUT:
                break
            _tick()
        return "".join(out)[:MAX_OUTPUT].strip()
    finally:
        _deadline.reset(token)


def why(e: BaseException) -> str:
    if isinstance(e, TemplateSyntaxError):
        return f"line {e.lineno}: {e.message}"
    if isinstance(e, TimeoutError):
        return "the template took too long"
    return f"{type(e).__name__}: {e}"[:200]


async def _render(src: str, ctx: dict, strict: bool = False) -> str:
    """Render in a worker thread, so a slow template never holds up the event loop."""
    return await asyncio.wait_for(asyncio.to_thread(render, src, ctx, strict), TIME_LIMIT * 4)


async def check(src: str, ctx: dict) -> str | None:
    """Why the template can't be saved (too long, a syntax error, an unknown name, a blocked call), or None."""
    if len(src) > MAX_SOURCE:
        return f"it is longer than {MAX_SOURCE} characters"
    if re.search(r"\d{5}", src):
        return "numbers of 5 or more digits aren't allowed"
    try:
        await _render(src, ctx, strict=True)
    except Exception as e:
        return why(e)
    return None


def cut(text: str, limit: int) -> str:
    """At most `limit` bytes of UTF-8, never splitting a character."""
    return text.encode()[:limit].decode(errors="ignore")


async def apply(
    kind: str, cfg: dict, ctx: dict, title: str | None, body: str, limit: int | None
) -> tuple[str | None, str, str | None]:
    """(title, body, problem): the target's templates over the built-in text. A template that fails or gives no
    text leaves the built-in text in its place and is named in `problem`. Mesh text is cut to `limit` bytes."""
    mesh = kind in ("mesh_channel", "mesh_dm")
    problem = None
    for key in FIELDS["mesh" if mesh else "apprise"]:
        src = cfg.get(key) or ""
        if not src.strip():
            continue
        try:
            out = await _render(src, ctx)
        except Exception as e:
            problem = f"{key[:-4]}: {why(e)}"
            continue
        if key == "title_tpl":
            title = out
        elif out:
            body = cut(out, limit) if mesh and limit else out
        else:
            problem = f"{key[:-4]}: the template gave no text"
    return title, body, problem


def monitor_vars(m: dict | None, name: str = "") -> dict:
    """What a template may know about a monitor. The address loses any user name, password, query or fragment."""
    if not m:
        return {"name": name, "type": "", "tags": [], "criticality": "", "url": "", "host": ""}
    cfg, hidden = loads(m.get("config")), set(secret_fields(m["type"]))
    addr = next((str(cfg[k]) for k in ("url", "host") if cfg.get(k) and k not in hidden), "")
    try:
        parts = urlsplit(addr if "://" in addr else "//" + addr)
        host = parts.hostname or ""
        url = parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment="").geturl()
    except ValueError:
        host = url = ""
    return {
        "name": m["name"],
        "type": m["type"],
        "tags": [t.strip() for t in (m.get("tags") or "").split(",") if t.strip()],
        "criticality": m.get("criticality") or "",
        "url": url if "://" in addr else "",
        "host": host,
    }


def clock(ts: float, tz: dt.tzinfo | None) -> str:
    return dt.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")


def last_slot(cfg: dict, now: float, tz: dt.tzinfo | None) -> float:
    """The latest digest time at or before `now`: each day at digest_at, or weekly on digest_day (0 = Monday)."""
    try:
        at = dt.time.fromisoformat(str(cfg.get("digest_at") or "08:00"))
        day = int(cfg.get("digest_day") or 0) % 7
    except ValueError:
        at, day = dt.time(8), 0
    today = dt.datetime.fromtimestamp(now, tz).date()
    for back in range(9):
        d = today - dt.timedelta(days=back)
        if cfg.get("digest_every") == "weekly" and d.weekday() != day:
            continue
        slot = dt.datetime.combine(d, at, tzinfo=tz).timestamp()
        if slot <= now:
            return slot
    return now
