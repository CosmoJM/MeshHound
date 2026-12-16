"""T-304a: HTTP request options (method, headers, body, auth, slow limit), the JSON query type and their Kuma import."""

import asyncio
import base64
import json
import re

import pytest

from meshhound.db import DB
from meshhound.kuma import convert, import_backup
from meshhound.monitors import Ctx, check_http, check_json_query, clean_config
from meshhound.monitors.web import compare, parse_path
from tests.test_web import client, csrf, setup_admin  # noqa: F401


class Echo:
    """A local HTTP server that records each request and answers with `body` after `delay` seconds."""

    def __init__(self, body: bytes = b"ok", status: int = 200, delay: float = 0):
        self.body, self.status, self.delay = body, status, delay
        self.seen: list[dict] = []

    async def __aenter__(self):
        self.srv = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.srv.sockets[0].getsockname()[1]}/api"
        return self

    async def __aexit__(self, *exc):
        self.srv.close()
        await self.srv.wait_closed()

    async def _handle(self, r, w):
        try:
            method = (await r.readline()).split()[0].decode()
            headers = {}
            while (line := await r.readline()) not in (b"\r\n", b""):
                k, _, v = line.decode().partition(":")
                headers[k.strip().lower()] = v.strip()
            body = await r.readexactly(int(headers.get("content-length") or 0))
            self.seen.append({"method": method, "headers": headers, "body": body.decode()})
            await asyncio.sleep(self.delay)
            w.write(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (self.status, len(self.body)))
            w.write(self.body)
            await w.drain()
        finally:
            w.close()


def http_cfg(url: str, **kw) -> dict:
    return clean_config("http", {"url": url, "tls_expiry_days": "0", **kw})


async def test_old_http_config_still_sends_a_plain_get():
    async with Echo() as s:
        r = await check_http({"url": s.url}, 2, Ctx())
    assert (r.ok, r.msg) == (True, "HTTP 200")
    req = s.seen[0]
    assert req["method"] == "GET" and req["body"] == "" and "authorization" not in req["headers"]


async def test_post_with_headers_json_body_and_basic_auth():
    async with Echo() as s:
        cfg = http_cfg(
            s.url,
            method="POST",
            headers="X-Api-Key: abc123\n\nAccept: application/json",
            body='{"ping": true}',
            auth="basic",
            auth_user="monitor",
            auth_password="pa:ss",
        )
        assert (await check_http(cfg, 2, Ctx())).ok
    req = s.seen[0]
    assert req["method"] == "POST" and req["body"] == '{"ping": true}'
    assert req["headers"]["x-api-key"] == "abc123" and req["headers"]["content-type"] == "application/json"
    assert req["headers"]["authorization"] == "Basic " + base64.b64encode(b"monitor:pa:ss").decode()


async def test_bearer_token_and_a_header_content_type_win():
    async with Echo() as s:
        cfg = http_cfg(
            s.url,
            method="PUT",
            headers="Content-Type: text/plain\nAuthorization: old",
            body='"hello"',
            auth="bearer",
            auth_password="tok",
        )
        assert (await check_http(cfg, 2, Ctx())).ok
        raw = http_cfg(s.url, method="PATCH", body="not json", body_encoding="raw")
        assert (await check_http(raw, 2, Ctx())).ok
    assert s.seen[0]["headers"]["content-type"] == "text/plain"
    assert s.seen[0]["headers"]["authorization"] == "Bearer tok"
    assert s.seen[1]["method"] == "PATCH" and "content-type" not in s.seen[1]["headers"]


async def test_slow_response_counts_as_down():
    async with Echo(delay=0.3) as s:
        r = await check_http(http_cfg(s.url, max_ms="100"), 2, Ctx())
        assert not r.ok and r.msg.startswith("slow: ") and "limit 100 ms" in r.msg
        assert (await check_http(http_cfg(s.url, max_ms="0"), 2, Ctx())).ok


def test_request_options_are_checked_on_save():
    with pytest.raises(ValueError, match="line 2"):
        http_cfg("https://example.com", headers="Accept: */*\nno colon here")
    with pytest.raises(ValueError, match="valid JSON"):
        http_cfg("https://example.com", body="{nope")
    assert http_cfg("https://example.com", body="{nope", body_encoding="raw")["body"] == "{nope"
    with pytest.raises(ValueError):
        http_cfg("https://example.com", method="TRACE")
    with pytest.raises(ValueError):
        http_cfg("https://example.com", max_ms="-1")


@pytest.mark.parametrize(
    "path, steps",
    [
        ("data.items[0].status", ["data", "items", 0, "status"]),
        ("$.data.status", ["data", "status"]),
        ("$[1].x", [1, "x"]),
        ("items[-1]", ["items", -1]),
        ("`odd key`.v", ["odd key", "v"]),
        ("$", []),
    ],
)
def test_json_paths(path, steps):
    assert parse_path(path) == steps


@pytest.mark.parametrize("path", ["data..x", "data.", "$count(items)", "items[*]", "a[?(@.x)]", "a b", ".x"])
def test_json_paths_outside_the_subset(path):
    with pytest.raises(ValueError, match="JSON path"):
        parse_path(path)


