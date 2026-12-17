"""Web GUI + JSON API (FastAPI, server-rendered Jinja pages, a little vanilla JS)."""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import ipaddress
import json
import logging
import os
import secrets
import shutil
import signal
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote, unquote, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from .. import (
    __version__,
    auth,
    backup,
    configfile,
    configio,
    i18n,
    maintenance,
    messages,
    mqtt_out,
    plain,
    totp,
    webpush,
)
from ..cli import remove_local_file
from ..configio import TARGET_KINDS, TARGET_MODES, seal_secrets
from ..core import CRIT_ORDER, MESH_KINDS, TRUSTED_KEY_RE, Hub, human_duration, preview
from ..db import DB, loads
from ..i18n import N_, _, ngettext
from ..kuma import import_backup
from ..monitors import HEX_RE, TYPES, clean_config, secret_fields
from ..radio import links
from ..radio.manager import RADIO_TYPES, valid_bumble_transport
from ..tz import describe as describe_zone
from ..tz import server_zone_name, valid_zone, zone_names
from ..vault import VaultError, mask_url
from . import api, charts, nodes, radio_manage, wizard
from .charts import sparkline
from .dashboard import group_monitors
from .rootpath import RootPathMiddleware, app_path, root_of

HERE = os.path.dirname(__file__)
log = logging.getLogger("meshhound.web")
COOKIE = "mh_session"
DEVICE = "mh_device"  # set at login; see auth.device_mark
CHAT_PER_HOUR = 30  # chat messages all accounts together may send over the mesh in an hour
PERSONAL_TEST_GAP = 60.0  # seconds between two tests of one account's personal target
PENDING = "mh_pending"  # the login waiting for its two-step code (T-313)
TWO_STEP_FREE = (
    "/account",
    "/account/2fa",
    "/account/sessions",
    "/logout",
)  # what an admin may still open before turning two-step on
AUDIT_SOURCES = ("admin", "auth", "account")
AUDIT_PAGE = 100


def _local_ts(value: str, zone) -> float:
    """Epoch seconds for a datetime-local value ("2026-12-20T02:00") read in the alert time zone."""
    try:
        when = dt.datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(_("Pick when the window starts.")) from None
    if zone is not None:
        when = when.replace(tzinfo=zone)
    return when.timestamp()  # a naive time is the server's local time


def clock(ts: float | None) -> Markup | str:
    """A timestamp as <time>: UTC text for pages without JavaScript; app.js rewrites it in the viewer's zone."""
    if not ts:
        return ""
    utc = time.gmtime(ts)
    return Markup('<time datetime="{}" data-ts="{}">{} UTC</time>').format(
        time.strftime("%Y-%m-%dT%H:%M:%SZ", utc), int(ts), time.strftime("%Y-%m-%d %H:%M:%S", utc)
    )


def mask_token(token: str) -> str:
    """The first four characters and dots: enough to tell tokens apart, not enough to use one."""
    return token[:4] + "•" * 8 if token else _("(none yet)")


def client_info(request: Request) -> tuple[str, str]:
    """The client's address (the real one behind a trusted proxy) and browser, to label a new session."""
    return (request.client.host if request.client else ""), request.headers.get("user-agent", "")


ERROR_TEXT = {
    400: (N_("That didn't work"), N_("The request wasn't understood. Reload the page and try again.")),
    403: (N_("Not for this account"), N_("Your account can't open this page. Ask the person who runs MeshHound.")),
    404: (N_("Page not found"), N_("There's nothing here. It may have been deleted, or the link is wrong.")),
    405: (N_("That didn't work"), N_("This page can't be used that way.")),
    500: (N_("Something went wrong"), N_("MeshHound hit an error. It's in the server log; try again in a moment.")),
}


def http_phrase(status: int) -> str:
    """Starlette's default detail for a status ("Not Found"), which a page replaces with friendlier words."""
    import http

    try:
        return http.HTTPStatus(status).phrase
    except ValueError:
        return ""


def jsonable_errors(exc: RequestValidationError) -> list:
    from fastapi.encoders import jsonable_encoder

    return jsonable_encoder(exc.errors())


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_https(request: Request) -> bool:
    """Served over HTTPS, directly or through a trusted proxy (the proxy middleware has already applied it)."""
    return request.url.scheme == "https"


def from_another_site(request: Request) -> bool:
    """A form post that a page on another website made the browser send (login CSRF).

    Browsers say where a request comes from in Sec-Fetch-Site; only "same-origin" and "none" (typed, bookmarked) are
    this site. Older browsers send only Origin, compared with the Host the request came to. Requests with neither
    come from scripts and tools, not from a browser on another site."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if not origin:
        return False
    if origin == "null":
        return True
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return origin.split("://", 1)[-1].lower() != host.lower()


def refused_from_another_site() -> HTMLResponse:
    text = _("This form was sent from another website, so it was refused. Open MeshHound's own page and try again.")
    return HTMLResponse(text, 403)


UPTIME_SPANS = ((N_("24 hours"), 1), (N_("7 days"), 7), (N_("30 days"), 30), (N_("90 days"), 90))
INCIDENT_LIMIT = 500  # rows on the incident timeline


class Redirect(Exception):
    def __init__(self, url: str, msg: str | None = None):
        self.url, self.msg = url, msg


def like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class LanguageMiddleware:
    """Serve each request in the instance's language (app.state.language), so `_()` in a handler translates."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        token = i18n.activate(scope["app"].state.language)
        try:
            await self.app(scope, receive, send)
        finally:
            i18n.deactivate(token)


