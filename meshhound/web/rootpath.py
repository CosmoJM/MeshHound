"""Serving under a sub-path behind a reverse proxy, e.g. https://example.com/meshhound/ (T-406).

The app's routes, templates, redirects and cookies are all written for "/". This middleware moves them under the
root path, so nothing else has to know about it except templates and JavaScript, which prefix `root`.
"""

from __future__ import annotations

import re

# "" (served at "/"), or one or more "/segment" parts made of URL-safe characters, with no trailing slash
_ROOT = re.compile(r"(/[A-Za-z0-9._~-]+)*")
_COOKIE_PATH = re.compile(rb"(;\s*path=)(/[^;]*)", re.IGNORECASE)


def clean_root_path(value: str | None) -> str:
    """The root path to serve under, or ValueError with a reason. "/" and "" both mean the site root."""
    v = (value or "").strip()
    if v == "/":
        return ""
    if not _ROOT.fullmatch(v) or any(part in (".", "..") for part in v.split("/")):
        raise ValueError(
            f"root path {v!r} isn't valid: use something like /meshhound (starts with /, no trailing /, "
            "only letters, digits and . _ ~ -)"
        )
    return v


def root_of(scope) -> str:
    """The prefix the app is served under ("" at the site root). Inside a mount Starlette changes root_path, so
    prefer app_root_path, as Starlette's own base_url does."""
    return scope.get("app_root_path", scope.get("root_path", ""))


def app_path(scope) -> str:
    """The request path as the app's routes see it, without the root path ("/monitors/1")."""
    root, path = root_of(scope), scope["path"]
    return (path[len(root) :] or "/") if root and path.startswith(root) else path


class RootPathMiddleware:
    """Requests: accepted whether the proxy strips the prefix (/monitors/1) or passes it on (/meshhound/monitors/1).
    Either way scope["path"] ends up with the prefix and scope["root_path"] is the prefix, as ASGI expects, so
    Starlette's routing strips it and request.base_url includes it.

    Responses: a Location that is a path ("/login") and a cookie's Path get the prefix."""

    def __init__(self, app, root: str):
        self.app, self.root, self._root = app, root, root.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not self.root:
            await self.app(scope, receive, send)
            return
        root, path = self.root, scope["path"]
        if path == root and scope["type"] == "http":  # /meshhound -> /meshhound/, so relative pieces resolve
            qs = scope.get("query_string", b"")
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", self._root + b"/" + (b"?" + qs if qs else b""))],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        scope = dict(scope, root_path=root)
        if not path.startswith(root + "/"):  # the proxy stripped the prefix
            scope["path"] = root + path
            if scope.get("raw_path") is not None:
                scope["raw_path"] = self._root + scope["raw_path"]

        async def send_fixed(message):
            if message["type"] == "http.response.start":
                message = dict(message, headers=[self._header(k, v) for k, v in message.get("headers", [])])
            await send(message)

        await self.app(scope, receive, send_fixed)

    def _header(self, key: bytes, value: bytes) -> tuple[bytes, bytes]:
        name = key.lower()
        if name == b"location" and value.startswith(b"/") and not value.startswith((b"//", b"/\\")):
            return key, self._root + value
        if name == b"set-cookie":
            return key, _COOKIE_PATH.sub(lambda m: m.group(1) + self._root + m.group(2).rstrip(b"/"), value)
        return key, value
