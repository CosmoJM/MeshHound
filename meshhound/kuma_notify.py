"""Uptime Kuma notifications → Apprise URLs, for the Kuma backup import.

Each mapper takes a notification's settings (Kuma 1.23 field names) and returns an Apprise URL or raises Unmapped
with a reason. Reasons name the provider and the field only, never a value: they are shown on the import page.
"""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qsl, quote, unquote, urlsplit

HOST_RE = re.compile(r"[A-Za-z0-9._-]+|[0-9A-Fa-f:.]+")  # a host name, an IPv4 or an IPv6 address
LABELS = {
    "ntfy": "ntfy",
    "telegram": "Telegram",
    "discord": "Discord",
    "pushover": "Pushover",
    "gotify": "Gotify",
    "slack": "Slack",
    "smtp": "Email (SMTP)",
    "webhook": "Webhook",
}


class Unmapped(Exception):
    """This notification can't become an Apprise URL; the message says why, without any secret."""


def _t(v) -> str:
    if isinstance(v, bool) or v is None:
        return ""
    return str(v).strip() if isinstance(v, (str, int, float)) else ""


def _q(v: str) -> str:
    return quote(v, safe="")


def _need(c: dict, key: str, what: str) -> str:
    v = _t(c.get(key))
    if not v:
        raise Unmapped(f"the {what} is missing")
    return v


def _server(url: str, what: str) -> tuple[bool, str, str, object]:
    """An http(s) URL → (https?, "host[:port]", path without the trailing /, the split URL)."""
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        raise Unmapped(f"the {what} isn't a valid URL") from None
    host = p.hostname or ""
    if p.scheme.lower() not in ("http", "https") or not HOST_RE.fullmatch(host):
        raise Unmapped(f"the {what} isn't an http or https URL")
    host = f"[{host}]" if ":" in host else host
    path = "/".join(_q(unquote(s)) for s in p.path.rstrip("/").split("/"))
    return p.scheme.lower() == "https", host + (f":{port}" if port else ""), path, p


def _ntfy(c: dict) -> str:
    topic = _need(c, "ntfytopic", "topic")
    secure, host, path, _ = _server(_t(c.get("ntfyserverurl")) or "https://ntfy.sh", "server URL")
    if path:
        raise Unmapped("a server under a sub-path isn't supported")
    how = _t(c.get("ntfyAuthenticationMethod"))
    user, password, token = (_t(c.get(k)) for k in ("ntfyusername", "ntfypassword", "ntfyaccesstoken"))
    login, query = "", []
    if token and how in ("", "accessToken"):
        query.append("token=" + _q(token))
    elif user and how in ("", "usernamePassword"):
        login = _q(user) + (":" + _q(password) if password else "") + "@"
    if _t(c.get("ntfyPriority")) in ("1", "2", "3", "4", "5"):
        query.append("priority=" + _t(c["ntfyPriority"]))
    return f"{'ntfys' if secure else 'ntfy'}://{login}{host}/{_q(topic)}" + ("?" + "&".join(query) if query else "")


def _telegram(c: dict) -> str:
    return f"tgram://{_q(_need(c, 'telegramBotToken', 'bot token'))}/{_q(_need(c, 'telegramChatID', 'chat ID'))}"


def _webhook_parts(url: str, hosts: tuple[str, ...], prefix: str, n: int, what: str) -> list[str]:
    _, host, path, _ = _server(url, what)
    parts = path.strip("/").split("/")
    if host.lower() not in hosts or "/".join(parts[:-n]) != prefix or not all(parts[-n:]):
        raise Unmapped(f"the {what} isn't one it recognises")
    return parts[-n:]  # already quoted by _server


def _discord(c: dict) -> str:
    hosts = tuple(f"{s}discord{a}.com" for s in ("", "ptb.", "canary.") for a in ("", "app"))
    wid, token = _webhook_parts(_need(c, "discordWebhookUrl", "webhook URL"), hosts, "api/webhooks", 2, "webhook URL")
    return f"discord://{wid}/{token}"


def _pushover(c: dict) -> str:
    return f"pover://{_q(_need(c, 'pushoveruserkey', 'user key'))}@{_q(_need(c, 'pushoverapptoken', 'app token'))}"