def csv_cell(text: str) -> str:
    """Spreadsheets run a cell that starts like a formula; event text starts with a username, which anyone may pick."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def create_app(
    db_path: str,
    data_dir: str | None = None,
    start_hub: bool = True,
    forwarded_allow_ips: str = "127.0.0.1",
    tls_fingerprint: str | None = None,
    root_path: str = "",
    local_token: str | None = None,
    config_path: str | None = None,
) -> FastAPI:
    """The web app. `forwarded_allow_ips`: reverse proxies whose X-Forwarded-For/-Proto are believed, so the real
    client address and https show through (secure cookies, login throttling). `root_path`: serve under a sub-path
    such as /meshhound (already checked with rootpath.clean_root_path). `local_token`: the secret the command line
    sends to /api/local/reload (meshhound/cli.py); without one that endpoint refuses everything. `config_path`: the
    meshhound.yaml to apply (default: the one in the data folder, if there is one)."""
    data_dir = data_dir or os.path.dirname(os.path.abspath(db_path))
    yaml_path = config_path or configfile.default_path(data_dir)

    async def apply_config(app: FastAPI) -> None:
        """Apply meshhound.yaml again (the local reload, SIGHUP) and reload the monitors it changed."""
        for mid in await configfile.apply_file(app.state.db, yaml_path, bool(config_path)):
            await app.state.hub.reload_monitor(mid)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = DB(db_path)
        await db.open()
        try:
            await webpush.vapid_keys(db)  # made once, here, so pages only ever read them
        except VaultError as e:
            log.warning("browser push is unavailable: %s", e)
        await configfile.apply_file(db, yaml_path, bool(config_path))  # before the monitors start
        app.state.language = await db.get_setting("language") or i18n.DEFAULT
        hub = Hub(db, data_dir)
        app.state.db, app.state.hub = db, hub
        if start_hub:
            await hub.start()

        def on_hup() -> None:
            task = asyncio.ensure_future(apply_config(app))
            app.state.bg.add(task)  # keep a reference until it's done
            task.add_done_callback(app.state.bg.discard)

        loop, hup = asyncio.get_running_loop(), getattr(signal, "SIGHUP", None)
        try:  # `systemctl reload meshhound` / `kill -HUP`; only in the main thread on Unix
            loop.add_signal_handler(hup, on_hup)
        except (NotImplementedError, RuntimeError, ValueError, TypeError):
            hup = None
        yield
        if hup:
            loop.remove_signal_handler(hup)
        if start_hub:
            await app.state.hub.stop()  # a restore replaces the hub
        await app.state.db.close()
        if local_token:  # the command line then knows nothing is running here
            remove_local_file(data_dir)

    app = FastAPI(
        title="MeshHound", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.add_middleware(LanguageMiddleware)
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=forwarded_allow_ips)
    if root_path:
        app.add_middleware(RootPathMiddleware, root=root_path)
    app.state.tls_fingerprint = tls_fingerprint
    app.state.local_token = local_token
    app.state.bg = set()  # config re-applies started by SIGHUP
    app.state.personal_tests = {}  # user id -> when they last sent a test to their personal target
    app.state.start_hub = start_hub
    app.state.language = i18n.DEFAULT  # the `language` setting, read when the app starts (one per instance)
    app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
    tpl = Jinja2Templates(directory=os.path.join(HERE, "templates"))
    tpl.env.add_extension("jinja2.ext.i18n")
    tpl.env.policies["ext.i18n.trimmed"] = True  # {% trans %} blocks collapse whitespace, as babel.cfg extracts them
    tpl.env.install_gettext_callables(i18n.lookup, i18n.lookup_plural, newstyle=True)  # type: ignore[attr-defined]
    tpl.env.globals.update(
        lang=i18n.current,
        languages=i18n.available,
        js_words=lambda: {code: i18n.word(code) for code in i18n.WORDS},
        version=__version__,
        TYPES=TYPES,
        TARGET_KINDS=TARGET_KINDS,
        TARGET_MODES=TARGET_MODES,
        RADIO_TYPES=RADIO_TYPES,
        human_duration=human_duration,
    )
    tpl.env.filters["ago"] = lambda ts: (
        _("never") if not ts else _("%(duration)s ago", duration=human_duration(max(0, time.time() - ts)))
    )
    tpl.env.filters["word"] = i18n.word  # a stored code (up, sent, admin) as a word in the page's language
    tpl.env.filters["clock"] = clock

    @app.exception_handler(Redirect)
    async def _redir(request: Request, exc: Redirect):
        return go(exc.url, exc.msg)

    # Errors: JSON under /api/ (as before), a page everywhere else.
    async def error_response(request: Request, status: int, detail: Any) -> Response:
        if app_path(request.scope).startswith("/api/"):
            return JSONResponse({"detail": detail}, status)
        # a crash is answered outside LanguageMiddleware, so pick the language here too
        token = i18n.activate(request.app.state.language)
        try:
            title, default = ERROR_TEXT.get(status, (N_("Something went wrong"), N_("MeshHound couldn't do that.")))
            message = detail if isinstance(detail, str) and detail and detail != http_phrase(status) else _(default)
            try:
                u = await auth.session_user(db_(request), request.cookies.get(COOKIE))
            except Exception:  # the database may be the problem: show the page without the menu
                u = None
            r = page(request, "error.html", u, status=status, title=_(title), message=message)
        finally:
            i18n.deactivate(token)
        r.status_code = status
        return r

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        r = await error_response(request, exc.status_code, exc.detail)
        for k, v in (exc.headers or {}).items():
            r.headers[k] = v
        return r

    @app.exception_handler(RequestValidationError)
    async def _bad_input(request: Request, exc: RequestValidationError):
        if app_path(request.scope).startswith("/api/"):
            return JSONResponse({"detail": jsonable_errors(exc)}, 422)
        return await error_response(request, 400, _("Part of that address or form isn't valid."))

    @app.exception_handler(Exception)
    async def _crash(request: Request, exc: Exception):
        log.exception("error on %s %s", request.method, request.url.path)
        return await error_response(request, 500, "Internal Server Error")

    # --- helpers ------------------------------------------------------------------------------------
    def db_(request: Request) -> DB:
        return request.app.state.db

    def hub_(request: Request) -> Hub:
        return request.app.state.hub

    async def user(request: Request, role: str = "user", chat: bool = False) -> dict:
        db = db_(request)
        u = await auth.session_user(db, request.cookies.get(COOKIE))
        if u is None:
            where = app_path(request.scope)
            if where.startswith("/api/") and where != "/api/docs":  # scripts get 401, not the login page
                raise HTTPException(401, _("Log in, or send an API token"), headers={"WWW-Authenticate": "Bearer"})
            if not await db.one("SELECT id FROM users LIMIT 1"):
                raise Redirect("/setup")
            raise Redirect("/login?next=" + app_path(request.scope))
        if role == "admin" and u["role"] != "admin":
            raise HTTPException(403, _("Admins only"))
        if (
            u["role"] == "admin"
            and not u["totp_on"]
            and app_path(request.scope) not in TWO_STEP_FREE
            and await db.get_setting("admin_two_step")
        ):
            raise Redirect("/account#two-step", _("Admins here need two-step sign-in: turn it on to carry on."))
        if chat and not (u["can_chat"] or u["role"] == "admin"):
            raise HTTPException(403, _("Chat isn't enabled for your account"))
        return u

    async def reader(request: Request) -> dict:
        """A logged-in account, or (GET only) a read-only API token. Only /api/* GET routes and /metrics use it."""
        db = db_(request)
        u = await auth.session_user(db, request.cookies.get(COOKIE))
        if u is None and request.method in ("GET", "HEAD"):
            u = await auth.token_user(db, request.headers.get("authorization"))
        if u is None:
            raise HTTPException(401, _("Log in, or send an API token"), headers={"WWW-Authenticate": "Bearer"})
        if (
            u["id"] is not None and u["role"] == "admin" and not u["totp_on"] and await db.get_setting("admin_two_step")
        ):  # the same rule as pages: an admin session without two-step can't read anything yet
            raise HTTPException(403, _("Turn on two-step sign-in on your Account page first"))
        return u

    async def form(request: Request, u: dict | None) -> dict[str, Any]:
        f = await request.form()
        data = dict(f.multi_items())
        if u is not None and not secrets.compare_digest(str(data.get("csrf", "")), u["csrf"]):
            raise HTTPException(400, _("Form expired: reload the page and try again"))
        return data

    def page(request: Request, template: str, u: dict | None, /, **ctx) -> HTMLResponse:
        # positional-only, so a template variable can be called "name" (or "template")
        flash = unquote(request.cookies.get("mh_flash") or "") or None
        # paths in templates are the app's own ("/monitors/1"); links put `root` (the sub-path, T-406) in front
        base = {"user": u, "flash": flash, "path": app_path(request.scope), "root": root_of(request.scope)}
        resp = tpl.TemplateResponse(request, template, {**base, **ctx})
        if flash:
            resp.delete_cookie("mh_flash")
        return resp

    def go(url: str, msg: str | None = None) -> RedirectResponse:
        r = RedirectResponse(url, status_code=303)
        if msg:
            # cookies are latin-1 on the wire; quote so "…" and names with emoji survive
            r.set_cookie("mh_flash", quote(msg[:300]), max_age=30, httponly=True, samesite="lax")
        return r

    # --- setup / login --------------------------------------------------------------------------------
    @app.get("/setup", response_class=HTMLResponse)
    async def setup_page(request: Request):
        if await db_(request).one("SELECT id FROM users LIMIT 1"):
            return go("/login")
        return page(request, "setup.html", None)

    @app.post("/setup")
    async def setup_post(request: Request):
        db = db_(request)
        if from_another_site(request):
            return refused_from_another_site()
        if await db.one("SELECT id FROM users LIMIT 1"):
            return go("/login")
        f = await form(request, None)
        if f.get("password") != f.get("password2"):
            return page(request, "setup.html", None, error=_("The passwords don't match."), username=f.get("username"))
        try:
            uid = await auth.create_user(db, f.get("username", ""), f.get("password", ""), "admin")
        except ValueError as e:
            return page(request, "setup.html", None, error=str(e), username=f.get("username"))
        await db.log("auth", f"admin account '{f.get('username')}' created")
        await db.set_setting("setup_step", "radio")
        r = go("/setup/radio", _("Welcome! A few quick steps to finish setting up. Skip any of them."))
        return await logged_in(
            request, r, await auth.new_session(db, uid, *client_info(request)), f.get("username", "").strip()
        )

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        if not await db_(request).one("SELECT id FROM users LIMIT 1"):
            return go("/setup")
        return page(request, "login.html", None, next=request.query_params.get("next", "/"))

    @app.post("/login")
    async def login_post(request: Request):
        db = db_(request)
        if from_another_site(request):
            return refused_from_another_site()
        f = await form(request, None)
        ip = request.client.host if request.client else "?"  # the real client behind a trusted proxy (T-210)
        name = str(f.get("username", ""))
        known = request.cookies.get(DEVICE) == await auth.device_mark(db, name)
        wait = await auth.login_wait(db, ip, name, known)
        if wait:
            minutes = max(1, round(wait / 60))
            return page(
                request,
                "login.html",
                None,
                error=ngettext(
                    "Too many wrong passwords: wait %(num)s minute.",
                    "Too many wrong passwords: wait %(num)s minutes.",
                    minutes,
                ),
                next="/",
            )
        u = await auth.authenticate(db, name, f.get("password", ""))
        # a password typed into the username box must not end up in the log: name only accounts that exist
        who = (
            f"'{name.strip()[:40]}'"
            if await db.one("SELECT id FROM users WHERE username=?", (name.strip(),))
            else ("an unknown username")
        )
        if u is None and await auth.login_failed(db, ip, name):
            await db.log("auth", f"too many wrong passwords for {who}: locked for up to 15 minutes", "warn")
        nxt = f.get("next") or "/"
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        if u is None:
            await db.log("auth", f"failed login for {who} from {ip}", "warn")
            return page(request, "login.html", None, error=_("Wrong username or password."), next=nxt)
        if u["totp_on"]:  # the failure counts stay until the code is right too, so a known password can't reset them
            r = go("/login/code")
            r.set_cookie(
                PENDING,
                await auth.new_pending(db, u["id"], nxt),
                max_age=auth.PENDING_SECONDS,
                httponly=True,
                samesite="lax",
                secure=is_https(request),
            )
            return r
        await auth.login_succeeded(db, ip, name)
        return await logged_in(request, go(nxt), await auth.new_session(db, u["id"], *client_info(request)), name)

    async def logged_in(request: Request, r: Response, token: str, username: str) -> Response:
        r.set_cookie(
            COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=is_https(request)
        )
        mark = await auth.device_mark(db_(request), username)  # this browser may log in even while the name is locked
        r.set_cookie(DEVICE, mark, max_age=365 * 86400, httponly=True, samesite="lax", secure=is_https(request))
        return r

    @app.get("/login/code", response_class=HTMLResponse)
    async def login_code_page(request: Request):
        if not await auth.pending_user(db_(request), request.cookies.get(PENDING)):
            return go("/login", _("Log in again: the code wasn't entered within 5 minutes."))
        return page(request, "login.html", None, code=True)

    @app.post("/login/code")
    async def login_code(request: Request):
        db = db_(request)
        if from_another_site(request):
            return refused_from_another_site()
        f = await form(request, None)
        p = await auth.pending_user(db, request.cookies.get(PENDING))
        if p is None:
            return go("/login", _("Log in again: the code wasn't entered within 5 minutes."))
        ip = request.client.host if request.client else "?"
        known = request.cookies.get(DEVICE) == await auth.device_mark(db, p["username"])
        wait = await auth.login_wait(db, ip, p["username"], known)
        if wait:
            minutes = max(1, round(wait / 60))
            error = ngettext(
                "Too many wrong codes: wait %(num)s minute.", "Too many wrong codes: wait %(num)s minutes.", minutes
            )
            return page(request, "login.html", None, code=True, error=error)
        used = await auth.check_code(db, p["id"], str(f.get("code", "")))
        if used is None:
            if await auth.login_failed(db, ip, p["username"]):
                await db.log("auth", f"too many wrong codes for '{p['username']}': locked for up to 15 minutes", "warn")
            await db.log("auth", f"wrong two-step code for '{p['username']}' from {ip}", "warn")
            return page(request, "login.html", None, code=True, error=_("That code isn't right, or was already used."))
        await db.execute("DELETE FROM login_pending WHERE token=?", (p["token"],))
        await auth.login_succeeded(db, ip, p["username"])
        if used == "recovery":
            left = len(json.loads((await db.one("SELECT recovery FROM users WHERE id=?", (p["id"],)))["recovery"]))
            await db.log("auth", f"{p['username']} logged in with a recovery code ({left} left)", "warn")
        r = await logged_in(
            request, go(p["next"]), await auth.new_session(db, p["id"], *client_info(request)), p["username"]
        )
        r.delete_cookie(PENDING)
        return r

    @app.post("/logout")
    async def logout(request: Request):
        u = await user(request)
        await form(request, u)
        await auth.end_session(db_(request), u["token"])
        r = go("/login")
        r.delete_cookie(COOKIE)
        return r

    # --- dashboard ------------------------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        u = await user(request)
        hub = hub_(request)
        # grouping by tag is a per-browser choice: a link sets it, a cookie remembers it, no JavaScript needed
        choice = request.query_params.get("groups")
        grouped = (choice or request.cookies.get("mh_groups", "on")) != "off"
        monitors = await hub.dashboard()
        for i, m in enumerate(monitors):
            m["pos"] = i
        r = page(
            request,
            "dashboard.html",
            u,
            monitors=monitors,
            groups=group_monitors(monitors, grouped),
            grouped=grouped,
            radio=hub.radio.status(),
            outage=await hub.internet_down(),
            setup=await setup_banner(request, u),
        )
        if choice in ("on", "off"):
            r.set_cookie("mh_groups", choice, max_age=365 * 86400, httponly=True, samesite="lax")
        return r

    def posted_ids(values: list) -> list[int]:
        """Monitor ids from a form, in order, once each; anything that isn't a whole number is refused."""
        ids: list[int] = []
        for v in values:
            for part in (p.strip() for p in str(v).split(",")):
                if not part:
                    continue
                if not (part.isascii() and part.isdigit()) or len(part) > 9:
                    raise HTTPException(400, _("Monitor ids must be whole numbers."))
                ids.append(int(part))
                if len(ids) > 10000:
                    raise HTTPException(400, _("Too many monitors."))
        return list(dict.fromkeys(ids))

    async def setup_banner(request: Request, u: dict) -> str | None:
        """The wizard step to resume, while an admin hasn't finished or hidden it."""
        step = await db_(request).get_setting("setup_step")
        return step if u["role"] == "admin" and step in wizard.STEPS[:-1] else None

    @app.post("/monitors/order")
    async def monitors_order(request: Request):
        """Save the dashboard's custom order (T-310): ids in order; unknown ids are skipped."""
        u = await user(request, "admin")
        await form(request, u)
        db = db_(request)
        ids = posted_ids((await request.form()).getlist("ids"))
        known = {r["id"] for r in await db.all("SELECT id FROM monitors")}
        ids = [i for i in ids if i in known]
        if ids:
            await db.conn.executemany(
                "UPDATE monitors SET position=? WHERE id=?", [(n, i) for n, i in enumerate(ids, start=1)]
            )
            await db.conn.commit()
            await db.log("admin", f"{u['username']} rearranged the dashboard")
        return JSONResponse({"ok": True, "saved": len(ids)})

    @app.post("/monitors/bulk")
    async def monitors_bulk(request: Request):
        """Pause or resume the ticked monitors (T-310); a plain form, so it works without JavaScript."""
        u = await user(request, "admin")
        data = await form(request, u)
        action = data.get("action")
        if action not in ("pause", "resume"):
            raise HTTPException(400, _("Choose pause or resume."))
        db, hub = db_(request), hub_(request)
        ids = posted_ids((await request.form()).getlist("id"))
        mons = [m for m in await db.all("SELECT id, name FROM monitors ORDER BY name COLLATE NOCASE") if m["id"] in ids]
        if not mons:
            return go("/", _("Tick at least one monitor first."))
        for m in mons:
            await db.execute("UPDATE monitors SET paused=? WHERE id=?", (int(action == "pause"), m["id"]))
            await hub.reload_monitor(m["id"])
        names = ", ".join(f"'{m['name']}'" for m in mons)
        await db.log("admin", f"{u['username']} {action}d {len(mons)} monitor{'s' * (len(mons) != 1)}: {names}"[:1000])
        if action == "pause":
            return go("/", ngettext("Paused %(num)s monitor.", "Paused %(num)s monitors.", len(mons)))
        return go("/", ngettext("Resumed %(num)s monitor.", "Resumed %(num)s monitors.", len(mons)))

    @app.get("/api/status", summary="Everything the dashboard shows: monitors, radio and outage mode")
    async def api_status(request: Request):
        await reader(request)
        hub = hub_(request)
        mons = await hub.dashboard()
        return {
            "version": __version__,
            "outage": await hub.internet_down(),
            "radio": hub.radio.status(),
            "monitors": [
                {
                    k: m[k]
                    for k in (
                        "id",
                        "name",
                        "type",
                        "status",
                        "since",
                        "last_check",
                        "last_ms",
                        "last_msg",
                        "uptime24",
                        "avg_ms",
                        "bars",
                        "criticality",
                        "paused",
                        "maintenance",
                    )
                }
                for m in mons
            ],
        }

    # --- monitors -------------------------------------------------------------------------------------
    async def monitor_form_ctx(request, u, m=None, mtype=None, error=None, values=None):
        others = await db_(request).all("SELECT id, name FROM monitors ORDER BY name COLLATE NOCASE")
        if m:
            others = [o for o in others if o["id"] != m["id"]]
        return page(
            request,
            "monitor_edit.html",
            u,
            m=m,
            mtype=mtype or (m or {}).get("type") or "http",
            others=others,
            error=error,
            values=values or (loads(m["config"]) if m else {}),
            saved_secrets=saved_secrets(m),
        )

    def saved_secrets(m: dict | None) -> set[str]:
        """Secret settings that already hold a value, so the form can say "saved" without showing it."""
        if not m:
            return set()
        cfg = loads(m["config"])
        return {name for name in secret_fields(m["type"]) if cfg.get(name)}

    @app.get("/monitors/new", response_class=HTMLResponse)
    async def monitor_new(request: Request):
        u = await user(request, "admin")
        mtype = request.query_params.get("type", "http")
        if mtype not in TYPES:
            mtype = "http"
        spec = TYPES[mtype]
        start = {k: spec[f"default_{k}"] for k in ("interval", "timeout") if f"default_{k}" in spec}
        return await monitor_form_ctx(request, u, mtype=mtype, values=start or None)

    def node_key_for_password(request: Request, node: str) -> str:
        """A repeater password only ever goes to a node set by key, so a name typed on the form is swapped for the
        full key of the one saved contact with that name. Raises ValueError, in words for the form, otherwise."""
        node = node.strip()
        contacts = hub_(request).radio.contacts() or {}
        if HEX_RE.fullmatch(node.lower()):
            hits = [k for k in contacts if k.lower().startswith(node.lower())]
            if len(hits) == 1:
                return hits[0].lower()
            if len(node) >= 12:  # the check says what's wrong if it still doesn't match
                return node.lower()
            raise ValueError(_("Enter at least the first 12 characters of the node's public key."))
        hits = [k for k, c in contacts.items() if (c.get("adv_name") or "").strip().lower() == node.lower()]
        if len(hits) == 1:
            return hits[0].lower()
        if not contacts:
            raise ValueError(_("Connect the radio first, or enter the node's public key (shown on the Nodes page)."))
        if hits:
            raise ValueError(
                _("%(n)s nodes are called %(name)s: enter the public key of the right one.", n=len(hits), name=node)
            )
        raise ValueError(_("No node called %(name)s is saved on the radio: enter its public key.", name=node))

    async def save_monitor(request: Request, u: dict, mid: int | None):
        db = db_(request)
        f = await form(request, u)
        mtype = f.get("type", "")
        m = await db.one("SELECT * FROM monitors WHERE id=?", (mid,)) if mid else None
        if mtype not in TYPES:
            raise HTTPException(400, _("Unknown monitor type"))
        try:
            name = (f.get("name") or "").strip()
            if not name:
                raise ValueError(_("Name is required"))
            cfg = clean_config(mtype, f)
            seal_secrets(db, mtype, cfg, m)
            if mtype == "mesh_repeater" and cfg.get("password"):
                cfg["node"] = node_key_for_password(request, cfg.get("node") or "")
            interval, retries, timeout = configio.timing(mtype, f)
            dep = int(f["depends_on"]) if f.get("depends_on") else None
            if dep is not None and dep == mid:
                raise ValueError(_("A monitor can't depend on itself"))
        except ValueError as e:
            values = {k: v for k, v in f.items() if k not in secret_fields(mtype)}  # never echo a typed password
            return await monitor_form_ctx(request, u, m=m, mtype=mtype, error=str(e), values=values)
        crit = configio.criticality(f.get("criticality"))
        tags = ",".join(t.strip() for t in (f.get("tags") or "").split(",") if t.strip())
        if mid:
            token = m["push_token"] or (secrets.token_urlsafe(16) if mtype == "push" else None)
            await db.execute(
                "UPDATE monitors SET name=?, type=?, config=?, interval=?, retries=?, timeout=?, "
                "criticality=?, tags=?, depends_on=?, push_token=? WHERE id=?",
                (name, mtype, json.dumps(cfg), interval, retries, timeout, crit, tags, dep, token, mid),
            )
            await db.log("admin", f"{u['username']} edited monitor '{name}'")
            await hub_(request).reload_monitor(mid)
        else:
            mid = await insert_monitor(request, u, name, mtype, cfg, interval, retries, timeout, crit, tags, dep)
        return go(f"/monitors/{mid}", _("Saved."))

    async def insert_monitor(
        request, u, name, mtype, cfg, interval=60, retries=0, timeout=10.0, crit="normal", tags="", dep=None
    ) -> int:
        db = db_(request)
        mid = await configio.insert_monitor(db, name, mtype, cfg, interval, retries, timeout, crit, tags, dep)
        await db.log("admin", f"{u['username']} added monitor '{name}'")
        await hub_(request).reload_monitor(mid)
        return mid

    @app.post("/monitors/new")
    async def monitor_create(request: Request):
        return await save_monitor(request, await user(request, "admin"), None)

    @app.get("/monitors/{mid}", response_class=HTMLResponse)
    async def monitor_detail(request: Request, mid: int):
        u = await user(request)
        db = db_(request)
        m = await db.one(
            "SELECT m.*, s.status, s.since, s.last_check, s.last_ms, s.last_msg FROM monitors m "
            "LEFT JOIN monitor_state s ON s.monitor_id=m.id WHERE m.id=?",
            (mid,),
        )
        if not m:
            raise HTTPException(404)
        results = await db.all("SELECT * FROM results WHERE monitor_id=? ORDER BY ts DESC LIMIT 60", (mid,))
        incidents = await db.all("SELECT * FROM incidents WHERE monitor_id=? ORDER BY started DESC LIMIT 20", (mid,))
        hub = hub_(request)
        uptime = [(label, (await hub.uptime(days * 86400, mid)).get(mid, (None, None))) for label, days in UPTIME_SPANS]
        dep = await db.one("SELECT id, name FROM monitors WHERE id=?", (m["depends_on"],)) if m["depends_on"] else None
        health, sparks = None, []
        if m["type"] == "mesh_repeater":
            rows = await db.all(
                "SELECT * FROM node_stats WHERE monitor_id=? AND ts > ? ORDER BY ts LIMIT 2000",
                (mid, time.time() - 7 * 86400),
            )
            health = rows[-1] if rows else None
            if health and health["telemetry"]:
                health["readings"] = json.loads(health["telemetry"])
            sparks = [
                c
                for c in (
                    sparkline(rows, "battery_mv", _("Battery"), "V", scale=0.001),
                    sparkline(rows, "noise_floor", _("Noise floor"), "dBm"),
                    sparkline(rows, "airtime_pct", _("Airtime"), "%"),
                )
                if c
            ]
        rng = charts.pick_range(request.query_params.get("range"))
        base = str(request.base_url).rstrip("/")
        return page(
            request,
            "monitor.html",
            u,
            m=m,
            cfg=loads(m["config"]),
            results=results,
            incidents=incidents,
            muted=(m.get("muted_until") or 0) > time.time(),
            uptime=uptime,
            dep=dep,
            health=health,
            charts=sparks,
            rng=rng,
            ranges=charts.RANGES,
            **await monitor_charts(db, m, rng),
            # the push URL holds a write credential: admins only
            push_url=f"{base}/api/push/{m['push_token']}" if m["push_token"] and u["role"] == "admin" else None,
        )

    async def monitor_charts(db: DB, m: dict, rng: str) -> dict:
        """Response time chart, its summary and the uptime bars for one range (T-309)."""
        _label, span, bar_size = charts.RANGES[rng]
        now = time.time()
        hour_end = int(now // 3600 + 1) * 3600  # the end of the current hour
        if rng == "24h":  # raw checks, kept raw_retention_days
            size = span // charts.MAX_POINTS
            t0, t1 = now - span, now
            slots = await charts.raw_slots(db, m["id"], t0, size)
        else:  # hourly summaries, kept retention_days
            size = charts.hourly_size(span)
            t0, t1 = hour_end - span, hour_end
            slots = await charts.hourly_slots(db, m["id"], t0, size, charts.MAX_POINTS + 1)
        chart = charts.response_chart(slots, t0, t1, gap=2.5 * max(size, m["interval"] or 0))
        n_bars = span // bar_size
        bar_t0 = hour_end - n_bars * bar_size
        bar_slots = await charts.hourly_slots(db, m["id"], bar_t0, bar_size, n_bars)
        p = await charts.p95(db, m["id"], t0, sum(s.ms_n for s in slots)) if rng == "24h" else None
        return {
            "chart": chart,
            "p95": None if p is None else round(p),
            "span": (t0, t1),
            "bars": charts.uptime_bars(bar_slots, bar_t0, bar_size, n_bars),
        }

    @app.get("/incidents", response_class=HTMLResponse)
    async def incidents_page(request: Request):
        u = await user(request)
        db = db_(request)
        rng = charts.pick_range(request.query_params.get("range"), "7d")
        t1 = time.time()
        t0 = t1 - charts.RANGES[rng][1]
        # newest first; an incident counts when any of it falls in the range. Each part reads its own index.
        rows = await db.all(
            "SELECT i.*, m.name FROM incidents i JOIN monitors m ON m.id=i.monitor_id WHERE i.id IN ("
            "SELECT id FROM incidents WHERE started >= ? UNION ALL SELECT id FROM incidents WHERE ended >= ? "
            "UNION ALL SELECT id FROM incidents WHERE ended IS NULL) ORDER BY i.started DESC LIMIT ?",
            (t0, t0, INCIDENT_LIMIT + 1),
        )
        return page(
            request,
            "incidents.html",
            u,
            rng=rng,
            ranges=charts.RANGES,
            incidents=rows[:INCIDENT_LIMIT],
            more=len(rows) > INCIDENT_LIMIT,
            lanes=charts.swimlanes(rows, t0, t1),
            span=(t0, t1),
        )

    @app.get("/monitors/{mid}/edit", response_class=HTMLResponse)
    async def monitor_edit(request: Request, mid: int):
        u = await user(request, "admin")
        m = await db_(request).one("SELECT * FROM monitors WHERE id=?", (mid,))
        if not m:
            raise HTTPException(404)
        mtype = request.query_params.get("type")
        return await monitor_form_ctx(request, u, m=m, mtype=mtype if mtype in TYPES else None)

    @app.post("/monitors/{mid}/edit")
    async def monitor_update(request: Request, mid: int):
        u = await user(request, "admin")
        m = await db_(request).one("SELECT id, managed FROM monitors WHERE id=?", (mid,))
        if not m:
            raise HTTPException(404)
        if m["managed"]:
            await form(request, u)
            return go(f"/monitors/{mid}", _(configfile.NOTE))
        return await save_monitor(request, u, mid)

    @app.post("/monitors/{mid}/{action}")
    async def monitor_action(request: Request, mid: int, action: str):
        u = await user(request, "admin")
        data = await form(request, u)
        db, hub = db_(request), hub_(request)
        m = await db.one("SELECT * FROM monitors WHERE id=?", (mid,))
        if not m:
            raise HTTPException(404)
        if action == "ack":
            done = await hub.ack(mid, u["username"])
            return go(f"/monitors/{mid}", _("Acknowledged.") if done else _("%(name)s isn't down.", name=m["name"]))
        if action == "mute":
            hours = int(data["hours"]) if str(data.get("hours", "")).isdigit() else 0
            if not 1 <= hours <= 168:
                return go(f"/monitors/{mid}", _("Mute for 1 to 168 hours."))
            await hub.mute(mid, hours * 3600, u["username"])
            return go(f"/monitors/{mid}", _("Muted for %(hours)s h.", hours=hours))
        if action == "unmute":
            await hub.mute(mid, 0, u["username"])
            return go(f"/monitors/{mid}", _("Unmuted."))
        if action == "delete" and m["managed"]:
            return go(f"/monitors/{mid}", _(configfile.NOTE))
        if action == "delete":
            await db.execute("DELETE FROM monitors WHERE id=?", (mid,))
            await hub.reload_monitor(mid)
            await hub.reload_maintenance()  # its own windows went with it
            await db.log("admin", f"{u['username']} deleted monitor '{m['name']}'")
            return go("/", _("Deleted %(name)s.", name=m["name"]))
        if action in ("pause", "resume"):
            await db.execute("UPDATE monitors SET paused=? WHERE id=?", (int(action == "pause"), mid))
            await hub.reload_monitor(mid)
            await db.log("admin", f"{u['username']} {action}d monitor '{m['name']}'")
            return go(f"/monitors/{mid}", _("Paused.") if action == "pause" else _("Resumed."))
        if action == "check":
            hub.check_now(mid)
            return go(f"/monitors/{mid}", _("Checking now…"))
        raise HTTPException(404)

    # --- maintenance windows (T-302) ----------------------------------------------------------------
    @app.get("/maintenance", response_class=HTMLResponse)
    async def maintenance_page(request: Request):
        u = await user(request)
        db, hub = db_(request), hub_(request)
        now = time.time()
        windows = await db.all(
            "SELECT w.*, m.name AS monitor_name FROM maintenance w LEFT JOIN monitors m ON m.id=w.monitor_id "
            "ORDER BY w.starts IS NULL, w.starts, w.id"
        )
        for w in windows:
            w["when"] = maintenance.describe(w)
            w["active"] = maintenance.is_active(w, now, hub._maint_tz)
            w["over"] = maintenance.is_over(w, now)
        tags = sorted(
            {t.strip() for r in await db.all("SELECT tags FROM monitors") for t in r["tags"].split(",") if t.strip()}
        )
        s = await db.settings()
        return page(
            request,
            "maintenance.html",
            u,
            windows=windows,
            monitors=await db.all("SELECT id, name FROM monitors ORDER BY name COLLATE NOCASE"),
            tags=tags,
            days=maintenance.DAYS,
            day_names=maintenance.DAY_NAMES,
            zone=describe_zone(s.get("time_zone", "")),
        )

    @app.post("/maintenance/new")
    async def maintenance_new(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db, hub = db_(request), hub_(request)
        name = (f.get("name") or "").strip()[:80]
        scope = f.get("scope") or "all"
        monitor_id, tag = None, ""
        try:
            if not name:
                raise ValueError(_("Give the window a name, for example Router firmware update."))
            if scope.startswith("monitor:"):
                monitor_id = int(scope.split(":", 1)[1])
                if not await db.one("SELECT id FROM monitors WHERE id=?", (monitor_id,)):
                    raise ValueError(_("That monitor no longer exists."))
            elif scope.startswith("tag:"):
                tag = scope.split(":", 1)[1].strip()[:40]
            if f.get("kind") == "weekly":
                days = ",".join(d for d in maintenance.DAYS if f.get(f"day_{d}") == "on")
                if not days:
                    raise ValueError(_("Pick at least one day."))
                start, end = (f.get("start_time") or "").strip(), (f.get("end_time") or "").strip()
                maintenance.parse_hhmm(start), maintenance.parse_hhmm(end)
                row = (None, None, days, start, end)
            else:
                zone = hub._maint_tz
                starts = _local_ts(f.get("starts") or "", zone)
                ends = starts + 60 * max(1, min(7 * 24 * 60, int(f.get("minutes") or 60)))
                row = (starts, ends, "", "", "")
        except ValueError as e:
            return go("/maintenance", str(e) or _("Check the times."))
        await db.execute(
            "INSERT INTO maintenance(name, starts, ends, days, start_time, end_time, monitor_id, tag, created) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (name, *row, monitor_id, tag, time.time()),
        )
        await hub.reload_maintenance()
        await db.log("admin", f"{u['username']} added maintenance window '{name}'")
        return go("/maintenance", _("Added %(name)s.", name=name))

    @app.post("/maintenance/{wid}/{action}")
    async def maintenance_action(request: Request, wid: int, action: str):
        u = await user(request, "admin")
        await form(request, u)
        db, hub = db_(request), hub_(request)
        w = await db.one("SELECT * FROM maintenance WHERE id=?", (wid,))
        if not w or action not in ("delete", "end"):
            raise HTTPException(404)
        if action == "end" and w["starts"] is not None:
            await db.execute("UPDATE maintenance SET ends=? WHERE id=?", (min(w["ends"], time.time()), wid))
            msg = _("Ended %(name)s.", name=w["name"])
        else:
            await db.execute("DELETE FROM maintenance WHERE id=?", (wid,))
            msg = _("Deleted %(name)s.", name=w["name"])
        await hub.reload_maintenance()
        await db.log(
            "admin", f"{u['username']}: maintenance window '{w['name']}' {action}{'ed' if action == 'end' else 'd'}"
        )
        return go("/maintenance", msg)

    # --- push + webhook API (token auth, no session) -------------------------------------------------
    @app.get("/api/push/{token}", summary="Push monitor heartbeat (?status=down&msg=... for a failure)")
    @app.post("/api/push/{token}", summary="Push monitor heartbeat (?status=down&msg=... for a failure)")
    async def api_push(request: Request, token: str):
        db, hub = db_(request), hub_(request)
        m = await db.one("SELECT * FROM monitors WHERE push_token=? AND type='push'", (token,))
        if not m:
            return JSONResponse({"ok": False, "msg": _("unknown push token")}, 404)
        status = request.query_params.get("status", "up").lower()
        if status == "down":
            from ..monitors import Result

            await hub.record(m, Result(False, None, (request.query_params.get("msg") or "reported down")[:120]))
        else:
            hub.push(m["id"])
        return {"ok": True}

    @app.post("/api/notify", summary="Send a message to the mesh targets (X-MeshHound-Token: the webhook token)")
    async def api_notify(request: Request):
        db = db_(request)
        if "token" in request.query_params:  # a token in the address ends up in proxy and server logs
            return JSONResponse(
                {"ok": False, "msg": _("send the token in the X-MeshHound-Token header, not in the address")}, 401
            )
        token = request.headers.get("x-meshhound-token") or ""
        want = await db.get_setting("webhook_token") or ""
        if not want or not secrets.compare_digest(token, want):
            return JSONResponse({"ok": False, "msg": _("bad token")}, 401)
        ctype = request.headers.get("content-type", "")
        try:
            if "json" in ctype:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError
            elif "form" in ctype:
                body = dict(await request.form())
            else:
                body = {"text": (await request.body()).decode("utf-8", "replace")}
            text = str(body.get("text") or body.get("message") or body.get("msg") or "").strip()
            target = int(body["target"]) if body.get("target") not in (None, "") else None
        except (ValueError, TypeError):
            return JSONResponse({"ok": False, "msg": _('send JSON like {"text": "..."}')}, 400)
        if not text:
            return JSONResponse({"ok": False, "msg": _("no text")}, 400)
        n = await hub_(request).webhook_message(text[:1000], target)
        await db.log("webhook", f"message queued for {n} target(s)")
        return {"ok": True, "targets": n}

    # --- alerts: targets + settings -------------------------------------------------------------------
    @app.get("/alerts", response_class=HTMLResponse)
    async def alerts_page(request: Request):
        return await alerts_view(request, await user(request, "admin"), None)

    async def alerts_view(request: Request, u: dict, reveal: int | None):
        db = db_(request)
        targets = await db.all("SELECT * FROM targets WHERE owner IS NULL ORDER BY id")
        personal = await db.all(
            "SELECT t.id, u.username FROM targets t JOIN users u ON u.id=t.owner ORDER BY u.username COLLATE NOCASE"
        )
        for t in targets:
            t["cfg"] = loads(t["config"])
            if t["kind"] == "apprise":
                try:
                    url = db.vault.open(t["cfg"].get("url", ""))
                    t["masked"] = mask_url(url) if url else ""
                    t["url"] = url if reveal == t["id"] else ""
                except VaultError:
                    t["masked"], t["url"] = _("can't be read: enter it again"), ""
        outbox = await db.all(
            "SELECT o.*, t.name tname FROM outbox o LEFT JOIN targets t ON t.id=o.target_id ORDER BY o.id DESC LIMIT 30"
        )
        return page(
            request,
            "alerts.html",
            u,
            targets=targets,
            personal=personal,
            outbox=outbox,
            s=await db.settings(),
            server_zone=server_zone_name(),
            zone_names=zone_names(),
            channels=hub_(request).radio.status()["channels"],
            contacts=contact_list(request),
        )

    def contact_list(request: Request) -> list[dict]:
        hub = hub_(request)
        return sorted(
            (
                {"key": pk, "name": c.get("adv_name") or pk[:12], "type": c.get("type"), "route": c.get("out_path_len")}
                | {"heard": hub.nodes.get(pk.lower(), {})}
                for pk, c in hub.radio.contacts().items()
            ),
            key=lambda c: c["name"].lower(),
        )

    @app.post("/alerts/settings")
    async def alerts_settings(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        try:
            await db.set_setting("batch_seconds", max(0, min(600, int(f.get("batch_seconds") or 0))))
            await db.set_setting("mesh_budget_per_hour", max(1, min(60, int(f.get("mesh_budget_per_hour") or 10))))
            await db.set_setting("mesh_max_bytes", max(40, min(150, int(f.get("mesh_max_bytes") or 130))))
            await db.set_setting("outbox_max_tries", max(1, min(20, int(f.get("outbox_max_tries") or 5))))
            await db.set_setting("mesh_expire_hours", max(1, min(72, int(f.get("mesh_expire_hours") or 12))))
            await db.set_setting("dm_attempts", max(1, min(5, int(f.get("dm_attempts") or 3))))
            every = int(f.get("escalation_minutes") or 0)
            await db.set_setting("escalation_minutes", 0 if every <= 0 else max(5, min(1440, every)))
            await db.set_setting("escalation_repeats", max(1, min(5, int(f.get("escalation_repeats") or 2))))
        except ValueError:
            return go("/alerts", _("Numbers only, please."))
        q = (f.get("quiet_hours") or "").strip()
        if q:
            import datetime as dt

            try:
                a, b = q.split("-", 1)
                dt.time.fromisoformat(a.strip()), dt.time.fromisoformat(b.strip())
            except ValueError:
                return go("/alerts", _("Quiet hours look like 22:00-07:00."))
        zone = (f.get("time_zone") or "").strip()
        if zone and not valid_zone(zone):
            return go(
                "/alerts",
                _("Unknown time zone '%(zone)s'. Use a name like America/New_York, or leave it empty.", zone=zone[:40]),
            )
        await db.set_setting("quiet_hours", q)
        await db.set_setting("time_zone", zone)
        await hub_(request).reload_maintenance()  # weekly windows are in this zone
        await db.set_setting("mesh_prefix", (f.get("mesh_prefix") or "MH").strip()[:12])
        await db.set_setting("outage_summary", f.get("outage_summary") == "on")
        await db.set_setting("escalation_repeat", f.get("escalation_repeat") == "on")
        known = {t["id"] for t in await db.all("SELECT id FROM targets")}
        picked = [str(f.get(f"escalation_target{n}") or "") for n in range(3)]
        await db.set_setting("escalation_targets", [int(p) for p in picked if p.isdigit() and int(p) in known])
        await db.set_setting("mesh_commands", f.get("mesh_commands") == "on")
        await db.set_setting("mesh_channel_commands", f.get("mesh_channel_commands") == "on")
        entries = [c.strip().lower() for c in (f.get("mesh_command_contacts") or "").split(",") if c.strip()]
        keys = [c for c in entries if TRUSTED_KEY_RE.fullmatch(c)]
        await db.set_setting("mesh_command_contacts", keys)
        await db.log("admin", f"{u['username']} changed alert settings")
        if len(keys) < len(entries):
            return go(
                "/alerts",
                _(
                    "Alert settings saved, but %(n)s contact(s) were left out: enter public keys (at least the "
                    "first 12 characters, 0-9 and a-f), not names.",
                    n=len(entries) - len(keys),
                ),
            )
        return go("/alerts", _("Alert settings saved."))

    async def save_target(request: Request, u: dict, tid: int | None):
        f = await form(request, u)
        db = db_(request)
        back = wizard.safe_next(f.get("next"), "/alerts")
        kind = f.get("kind")
        if kind not in TARGET_KINDS:
            raise HTTPException(400, _("Unknown target kind"))
        name = (f.get("name") or "").strip() or TARGET_KINDS[kind]
        if kind == "mesh_channel":
            try:
                cfg = {"channel_idx": int(f.get("channel_idx") or 0)}
            except ValueError:
                return go(back, _("Pick a channel."))
            chan = next((c for c in hub_(request).radio.channels if c["idx"] == cfg["channel_idx"]), None)
            old = (
                loads((await db.one("SELECT config FROM targets WHERE id=?", (tid,)) or {}).get("config"))
                if tid
                else {}
            )
            if chan is not None:
                cfg["channel_name"] = chan["name"]  # checked before each send: a reused slot never gets alerts
                public_ok = f.get("public_ok") == "on" or (
                    old.get("public_ok") and old.get("channel_idx") == chan["idx"]
                )
                if chan["open"] and not public_ok:
                    return go(
                        back,
                        _(
                            "Not saved: %(name)s is a public channel, so everyone in range would read your alerts. "
                            "Pick a private channel, or tick the box to say you understand.",
                            name=chan["name"],
                        ),
                    )
                if chan["open"]:
                    cfg["public_ok"] = True
            elif old.get("channel_idx") == cfg["channel_idx"]:  # radio offline: keep what was checked before
                cfg |= {k: old[k] for k in ("channel_name", "public_ok") if k in old}
        elif kind == "mesh_dm":
            c = (f.get("contact") or "").strip().lower()
            if len(c) < 12:
                return go(back, _("Pick a contact (or paste at least 12 characters of its public key)."))
            cfg = {"contact": c}
        elif kind == "webpush":
            cfg = {}
        else:
            url = (f.get("url") or "").strip()
            if not url and tid:  # left blank: keep the saved URL
                old = await db.one("SELECT kind, config FROM targets WHERE id=?", (tid,))
                if old and old["kind"] == "apprise" and loads(old["config"]).get("url"):
                    url = None
            if url == "":
                return go(back, _("Enter the Apprise URL."))
        if kind == "apprise" and url is None:
            cfg = {"url": loads(old["config"])["url"]}
        elif kind == "apprise":
            from .. import notify

            ok, why = await notify.check_url(url)
            if not ok and why == notify.UNKNOWN_URL:
                return go(back, _("Apprise doesn't recognise that URL. See the Apprise wiki for the format."))
            if not ok:
                return go(back, _("Couldn't check that URL (%(why)s). Try again.", why=why))
            cfg = {"url": db.vault.seal(url)}
        crit = f.get("min_criticality") if f.get("min_criticality") in CRIT_ORDER else "normal"
        mode = f.get("mode") if f.get("mode") in TARGET_MODES else "always"
        if mode == "digest" and kind != "apprise":
            return go(back, _("Digests go to Apprise targets only: a summary doesn't fit in a mesh message."))
        extra = target_extras(kind, f)
        if isinstance(extra, str):
            return go(back, extra)
        if err := (await preview(kind, extra, await db.settings())).get("error"):
            return go(back, _("Not saved. %(error)s", error=err))
        cfg |= extra
        if tid:
            await db.execute(
                "UPDATE targets SET name=?, kind=?, config=?, min_criticality=?, mode=?, enabled=? WHERE id=?",
                (name, kind, json.dumps(cfg), crit, mode, int(f.get("enabled") == "on"), tid),
            )
        else:
            await db.execute(
                "INSERT INTO targets(name, kind, config, min_criticality, mode, created) VALUES(?,?,?,?,?,?)",
                (name, kind, json.dumps(cfg), crit, mode, time.time()),
            )
        await db.log("admin", f"{u['username']} saved alert target '{name}'")
        return go(back, _("Target saved. Use Test to try it."))

    def target_extras(kind: str, f: dict) -> dict | str:
        """Templates, the UP-message choice and the digest time from the target form (T-312), or what's wrong."""
        keys = messages.FIELDS["mesh" if kind in MESH_KINDS else "apprise"]
        extra: dict[str, Any] = {k: (f.get(k) or "").replace("\r\n", "\n").strip() for k in keys}
        extra["send_up"] = f.get("send_up") != "off"
        if kind == "apprise":
            at, day = (f.get("digest_at") or "08:00").strip(), str(f.get("digest_day") or "0")
            try:
                dt.time.fromisoformat(at)
            except ValueError:
                return _("The digest time looks like 08:00.")
            extra |= {"digest_every": "weekly" if f.get("digest_every") == "weekly" else "daily", "digest_at": at}
            extra["digest_day"] = int(day) % 7 if day.isdigit() else 0
        defaults = {"send_up": True, "digest_every": "daily", "digest_at": "08:00", "digest_day": 0}
        return {k: v for k, v in extra.items() if v != "" and v != defaults.get(k)}  # only what differs is kept

    @app.post("/targets/preview")
    async def target_preview(request: Request):
        """The target form's message for sample alerts, as JSON. Saves nothing."""
        f = await form(request, await user(request, "admin"))
        kind = f.get("kind")
        if kind not in TARGET_KINDS:
            return JSONResponse({"error": _("Unknown target kind")}, 400)
        extra = target_extras(kind, f)
        if isinstance(extra, str):
            return JSONResponse({"error": extra}, 400)
        return await preview(kind, extra, await db_(request).settings())

    @app.post("/targets/new")
    async def target_new(request: Request):
        return await save_target(request, await user(request, "admin"), None)

    @app.post("/targets/{tid}/{action}")
    async def target_action(request: Request, tid: int, action: str):
        u = await user(request, "admin")
        db = db_(request)
        t = await db.one("SELECT * FROM targets WHERE id=?", (tid,))
        if not t:
            raise HTTPException(404)
        f = await form(request, u)
        if action in ("edit", "delete") and t["managed"]:
            return go("/alerts", _(configfile.NOTE))
        if action == "edit":
            return await save_target(request, u, tid)
        if action == "delete":
            await db.execute("DELETE FROM targets WHERE id=?", (tid,))
            await db.log("admin", f"{u['username']} deleted alert target '{t['name']}'")
            return go("/alerts", _("Deleted."))
        if action == "test":
            await hub_(request).send_test(tid)
            return go(wizard.safe_next(f.get("next"), "/alerts"), _("Test queued: watch the delivery list below."))
        if action == "reveal":
            if t["kind"] != "apprise":
                return go("/alerts", _("Only Apprise targets have a saved URL."))
            await db.log("admin", f"{u['username']} showed the saved URL of alert target '{t['name']}'")
            return await alerts_view(request, u, tid)
        raise HTTPException(404)

    # --- radio ----------------------------------------------------------------------------------------
    @app.get("/radio", response_class=HTMLResponse)
    async def radio_page(request: Request):
        u = await user(request)
        cfg = dict(await db_(request).get_setting("radio") or {})
        cfg.pop("pin", None)
        ports = await wizard.serial_ports()
        return page(
            request,
            "radio.html",
            u,
            radio=hub_(request).radio.status(),
            cfg=cfg,
            contacts=contact_list(request),
            new_channel=request.query_params.get("secret"),
            ports=ports,
            port_hint=links.port_hint(cfg.get("serial_port", ""), ports) if cfg.get("type") == "serial" else "",
            pending=hub_(request).radio.pending_contacts(),
            budget_left=await hub_(request).mesh_budget_left(),
        )

    @app.post("/radio/settings")
    async def radio_settings(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        t = f.get("type", "none")
        back = wizard.safe_next(f.get("next"), "/radio")
        if t not in RADIO_TYPES:
            raise HTTPException(400)
        old = dict(await db.get_setting("radio") or {})
        cfg: dict[str, Any] = {"type": t}
        if t in ("ble", "bumble"):
            cfg["address"] = (f.get("address") or "").strip()
            pin = (f.get("pin") or "").strip()
            if pin and not (pin.isdigit() and len(pin) == 6):
                return go(back, _("The Bluetooth PIN is 6 digits."))
            cfg["pin"] = db.vault.seal(pin) if pin else old.get("pin", "")
            if t == "bumble":
                cfg["transport"] = (f.get("transport") or "usb:0").strip()
                if not valid_bumble_transport(cfg["transport"]):
                    return go(back, _("Enter the adapter as usb:0, usb:0CF3:3004 or serial:/dev/ttyUSB0."))
        elif t == "tcp":
            cfg["host"] = (f.get("host") or "").strip()
            cfg["port"] = int(f.get("port") or 5000)
            if not cfg["host"]:
                return go(back, _("Enter the radio's IP address."))
        elif t == "serial":
            typed = (f.get("serial_port") or "").strip()
            cfg["serial_port"] = links.stable_path(typed, await wizard.serial_ports())
            cfg["baud"] = int(f.get("baud") or 115200)
            if not cfg["serial_port"]:
                return go(back, _("Enter the serial port, e.g. /dev/ttyUSB0."))
        await db.set_setting("radio", cfg)
        await db.log("admin", f"{u['username']} changed the radio connection ({t})")
        await hub_(request).apply_radio_settings()
        if t == "serial" and cfg["serial_port"] != typed:
            return go(
                back,
                _("Saved as %(port)s, a name that stays the same after a reboot. Connecting…", port=cfg["serial_port"]),
            )
        return go(back, _("Saved. Connecting…") if t != "none" else _("Radio disabled."))

    @app.post("/radio/{action}")
    async def radio_action(request: Request, action: str):
        u = await user(request, "admin")
        f = await form(request, u)
        radio = hub_(request).radio
        if action == "advert":  # transmits: counted against the hourly mesh budget (T-308)
            flood = f.get("flood") == "1"

            async def send():
                return (True, "ok") if await radio.send_advert(flood=flood) else (None, "the radio isn't connected")

            res, why = await hub_(request).radio_transmit(
                "advert (flood)" if flood else "advert (zero hop)", u["username"], send
            )
            if why == "budget":
                return go("/radio", _("Not sent: the hourly mesh budget is used up. Try again later."))
            return go("/radio", _("Advert sent.") if res else _("Couldn't send: is the radio connected?"))
        if action == "refresh":
            await radio.refresh()
            return go("/radio", _("Refreshed."))
        if action == "unpair":
            ok, info = await radio.remove_pairing()
            await db_(request).log(
                "admin", f"{u['username']} removed the Bluetooth pairing: {info}", "info" if ok else "warn"
            )
            return go("/radio", info)
        if action == "channel":
            name = (f.get("name") or "").strip()
            try:
                idx = int(f.get("idx") or -1)
            except ValueError:
                idx = -1
            top = radio.max_channels - 1
            if not name or name.startswith("#") or len(name.encode()) > 31 or not 1 <= idx <= top:
                return go(
                    "/radio", _("Pick a slot 1-%(top)s and a name (no leading #; # channels are public).", top=top)
                )
            if any(c["idx"] == idx for c in radio.channels):
                return go("/radio", _("Slot %(slot)s already holds a channel. Pick a free slot.", slot=idx))
            ok, info = await create_channel(request, u, idx, name)
            if not ok:
                return go("/radio", _("Couldn't create the channel: %(why)s", why=info))
            return page(request, "channel_created.html", u, name=name, idx=idx, secret=info)
        raise HTTPException(404)

    async def create_channel(request: Request, u: dict, idx: int, name: str) -> tuple[bool, str]:
        """A private channel with a random key in slot `idx`: (True, the key in hex) or (False, why)."""
        secret = secrets.token_bytes(16)
        ok, info = await hub_(request).radio.set_channel(idx, name, secret)
        if not ok:
            return False, info
        await db_(request).log("admin", f"{u['username']} created private channel '{name}' in slot {idx}")
        return True, secret.hex()

    # --- setup wizard (T-214) -------------------------------------------------------------------------
    @app.get("/setup/{step}", response_class=HTMLResponse)
    async def wizard_page(request: Request, step: str):
        u = await user(request, "admin")
        if step not in wizard.STEPS:
            raise HTTPException(404)
        return await wizard_view(request, u, step)

    async def wizard_view(request: Request, u: dict, step: str, **extra) -> HTMLResponse:
        db, radio = db_(request), hub_(request).radio.status()
        n = wizard.STEPS.index(step)
        ctx: dict[str, Any] = {"radio": radio, "back_to": f"/setup/{step}"}
        if step == "radio":
            cfg = dict(await db.get_setting("radio") or {})
            cfg.pop("pin", None)
            ports = await wizard.serial_ports()
            hint = links.port_hint(cfg.get("serial_port", ""), ports) if cfg.get("type") == "serial" else ""
            ctx.update(cfg=cfg, ports=ports, port_hint=hint)
        elif step == "channel":
            used = {c["idx"] for c in radio["channels"]}
            ctx["free"] = next((i for i in range(1, radio["max_channels"]) if i not in used), None)
        elif step == "monitors":
            ctx["offers"] = await monitor_offers(request)
        else:
            ctx["targets"] = await db.all("SELECT id, name, kind FROM targets WHERE owner IS NULL ORDER BY id")
            ctx["outbox"] = await db.all(
                "SELECT o.*, t.name tname FROM outbox o JOIN targets t ON t.id=o.target_id ORDER BY o.id DESC LIMIT 5"
            )
            ctx["contacts"], ctx["channels"] = contact_list(request), radio["channels"]
            ctx["monitors"] = await db.all("SELECT id, name FROM monitors ORDER BY position, id")
        return page(
            request,
            "wizard.html",
            u,
            step=step,
            n=n + 1,
            total=len(wizard.STEPS),
            title=_(wizard.TITLES[step]),
            prev=wizard.STEPS[n - 1] if n else None,
            **ctx,
            **extra,
        )

    async def monitor_offers(request: Request) -> list[dict]:
        server = request.scope.get("server") or ()
        port = server[1] if len(server) > 1 and server[1] else int(os.environ.get("MESHHOUND_PORT", "8787"))
        have = {r["name"] for r in await db_(request).all("SELECT name FROM monitors")}
        offers = wizard.suggestions(await wizard.default_gateway(), port)
        for o in offers:
            o["exists"] = o["name"] in have
            o["usable"] = not o["exists"] and all(v != "" for v in o["cfg"].values())
        return offers

    @app.post("/setup/{step}")
    async def wizard_post(request: Request, step: str):
        u = await user(request, "admin")
        if step not in wizard.STEPS:
            raise HTTPException(404)
        f = await form(request, u)
        db = db_(request)
        if f.get("do") == "dismiss":
            if await db.get_setting("setup_step") not in wizard.FINISHED:
                await db.set_setting("setup_step", "skipped")
            return go("/", _("Setup hidden. You can run it again from Settings."))
        if f.get("do") == "channel" and step == "channel":
            return await wizard_channel(request, u, f)
        msg = None
        if f.get("do") == "monitors" and step == "monitors":
            msg = await wizard_monitors(request, u, f)
        await advance(db, step)
        return go(f"/setup/{wizard.next_step(step)}", msg)

    async def advance(db: DB, step: str) -> None:
        current = await db.get_setting("setup_step")
        if wizard.later(current, step) != current:
            await db.set_setting("setup_step", wizard.later(current, step))

    async def wizard_channel(request: Request, u: dict, f: dict):
        db, st = db_(request), hub_(request).radio.status()
        name = (f.get("name") or "").strip() or "MeshHound"
        if not st["connected"]:
            return go("/setup/channel", _("Connect the radio first."))
        if name.startswith("#") or len(name.encode()) > 31:
            return go("/setup/channel", _("Use a name of up to 31 bytes with no leading # (# channels are public)."))
        used = {c["idx"] for c in st["channels"]}
        idx = next((i for i in range(1, st["max_channels"]) if i not in used), None)
        if idx is None:
            return go("/setup/channel", _("Every channel slot on the radio is in use."))
        ok, info = await create_channel(request, u, idx, name)
        if not ok:
            return go("/setup/channel", _("Couldn't create the channel: %(why)s", why=info))
        await db.execute(
            "INSERT INTO targets(name, kind, config, min_criticality, mode, created) VALUES(?,?,?,?,?,?)",
            (name, "mesh_channel", json.dumps({"channel_idx": idx}), "normal", "always", time.time()),
        )
        await db.log("admin", f"{u['username']} saved alert target '{name}'")
        await advance(db, "channel")
        return await wizard_view(request, u, "channel", created={"name": name, "idx": idx, "secret": info})

    async def wizard_monitors(request: Request, u: dict, f: dict) -> str:
        added = []
        for o in await monitor_offers(request):
            if o["usable"] and f.get(o["key"]) == "on":
                spec = TYPES[o["type"]]
                cfg = clean_config(o["type"], o["cfg"])
                interval, timeout = spec.get("default_interval", 60), spec.get("default_timeout", 10.0)
                await insert_monitor(request, u, o["name"], o["type"], cfg, interval, timeout=timeout)
                added.append(o["name"])
        return _("Added: %(names)s.", names=", ".join(added)) if added else _("No monitors added.")

    # --- chat -----------------------------------------------------------------------------------------
    def conv_key(m: dict) -> str:
        return f"chan:{m['channel_idx']}" if m["kind"] == "chan" else f"dm:{m['peer'] or ''}"

    @app.get("/chat", response_class=HTMLResponse)
    async def chat_page(request: Request):
        u = await user(request, chat=True)
        radio = hub_(request).radio
        convs = [{"key": f"chan:{c['idx']}", "name": c["name"]} for c in radio.status()["channels"]]
        # people (companions) and room servers; repeaters and sensors don't take chat messages
        people = [c for c in contact_list(request) if c.get("type") in (1, 3)]
        convs += [
            {
                "key": f"dm:{c['key'][:12]}",
                "name": ("@ " + c["name"]) if c["type"] == 1 else _("Room: %(name)s", name=c["name"]),
                "type": c["type"],
            }
            for c in sorted(people, key=lambda c: c["type"])
        ]
        cur = request.query_params.get("c") or (convs[0]["key"] if convs else "chan:0")
        conv = next((c for c in convs if c["key"] == cur), {})
        room = None
        if conv.get("type") == 3:
            pk = cur.partition(":")[2]
            saved = await db_(request).get_setting("room_passwords") or {}
            room = {
                "key": pk,
                "since": radio.room_logins.get(pk),
                "saved": any(k.startswith(pk) for k in saved),
            }
        return page(
            request,
            "chat.html",
            u,
            convs=convs,
            cur=cur,
            room=room,
            messages=await chat_messages(request, cur, 0),
            radio=radio.status(),
        )

    @app.post("/chat/login")
    async def chat_login(request: Request):
        u = await user(request, chat=True)
        f = await form(request, u)
        key = (f.get("c") or "").partition(":")[2]
        c = hub_(request).radio.contact_by_prefix(key) if len(key) >= 12 else None
        if not c or c.get("type") != 3:
            return go("/chat", _("That isn't a room server on this radio."))
        password = f.get("password") or ""
        if len(password.encode()) > 15:
            return go(f"/chat?c=dm:{key}", _("Room passwords are at most 15 characters."))
        ok, info = await hub_(request).room_login(key, password, f.get("remember") == "on", u["username"])
        done = _("Logged in to %(name)s.", name=c.get("adv_name")) if ok else _("Couldn't log in: %(why)s.", why=info)
        return go(f"/chat?c=dm:{key}", done)

    async def chat_messages(request: Request, key: str, since: int) -> list[dict]:
        db = db_(request)
        kind, _sep, val = key.partition(":")
        if kind == "chan" and not val.isdigit():
            return []
        if kind == "chan":
            rows = await db.all(
                "SELECT * FROM mesh_messages WHERE kind='chan' AND channel_idx=? AND id>? ORDER BY id DESC LIMIT 200",
                (int(val or 0), since),
            )
        else:
            rows = await db.all(
                "SELECT * FROM mesh_messages WHERE kind='dm' AND peer LIKE ? AND id>? ORDER BY id DESC LIMIT 200",
                (val[:12] + "%", since),
            )
        return list(reversed(rows))

    @app.get("/api/chat", summary="New chat messages (logged-in accounts that may chat)")
    async def api_chat(request: Request):
        await user(request, chat=True)
        since = int(request.query_params.get("since") or 0)
        rows = await chat_messages(request, request.query_params.get("c", "chan:0"), since)
        return {
            "messages": [{k: r[k] for k in ("id", "ts", "direction", "sender", "text", "snr", "status")} for r in rows]
        }

    @app.post("/chat/send")
    async def chat_send(request: Request):
        u = await user(request, chat=True)
        f = await form(request, u)
        key, text = f.get("c", ""), (f.get("text") or "").strip()
        if not text:
            return go(f"/chat?c={key}")
        if len(text.encode()) > 150:
            return go(f"/chat?c={key}", _("Too long for the mesh (150 bytes max)."))
        radio, db = hub_(request).radio, db_(request)
        kind, _sep, val = key.partition(":")
        if (kind == "chan" and not val.isdigit()) or kind not in ("chan", "dm"):
            raise HTTPException(400, _("Unknown conversation"))
        sent = await db.one(
            "SELECT COALESCE(SUM(cost), 0) n FROM mesh_messages WHERE direction='out' AND sender != 'MeshHound' "
            "AND ts > ?",
            (time.time() - 3600,),
        )
        if sent["n"] >= CHAT_PER_HOUR:  # chat shares the air with everyone on the mesh, alerts included
            return go(f"/chat?c={key}", _("Not sent: %(n)s chat messages went out this hour already.", n=CHAT_PER_HOUR))
        if kind == "chan":
            ok, info = await radio.send_channel(int(val or 0), text)
        else:
            ok, info = await radio.send_dm(val, text)
        await db.execute(
            "INSERT INTO mesh_messages(ts, direction, kind, channel_idx, peer, sender, text, status) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                time.time(),
                "out",
                "chan" if kind == "chan" else "dm",
                int(val or 0) if kind == "chan" else None,
                val if kind != "chan" else None,
                u["username"],
                text,
                info if ok else "failed: " + info,
            ),
        )
        return go(f"/chat?c={key}", None if ok else _("Not sent: %(why)s", why=info))

    # --- events ---------------------------------------------------------------------------------------
    @app.get("/events", response_class=HTMLResponse)
    async def events_page(request: Request):
        u = await user(request, "admin")
        return page(
            request, "events.html", u, events=await db_(request).all("SELECT * FROM events ORDER BY id DESC LIMIT 300")
        )

    # --- audit log (T-313): admin changes, sign-ins and account changes, with filters ---------------------
    async def audit_query(request: Request) -> tuple[str, list, dict]:
        q = request.query_params
        filters = {k: (q.get(k) or "").strip()[:80] for k in ("who", "text", "since", "until")}
        where, args = [f"source IN ({','.join('?' * len(AUDIT_SOURCES))})"], list(AUDIT_SOURCES)
        if filters["who"]:  # "<name> did …", "… for '<name>'"
            name = like_escape(filters["who"])
            where.append("(text LIKE ? ESCAPE '\\' OR text LIKE ? ESCAPE '\\' OR text LIKE ? ESCAPE '\\')")
            args += [name + " %", name + ":%", f"%'{name}'%"]
        if filters["text"]:
            where.append("text LIKE ? ESCAPE '\\'")
            args.append(f"%{like_escape(filters['text'])}%")
        zone = hub_(request)._maint_tz  # days are read in the alert time zone, like maintenance windows
        for key, op, extra in (("since", ">=", 0), ("until", "<", 86400)):
            if filters[key]:
                try:
                    args.append(_local_ts(filters[key] + "T00:00", zone) + extra)
                except ValueError:
                    raise HTTPException(400, _("Dates look like 2026-12-31.")) from None
                where.append(f"ts {op} ?")
        return " AND ".join(where), args, filters

    @app.get("/audit", response_class=HTMLResponse)
    async def audit_page(request: Request):
        u = await user(request, "admin")
        db = db_(request)
        where, args, filters = await audit_query(request)
        raw = request.query_params.get("page") or "1"
        pg = max(1, int(raw)) if raw.isdigit() else 1
        total = (await db.one(f"SELECT COUNT(*) n FROM events WHERE {where}", args))["n"]  # nosec B608  # fixed SQL
        rows = await db.all(
            f"SELECT * FROM events WHERE {where} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",  # nosec B608
            [*args, AUDIT_PAGE, (pg - 1) * AUDIT_PAGE],
        )
        return page(
            request,
            "audit.html",
            u,
            events=rows,
            f=filters,
            pg=pg,
            pages=max(1, -(-total // AUDIT_PAGE)),
            total=total,
            query=urlencode({k: v for k, v in filters.items() if v}),
            users=[r["username"] for r in await db.all("SELECT username FROM users ORDER BY username COLLATE NOCASE")],
        )

    @app.get("/audit.csv")
    async def audit_csv(request: Request):
        await user(request, "admin")
        where, args, _filters = await audit_query(request)
        rows = await db_(request).all(
            f"SELECT ts, level, source, text FROM events WHERE {where} ORDER BY ts, id LIMIT 100000",  # nosec B608
            args,
        )
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["time_utc", "level", "source", "event"])
        for r in rows:
            when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["ts"]))
            w.writerow([when, r["level"], r["source"], csv_cell(r["text"])])
        return Response(
            out.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="meshhound-audit.csv"'},
        )

    # --- users + account ------------------------------------------------------------------------------
    @app.get("/users", response_class=HTMLResponse)
    async def users_page(request: Request):
        u = await user(request, "admin")
        return page(
            request,
            "users.html",
            u,
            users=await db_(request).all(
                "SELECT u.id, u.username, u.role, u.can_chat, u.created, u.totp_on, "
                "(SELECT COUNT(*) FROM sessions s WHERE s.user_id=u.id AND s.expires>?) sessions "
                "FROM users u ORDER BY u.username COLLATE NOCASE",
                (time.time(),),
            ),
            admin_two_step=await db_(request).get_setting("admin_two_step"),
        )

    @app.post("/users/two-step")
    async def users_two_step(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        on = f.get("admin_two_step") == "on"
        if on and not u["totp_on"]:
            return go("/users", _("Turn on two-step sign-in for your own account first (on Account)."))
        await db.set_setting("admin_two_step", on)
        await db.log(
            "admin", f"{u['username']} {'now requires' if on else 'no longer requires'} two-step sign-in for admins"
        )
        return go("/users", _("Saved."))

    @app.post("/users/new")
    async def users_new(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        try:
            await auth.create_user(
                db_(request),
                f.get("username", ""),
                f.get("password", ""),
                f.get("role", "user"),
                f.get("can_chat") == "on",
            )
        except ValueError as e:
            return go("/users", str(e))
        await db_(request).log("admin", f"{u['username']} added user '{f.get('username')}'")
        return go("/users", _("User added."))

    @app.post("/users/{uid}/{action}")
    async def users_action(request: Request, uid: int, action: str):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        target = await db.one("SELECT * FROM users WHERE id=?", (uid,))
        if not target:
            raise HTTPException(404)
        if action == "delete":
            if (
                target["role"] == "admin"
                and (await db.one("SELECT COUNT(*) n FROM users WHERE role='admin'"))["n"] <= 1
            ):
                return go("/users", _("You can't delete the last admin."))
            await db.execute("DELETE FROM users WHERE id=?", (uid,))
            await db.log("admin", f"{u['username']} deleted user '{target['username']}'")
            return go("/users", _("User deleted."))
        if action == "password":
            try:
                await auth.set_password(db, uid, f.get("password", ""))
            except ValueError as e:
                return go("/users", str(e))
            await db.log("admin", f"{u['username']} reset the password of '{target['username']}'")
            return go("/users" if uid != u["id"] else "/login", _("Password changed."))
        if action == "logout":
            n = await auth.end_sessions(db, uid)
            await db.log("admin", f"{u['username']} logged '{target['username']}' out everywhere ({n} session(s))")
            if uid == u["id"]:
                return go("/login", _("You were logged out everywhere."))
            return go("/users", _("Logged %(name)s out of %(n)s session(s).", name=target["username"], n=n))
        if action == "reset2fa":
            await auth.reset_two_step(db, uid)
            await db.log("admin", f"{u['username']} turned off two-step sign-in for '{target['username']}'", "warn")
            return go(
                "/users", _("Two-step sign-in is off for %(name)s; they can turn it on again.", name=target["username"])
            )
        raise HTTPException(404)

    @app.get("/account", response_class=HTMLResponse)
    async def account_page(request: Request):
        return await account_view(request, await user(request))

    async def account_view(request: Request, u: dict, **extra) -> HTMLResponse:
        db = db_(request)
        me = await db.one("SELECT totp_on, recovery FROM users WHERE id=?", (u["id"],))
        mine = await db.one("SELECT id, kind, config FROM targets WHERE owner=?", (u["id"],))
        if mine:
            cfg = loads(mine["config"])
            try:
                mine["shown"] = mask_url(db.vault.open(cfg["url"])) if mine["kind"] == "apprise" else cfg["contact"]
            except VaultError:
                mine["shown"] = _("can't be read: enter it again")
            names = {c["key"].lower(): c["name"] for c in contact_list(request)}
            mine["shown"] = names.get(mine["shown"], mine["shown"]) if mine["kind"] == "mesh_dm" else mine["shown"]
        return page(
            request,
            "account.html",
            u,
            sessions=await auth.list_sessions(db, u["id"]),
            two_step=bool(me["totp_on"]),
            codes_left=len(json.loads(me["recovery"] or "[]")),
            required=u["role"] == "admin" and await db.get_setting("admin_two_step"),
            mine=mine,
            contacts=[c for c in contact_list(request) if c.get("type") == 1],
            push_key=((await db.get_setting("push_vapid")) or {}).get("public", ""),
            push_count=(await db.one("SELECT COUNT(*) n FROM push_subs WHERE user_id=?", (u["id"],)))["n"],
            **extra,
        )

    @app.post("/account/push")
    async def account_push(request: Request):
        """Browser notifications for this browser (T-315): app.js sends the subscription the browser made. JSON,
        except "clear" (a plain form: forget all of this account's browsers)."""
        u = await user(request)
        f = await form(request, u)
        db, do, endpoint = db_(request), f.get("do"), str(f.get("endpoint") or "")
        if do == "clear":
            await db.execute("DELETE FROM push_subs WHERE user_id=?", (u["id"],))
            await db.log("account", f"{u['username']} turned off browser notifications on all their browsers")
            return go("/account#push", _("Browser notifications are off on all your browsers."))
        if do == "unsubscribe":
            await db.execute("DELETE FROM push_subs WHERE user_id=? AND endpoint=?", (u["id"], endpoint))
            return JSONResponse({"ok": True, "msg": _("Off in this browser.")})
        if do != "subscribe":
            raise HTTPException(400)
        p256dh, secret = str(f.get("p256dh") or ""), str(f.get("auth") or "")
        why = await webpush.check_endpoint(endpoint, bool(await db.get_setting("push_private_endpoints")))
        why = why and _("the push address %(why)s", why=why)
        try:  # the browser's keys must work before they are saved
            await asyncio.to_thread(webpush.encrypt, b"", p256dh, secret)
        except ValueError:
            why = why or _("the browser's keys don't work")
        mine = await db.one("SELECT COUNT(*) n FROM push_subs WHERE user_id=? AND endpoint!=?", (u["id"], endpoint))
        if not why and mine["n"] >= 20:
            why = _("it's on for 20 of your browsers already: turn it off on one first")
        if why:
            return JSONResponse({"ok": False, "msg": _("Not turned on: %(why)s.", why=why)}, 400)
        await db.execute(
            "INSERT INTO push_subs(user_id, endpoint, p256dh, auth, origin, browser, created) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id, p256dh=excluded.p256dh, auth=excluded.auth, "
            "origin=excluded.origin, browser=excluded.browser, created=excluded.created",
            (
                u["id"],
                endpoint,
                p256dh,
                secret,
                f"{request.url.scheme}://{request.url.netloc}",
                auth.describe_agent(client_info(request)[1]),
                time.time(),
            ),
        )
        await db.log("account", f"{u['username']} turned on browser notifications")
        return JSONResponse({"ok": True, "msg": _("On in this browser.")})

    @app.post("/account/2fa")
    async def account_two_step(request: Request):
        u = await user(request)
        f = await form(request, u)
        db = db_(request)
        do = f.get("do")
        if do == "confirm":
            codes = await auth.confirm_two_step(db, u["id"], str(f.get("code", "")))
            if codes is None:
                row = await db.one("SELECT totp_secret FROM users WHERE id=? AND totp_on=0", (u["id"],))
                if not row or not row["totp_secret"]:
                    return go("/account", _("Start again: turn on two-step sign-in."))
                return await account_view(
                    request,
                    u,
                    setup=setup_info(db.vault.open(row["totp_secret"]), u),
                    error=_("That code didn't match. Check the phone's clock and try a new code."),
                )
            await db.log("auth", f"{u['username']} turned on two-step sign-in")
            return await account_view(request, u | {"totp_on": 1}, codes=codes)
        if do not in ("start", "off", "codes"):
            raise HTTPException(400)
        full = await db.one("SELECT username FROM users WHERE id=?", (u["id"],))
        if err := await wrong_current(request, u, full["username"], f.get("current", "")):
            return err
        if do == "start":
            return await account_view(request, u, setup=setup_info(await auth.start_two_step(db, u["id"]), u))
        if do == "codes":
            codes = await auth.new_recovery_codes(db, u["id"])
            await db.log("auth", f"{u['username']} made new recovery codes")
            return await account_view(request, u, codes=codes)
        if u["role"] == "admin" and await db.get_setting("admin_two_step"):
            return go("/account#two-step", _("Admins must keep two-step sign-in on (see Users)."))
        await auth.reset_two_step(db, u["id"])
        await db.log("auth", f"{u['username']} turned off two-step sign-in")
        return go("/account", _("Two-step sign-in is off."))

    def setup_info(secret: str, u: dict) -> dict:
        return {"secret": totp.grouped(secret), "uri": totp.uri(secret, u["username"], "MeshHound")}

    @app.post("/account/notify")
    async def account_notify(request: Request):
        """Your own alert target (a mesh DM to your node, or an Apprise URL). It gets nothing by itself: an admin
        picks it as an on-call step under Alerts."""
        u = await user(request)
        f = await form(request, u)
        db = db_(request)
        mine = await db.one("SELECT id FROM targets WHERE owner=?", (u["id"],))
        if f.get("do") == "delete" and mine:
            await db.execute("DELETE FROM targets WHERE id=?", (mine["id"],))
            await db.log("account", f"{u['username']} removed their personal alert target")
            return go("/account#notify", _("Removed."))
        if f.get("do") == "test" and mine:
            last = app.state.personal_tests.get(u["id"], 0.0)
            if time.monotonic() - last < PERSONAL_TEST_GAP:
                return go("/account#notify", _("A test was just sent: wait a minute before the next one."))
            app.state.personal_tests[u["id"]] = time.monotonic()
            t = await db.one("SELECT kind, config FROM targets WHERE id=?", (mine["id"],))
            if u["role"] != "admin" and t["kind"] == "apprise":
                from .. import notify

                if await notify.private_host(db.vault.open(loads(t["config"]).get("url", ""))):
                    return go("/account#notify", _("Your personal target is on this network: save an internet one."))
            await hub_(request).send_test(mine["id"])
            return go("/account#notify", _("Test queued."))
        if f.get("do") != "save":
            raise HTTPException(400)
        if f.get("kind") == "mesh_dm":
            c = (f.get("contact") or "").strip().lower()
            if c not in {x["key"].lower() for x in contact_list(request)}:
                return go("/account#notify", _("Pick your node from the radio's contacts."))
            kind, cfg = "mesh_dm", {"contact": c}
        else:
            from .. import notify

            url = (f.get("url") or "").strip()
            ok, why = await notify.check_url(url) if url else (False, "")
            if not ok:
                return go(
                    "/account#notify",
                    _("Enter an Apprise URL that Apprise recognises.")
                    if not why or why == notify.UNKNOWN_URL
                    else _("Couldn't check that URL (%(why)s).", why=why),
                )
            if u["role"] != "admin" and (host := await notify.private_host(url)):
                return go(
                    "/account#notify",
                    _(
                        "%(host)s is on this network: personal alerts can only go to services on the internet. "
                        "Ask an admin to add it as an alert target instead.",
                        host=host,
                    ),
                )
            kind, cfg = "apprise", {"url": db.vault.seal(url)}
        name = f"{u['username']} (personal)"
        if mine:
            await db.execute(
                "UPDATE targets SET name=?, kind=?, config=? WHERE id=?", (name, kind, json.dumps(cfg), mine["id"])
            )
        else:
            await db.execute(
                "INSERT INTO targets(name, kind, config, owner, created) VALUES(?,?,?,?,?)",
                (name, kind, json.dumps(cfg), u["id"], time.time()),
            )
        await db.log("account", f"{u['username']} saved their personal alert target ({TARGET_KINDS[kind]})")
        return go("/account#notify", _("Saved. Use Send test to try it."))

    @app.post("/account/sessions")
    async def account_sessions(request: Request):
        u = await user(request)
        f = await form(request, u)
        db = db_(request)
        end = str(f.get("end", ""))
        if end == "others":
            n = await auth.end_sessions(db, u["id"], keep=u["token"])
            await db.log("auth", f"{u['username']} logged out {n} other session(s)")
            return go(
                "/account", _("Logged out %(n)s other session(s).", n=n) if n else _("No other sessions were open.")
            )
        if not end.isdigit():
            return go("/account", _("Pick a session to log out."))
        if int(end) == u["sid"]:
            await auth.end_session(db, u["token"])
            r = go("/login", _("Logged out."))
            r.delete_cookie(COOKIE)
            return r
        n = await auth.end_sessions(db, u["id"], sid=int(end))
        if n:
            await db.log("auth", f"{u['username']} logged out one of their sessions")
        return go("/account", _("Session logged out.") if n else _("That session had already ended."))

    async def wrong_current(request: Request, u: dict, username: str, password: str) -> Response | None:
        """None when the current password is right; else where to go. Too many wrong answers end the session, so a
        borrowed phone or a stolen cookie can't be used to guess the password."""
        db = db_(request)
        ok = await auth.current_password_ok(db, u["id"], username, password)
        if ok:
            return None
        if ok is None:
            await auth.end_session(db, u["token"])
            await db.log("auth", f"{username}: too many wrong current passwords; logged out", "warn")
            r = go("/login", _("Too many wrong passwords: log in again."))
            r.delete_cookie(COOKIE)
            return r
        return go("/account", _("Your current password is wrong."))

    @app.post("/account")
    async def account_post(request: Request):
        u = await user(request)
        f = await form(request, u)
        db = db_(request)
        full = await db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        if err := await wrong_current(request, u, full["username"], f.get("current", "")):
            return err
        if f.get("password") != f.get("password2"):
            return go("/account", _("The new passwords don't match."))
        try:
            await auth.set_password(db, u["id"], f.get("password", ""))
        except ValueError as e:
            return go("/account", str(e))
        r = go("/login", _("Password changed. Please log in again."))
        r.delete_cookie(COOKIE)
        return r

    # --- settings: import/export ----------------------------------------------------------------------
    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        u = await user(request, "admin")
        s = await db_(request).settings()
        base = str(request.base_url).rstrip("/")
        return page(
            request,
            "settings.html",
            u,
            s=s,
            snapshots=await asyncio.to_thread(backup.listing, backup.backup_dir(db_(request))),
            size_text=backup.size_text,
            https=is_https(request),
            tls_fingerprint=request.app.state.tls_fingerprint,
            server_zone=describe_zone(""),
            alert_zone=describe_zone(s.get("time_zone", "")),
            token_masked=mask_token(s.get("webhook_token") or ""),
            mqtt=s["mqtt"] | {"password": bool(s["mqtt"].get("password"))},  # whether one is saved, never what
            mqtt_status=hub_(request).mqtt.status(),
            api_tokens=await auth.list_api_tokens(db_(request)),
            metrics_modes=api.METRICS_MODES,
            base=base,
            webhook_cmd=lambda t: (
                f"curl -X POST {base}/api/notify -H 'X-MeshHound-Token: {t}' "
                """-H 'Content-Type: application/json' -d '{"text":"Garage door open"}'"""
            ),
        )

    @app.post("/settings/general")
    async def settings_general(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        await db.set_setting("instance_name", (f.get("instance_name") or "MeshHound").strip()[:40])
        try:
            days = max(1, min(3650, int(f.get("retention_days") or 90)))
            raw = max(1, min(days, int(f.get("raw_retention_days") or 7)))
        except ValueError:
            return go("/settings", _("Keep history for: enter a number of days."))
        await db.set_setting("retention_days", days)
        await db.set_setting("raw_retention_days", raw)
        if f.get("language") in i18n.available():  # the picker is there only once a second language is
            await db.set_setting("language", f["language"])
            request.app.state.language = f["language"]
            i18n.activate(f["language"])  # this request's flash message too
        await db.log("admin", f"{u['username']} changed the general settings")
        return go("/settings", _("Saved."))

    @app.post("/settings/mqtt")
    async def settings_mqtt(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        try:
            cfg = mqtt_out.clean_settings(f, await db.get_setting("mqtt") or {}, db.vault)
        except ValueError as e:
            return go("/settings#mqtt", str(e))
        await db.set_setting("mqtt", cfg)
        await hub_(request).mqtt.configure()
        await db.log("admin", f"{u['username']} changed the MQTT settings ({'on' if cfg['enabled'] else 'off'})")
        return go("/settings#mqtt", _("Saved. MQTT is on.") if cfg["enabled"] else _("Saved. MQTT is off."))

    @app.post("/settings/mqtt/test")
    async def settings_mqtt_test(request: Request):
        """Try the settings in the form (a blank password uses the saved one) without saving them."""
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        try:
            cfg = mqtt_out.clean_settings(f | {"enabled": "on"}, await db.get_setting("mqtt") or {}, db.vault)
            cfg["password"] = db.vault.open(cfg["password"])
        except (ValueError, VaultError) as e:
            return go("/settings#mqtt", str(e))
        err = await mqtt_out.try_connect(cfg)
        where = f"{cfg['host']}:{cfg['port']}"
        return go(
            "/settings#mqtt",
            _("Couldn't connect to %(where)s: %(why)s.", where=where, why=err)
            if err
            else _("Connected to %(where)s.", where=where),
        )

    @app.post("/settings/webhook-token")
    async def settings_token(request: Request):
        u = await user(request, "admin")
        await form(request, u)
        await db_(request).set_setting("webhook_token", secrets.token_urlsafe(24))
        await db_(request).log("admin", f"{u['username']} regenerated the webhook token")
        return go("/settings", _("New webhook token made. Update anything that sends to MeshHound."))

    @app.post("/settings/import-kuma")
    async def settings_kuma(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        up = f.get("file")
        if up is None or not hasattr(up, "read"):
            return go("/settings", _("Choose your Uptime Kuma backup file first."))
        raw = await up.read()
        if len(raw) > 20_000_000:
            return go("/settings", _("That file is too big."))
        try:
            res = await import_backup(db_(request), raw)
        except ValueError as e:
            return go("/settings", str(e))
        hub = hub_(request)
        for m in await db_(request).all("SELECT id, type FROM monitors"):
            if m["id"] not in hub._tasks:
                await hub.reload_monitor(m["id"])
        await db_(request).log(
            "admin",
            (
                f"{u['username']} imported {len(res['added'])} monitor(s) and {len(res['targets_added'])} alert target(s) "
                "from Uptime Kuma"
            ),
        )
        return page(request, "import_result.html", u, res=res)

    @app.get("/settings/export")
    async def settings_export(request: Request):
        u = await user(request, "admin")
        db = db_(request)
        with_secrets = request.query_params.get("secrets") == "on"
        doc = await configio.export_config(db, with_secrets)
        if with_secrets:
            await db.log("admin", f"{u['username']} downloaded the config with secrets")
        return Response(
            configio.dump(doc),
            media_type="application/x-yaml",
            headers={"Content-Disposition": 'attachment; filename="meshhound-config.yaml"'},
        )

    @app.post("/settings/import")
    async def settings_import(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        up = f.get("file")
        if up is None or not hasattr(up, "read"):
            return go("/settings", _("Choose a MeshHound config file first."))
        try:
            doc = configio.parse(await up.read())
        except ValueError as e:
            return go("/settings", str(e))
        db, hub = db_(request), hub_(request)
        skipped: list[str] = []
        try:
            new_ids = await configio.import_config(db, doc, skipped)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            return go(
                "/settings",
                _(
                    "Couldn't read that config file (%(error)s). Nothing after the error was imported.",
                    error=plain.explain(e),
                ),
            )
        for new_id in new_ids:
            await hub.reload_monitor(new_id)
        await hub.reload_maintenance()
        await hub.mqtt.configure()
        await db.log("admin", f"{u['username']} imported a config file ({len(new_ids)} monitors)")
        note = _(configio.IMPORT_NOTE)
        if skipped:
            note += " " + _(
                "These settings weren't imported; set them here if you want them: %(names)s.",
                names=", ".join(sorted(skipped)),
            )
        return go("/settings", _("Imported %(n)s monitor(s).", n=len(new_ids)) + " " + note)

    @app.post("/api/local/reload", include_in_schema=False)
    async def api_local_reload(request: Request):
        """The command line changed the database: reload those monitors, the maintenance windows and the outbox.
        Only from this machine (loopback, not through a proxy) and only with the token from local-api.json."""
        token = request.app.state.local_token
        client = request.client.host if request.client else ""
        given = request.headers.get("X-MeshHound-Local", "")
        proxied = "x-forwarded-for" in request.headers or "forwarded" in request.headers
        if not token or proxied or not is_loopback(client) or not secrets.compare_digest(given, token):
            return JSONResponse({"ok": False}, status_code=403)
        try:
            body = await request.json()
            ids = [int(i) for i in body.get("monitors") or []]
        except (ValueError, TypeError, AttributeError):
            return JSONResponse({"ok": False}, status_code=400)
        hub = hub_(request)
        await apply_config(request.app)  # meshhound.yaml may have changed too
        for mid in ids:
            await hub.reload_monitor(mid)
        await hub.reload_maintenance()
        hub.wake_outbox()
        return {"ok": True}

    # --- settings: backups (T-314) ---------------------------------------------------------------------
    @app.post("/settings/backups")
    async def backups_settings(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        if f.get("backup_schedule") in backup.SCHEDULES:
            await db.set_setting("backup_schedule", f["backup_schedule"])
        try:
            await db.set_setting("backup_keep", max(1, min(60, int(f.get("backup_keep") or 7))))
        except ValueError:
            return go("/settings", _("Snapshots to keep: enter a number."))
        await db.log("admin", f"{u['username']} changed the snapshot settings")
        return go("/settings", _("Saved."))

    @app.post("/settings/backups/snapshot")
    async def backups_snapshot(request: Request):
        u = await user(request, "admin")
        await form(request, u)
        db = db_(request)
        await db.log("admin", f"{u['username']} asked for a database snapshot")
        try:
            return go("/settings", await backup.snapshot(db, int(await db.get_setting("backup_keep") or 7)))
        except (backup.BackupError, OSError, ValueError) as e:
            return go("/settings", str(e) if isinstance(e, backup.BackupError) else _("Couldn't write the snapshot."))

    def listed(request: Request, name: str) -> str:
        if not backup.NAME_RE.fullmatch(name):  # fixed pattern: no slashes, no dots to climb out
            raise HTTPException(404)
        path = os.path.join(backup.backup_dir(db_(request)), name)
        if not os.path.isfile(path):  # one stat
            raise HTTPException(404)
        return path

    @app.get("/settings/backups/{name}")
    async def backups_download(request: Request, name: str):
        u = await user(request, "admin")
        path = listed(request, name)
        await db_(request).log("admin", f"{u['username']} downloaded the snapshot {name}")
        return FileResponse(path, filename=name, media_type="application/octet-stream")

    @app.post("/settings/backup")
    async def backup_download(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        db = db_(request)
        passphrase = str(f.get("passphrase") or "")
        if passphrase and len(passphrase) < 8:
            return go("/settings", _("Use a passphrase of at least 8 characters, or none."))
        work = await asyncio.to_thread(backup.work_dir, db)
        name = f"meshhound-backup-{backup.stamp(time.time())}.tar.gz" + (".enc" if passphrase else "")
        out = os.path.join(work, name)
        try:
            await asyncio.to_thread(backup.make_archive, db.path, db.vault.key, out, passphrase)
        except OSError:
            await asyncio.to_thread(shutil.rmtree, work, True)
            return go("/settings", _("Couldn't write the backup (is the disk full?)."))
        await db.log("admin", f"{u['username']} downloaded a full backup{' (encrypted)' if passphrase else ''}")
        return FileResponse(
            out, filename=name, media_type="application/octet-stream", background=BackgroundTask(shutil.rmtree, work)
        )

    @app.post("/settings/restore")
    async def restore_upload(request: Request):
        u = await user(request, "admin")
        f = await form(request, u)
        up = f.get("file")
        if f.get("confirm", "").strip() != "RESTORE":
            return go("/settings", _("Type RESTORE in the box to confirm. Nothing was changed."))
        if up is None or not hasattr(up, "read"):
            return go("/settings", _("Choose a MeshHound backup file first."))
        if (up.size or 0) > backup.MAX_SIZE:
            return go("/settings", _("That file is too big for a MeshHound backup."))
        return await restore(request, u, up.filename or "a file", up.file, str(f.get("passphrase") or ""))

    @app.post("/settings/backups/{name}/restore")
    async def restore_listed(request: Request, name: str):
        u = await user(request, "admin")
        f = await form(request, u)
        path = listed(request, name)
        if f.get("confirm", "").strip() != "RESTORE":
            return go("/settings", _("Type RESTORE in the box to confirm. Nothing was changed."))
        return await restore(request, u, name, path, "")

    async def restore(request: Request, u: dict, label: str, src, passphrase: str):
        """Check a backup (an upload's file, or a listed file's path), keep the current data in backups/, stop the
        hub, swap the files in, start a new hub. Ends every session, so the admin logs in again."""
        db = db_(request)
        work = await asyncio.to_thread(backup.work_dir, db)
        try:
            if isinstance(src, str) and src.endswith(".db"):  # a snapshot: database only, this install's key
                new_db, key = os.path.join(work, backup.DB_NAME), None
                await asyncio.to_thread(backup.copy_db, src, new_db)
                await asyncio.to_thread(backup.check_db, new_db)
            else:
                if not isinstance(src, str):
                    path = os.path.join(work, "upload")
                    await asyncio.to_thread(backup.save_upload, src, path)
                    src = path
                new_db, key, _manifest = await asyncio.to_thread(backup.unpack, src, work, passphrase)
            keep = os.path.join(backup.backup_dir(db), f"pre-restore-{backup.stamp(time.time())}.tar.gz")
            await asyncio.to_thread(backup.make_archive, db.path, db.vault.key, keep)
            await hub_(request).stop()
            try:
                await backup.swap_in(db, new_db, key)
            finally:
                hub = request.app.state.hub = Hub(db, data_dir)
                if request.app.state.start_hub:
                    await hub.start()
        except backup.BackupError as e:
            return go("/settings", _("%(error)s Nothing was changed.", error=e))
        except OSError:
            log.exception("restore")
            return go(
                "/settings", _("Couldn't restore: a file couldn't be written (is the disk full?). Nothing was changed.")
            )
        finally:
            await asyncio.to_thread(shutil.rmtree, work, True)
        request.app.state.language = await db.get_setting("language") or i18n.DEFAULT  # the backup's choice
        await db.log(
            "admin",
            f"{u['username']} restored a backup ({label[:80]}); the data before it is in backups/{os.path.basename(keep)}. "
            "Everyone was logged out.",
            "warn",
        )
        r = go("/login", _("Backup restored. Everyone has been logged out: log in with an account from the backup."))
        r.delete_cookie(COOKIE)
        return r

    api.register(app, reader=reader, user=user, form=form, page=page, go=go)
    nodes.register(app, user=user, form=form, page=page, go=go)
    radio_manage.register(app, user=user, form=form, go=go)

    @app.get("/healthz", response_class=PlainTextResponse)
    async def healthz(request: Request):
        """ "ok", or 503 with what's wrong: the database, a stopped job or a monitor that isn't being checked.
        No names of monitors leave the box this way when nobody is logged in: only how many."""
        problems = await hub_(request).health()
        if not problems:
            return "ok"
        log.warning("health check: %s", "; ".join(problems))
        return PlainTextResponse(f"unhealthy: {len(problems)} problem(s); see the server log\n", status_code=503)

    @app.get("/manifest.webmanifest")
    async def manifest(request: Request):
        root = root_of(request.scope)
        # no "maskable" icon: the hound fills the icon almost to its corners, so a round mask would cut it
        icons = [{"src": f"{root}/static/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png"} for n in (192, 512)]
        return JSONResponse(
            {
                "name": "MeshHound",
                "short_name": "MeshHound",
                "id": root + "/",
                "start_url": root + "/",
                "scope": root + "/",
                "display": "standalone",
                "background_color": "#091A23",
                "theme_color": "#0C1F28",
                "icons": icons,
            },
            media_type="application/manifest+json",
        )

    with open(os.path.join(HERE, "static", "sw.js"), encoding="utf-8") as f:
        service_worker_js = f.read().replace("__VERSION__", __version__)

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker(request: Request):
        """The service worker (T-315), served from the root so it can look after every page under it."""
        root = root_of(request.scope)  # checked by clean_root_path: only URL-safe characters
        return Response(
            service_worker_js.replace("__ROOT__", root),
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": root + "/"},
        )

    @app.get("/offline", response_class=HTMLResponse, include_in_schema=False)
    async def offline(request: Request):
        """What the service worker shows when MeshHound can't be reached; the same for everyone, so it's cached."""
        ctx = {"user": None, "flash": None, "path": "/offline", "root": root_of(request.scope)}
        return tpl.TemplateResponse(request, "offline.html", ctx)  # not page(): a flash message must not be cached

    return app