def test_compare():
    assert compare("ok", "==", "ok") and compare(5, "==", "5.0") and compare(True, "==", "true")
    assert compare("ok", "!=", "down") and not compare(None, "!=", "null")
    assert compare(21.5, "<", "30") and compare("7", ">=", "7") and not compare("abc", ">", "1")
    assert compare(["a", "b"], "contains", "b") and compare("all good", "contains", "good")
    assert not compare(["ab"], "contains", "a")


async def test_json_query_check():
    doc = {"data": {"items": [{"status": "ok"}], "temp": 21.5, "up": True}}
    async with Echo(json.dumps(doc).encode()) as s:

        async def run(path, op="==", expected=""):
            cfg = clean_config("json_query", {"url": s.url, "json_path": path, "operator": op, "expected": expected})
            return await check_json_query(cfg, 2, Ctx())

        r = await run("data.items[0].status", expected="ok")
        assert (r.ok, r.msg) == (True, "status = ok")
        r = await run("$.data.items[0].status", expected="down")
        assert (r.ok, r.msg) == (False, "status = ok, expected down")
        assert (await run("data.temp", "<", "30")).msg == "temp = 21.5"
        assert (await run("data.temp", ">", "30")).msg == "temp = 21.5, expected > 30"
        assert (await run("data.up", expected="true")).ok
        assert (await run("data.missing")).msg == "missing not found"
    async with Echo(b"<html>") as s:
        cfg = clean_config("json_query", {"url": s.url, "json_path": "x"})
        assert (await check_json_query(cfg, 2, Ctx())).msg == "response isn't JSON"
    async with Echo(b"{}", status=500) as s:
        assert (await check_json_query(cfg | {"url": s.url}, 2, Ctx())).msg == "HTTP 500"


KUMA_HTTP = {
    "name": "API",
    "type": "http",
    "url": "https://example.com/api",
    "method": "post",
    "headers": '{"X-Api-Key": "abc123", "Accept": "application/json"}',
    "body": '{"ping": true}',
    "httpBodyEncoding": "json",
    "authMethod": "basic",
    "basic_auth_user": "monitor",
    "basic_auth_pass": "s3cret",
}


def test_kuma_http_request_options():
    m, _ = convert(KUMA_HTTP)
    c = m["config"]
    assert (m["type"], c["method"], c["auth"], c["auth_user"]) == ("http", "POST", "basic", "monitor")
    assert c["headers"] == "X-Api-Key: abc123\nAccept: application/json" and c["body"] == '{"ping": true}'
    assert convert({**KUMA_HTTP, "headers": "[1]"}) == (None, "its request headers aren't a JSON object")
    assert "ntlm" in convert({**KUMA_HTTP, "authMethod": "ntlm"})[1]
    assert convert({**KUMA_HTTP, "method": "TRACE", "authMethod": None})[0]["config"]["method"] == "GET"


def test_kuma_json_query_and_keyword():
    m, _ = convert(
        {
            "name": "Temp",
            "type": "json-query",
            "url": "https://example.com/t",
            "jsonPath": "$.data.temp",
            "jsonPathOperator": "<",
            "expectedValue": 30,
        }
    )
    assert m["type"] == "json_query"
    assert {k: m["config"][k] for k in ("json_path", "operator", "expected")} == {
        "json_path": "$.data.temp",
        "operator": "<",
        "expected": "30",
    }
    old = convert(
        {"name": "T", "type": "json-query", "url": "https://example.com", "jsonPath": "status", "expectedValue": "ok"}
    )
    assert old[0]["config"]["operator"] == "=="
    with pytest.raises(ValueError, match="JSON path"):  # import_backup reports it and skips the monitor
        convert({"name": "T", "type": "json-query", "url": "https://example.com", "jsonPath": "$sum(x)"})
    kw = convert({"name": "K", "type": "keyword", "url": "https://example.com", "keyword": "Hi", "invertKeyword": 1})
    assert kw[0]["config"]["keyword"] == "Hi" and kw[0]["config"]["keyword_invert"] is True


async def test_kuma_import_seals_the_password(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    await db.open()
    try:
        res = await import_backup(db, json.dumps({"monitorList": [KUMA_HTTP]}))
        assert res["added"] == ["API"]
        cfg = json.loads((await db.one("SELECT config FROM monitors"))["config"])
        assert cfg["auth_password"].startswith("enc:v1:") and db.vault.open(cfg["auth_password"]) == "s3cret"
    finally:
        await db.close()


def test_monitor_form_has_the_new_fields(client):  # noqa: F811
    setup_admin(client)
    html = client.get("/monitors/new?type=json_query").text
    assert re.search(r'<textarea id="f-json_query-headers" name="headers"', html)
    assert 'id="f-http-auth_password" name="auth_password" type="password"' in html
    t = csrf(html)
    form = {"csrf": t, "type": "json_query", "name": "Temp", "url": "https://example.com/t", "json_path": "a[b"}
    assert "JSON path" in client.post("/monitors/new", data=form).text
    r = client.post("/monitors/new", data=form | {"json_path": "data.temp", "operator": "<", "expected": "30"})
    assert re.search(r"/monitors/\d+", str(r.url))