def _gotify(c: dict) -> str:
    secure, host, path, _ = _server(_need(c, "gotifyserverurl", "server URL"), "server URL")
    token = _q(_need(c, "gotifyapplicationToken", "application token"))
    return f"{'gotifys' if secure else 'gotify'}://{host}{path}/{token}"


def _slack(c: dict) -> str:
    a, b, t = _webhook_parts(
        _need(c, "slackwebhookURL", "webhook URL"), ("hooks.slack.com",), "services", 3, "webhook URL"
    )
    return f"slack://{a}/{b}/{t}"


def _smtp(c: dict) -> str:
    host = _need(c, "smtpHost", "SMTP server")
    if not HOST_RE.fullmatch(host):
        raise Unmapped("the SMTP server isn't a host name or address")
    host = f"[{host}]" if ":" in host else host
    port = _t(c.get("smtpPort"))
    if port and not (port.isdigit() and 0 < int(port) < 65536):
        raise Unmapped("the SMTP port isn't a number")
    user, password = _t(c.get("smtpUsername")), _t(c.get("smtpPassword"))
    login = _q(user) + (":" + _q(password) if password else "") + "@" if user else ""
    query = [
        f"{k}={_q(_need(c, f, w))}"
        for k, f, w in (("to", "smtpTo", "To address"), ("from", "smtpFrom", "From address"))
    ]
    query += [f"{k}={_q(_t(c.get(f)))}" for k, f in (("cc", "smtpCC"), ("bcc", "smtpBCC")) if _t(c.get(f))]
    # Kuma's "Secure" is TLS from the start; without it Kuma upgrades with STARTTLS when it can. A login is never
    # sent unencrypted, so that case requires STARTTLS; a relay without a login is used as it is.
    secure = c.get("smtpSecure") in (True, 1, "1", "true")
    scheme = "mailtos" if secure or user else "mailto"
    if scheme == "mailtos":
        query.append("mode=" + ("ssl" if secure else "starttls"))
    return f"{scheme}://{login}{host}{':' + port if port else ''}?" + "&".join(query)


def _webhook(c: dict) -> str:
    kind = _t(c.get("webhookContentType")) or "json"
    if kind not in ("json", "form-data"):
        raise Unmapped("a custom body isn't supported")
    secure, host, path, p = _server(_need(c, "webhookURL", "webhook URL"), "webhook URL")
    login = ""
    if p.username:
        login = _q(unquote(p.username)) + (":" + _q(unquote(p.password)) if p.password else "") + "@"
    query = [f"-{_q(k)}={_q(v)}" for k, v in parse_qsl(p.query, keep_blank_values=True)]
    raw = c.get("webhookAdditionalHeaders")
    if raw:
        try:
            headers = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, RecursionError):
            headers = None
        if not isinstance(headers, dict):
            raise Unmapped("its additional headers aren't a JSON object")
        query += [f"+{_q(str(k))}={_q(_t(v))}" for k, v in headers.items()]
    scheme = ("json" if kind == "json" else "form") + ("s" if secure else "")
    return f"{scheme}://{login}{host}{path}" + ("?" + "&".join(query) if query else "")


MAPPERS = {
    "ntfy": _ntfy,
    "telegram": _telegram,
    "discord": _discord,
    "pushover": _pushover,
    "gotify": _gotify,
    "slack": _slack,
    "smtp": _smtp,
    "webhook": _webhook,
}


def notifications(data) -> list[dict]:
    rows = data.get("notificationList") if isinstance(data, dict) else None
    return [n for n in rows if isinstance(n, dict)] if isinstance(rows, list) else []


def to_apprise(n: dict) -> tuple[str, str]:
    """A Kuma notification row → (target name, Apprise URL). Raises Unmapped with "Provider: reason"."""
    cfg = n.get("config")
    try:
        cfg = json.loads(cfg) if isinstance(cfg, str) else cfg
    except (ValueError, RecursionError):
        cfg = None
    if not isinstance(cfg, dict):
        raise Unmapped("its settings can't be read")
    kind = _t(cfg.get("type"))
    if kind not in MAPPERS:
        raise Unmapped(f"provider '{kind[:30]}' isn't supported" if kind else "it has no provider type")
    name = (_t(n.get("name")) or _t(cfg.get("name")) or LABELS[kind])[:80]
    try:
        return name, MAPPERS[kind](cfg)
    except Unmapped as e:
        raise Unmapped(f"{LABELS[kind]}: {e}") from None
