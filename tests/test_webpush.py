"""T-315: Web Push (RFC 8291 encryption, RFC 8292 VAPID), the push target, subscriptions, the service worker."""

import asyncio
import json
import shutil
import ssl
import time

import httpx
import pytest
from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto.PublicKey import ECC
from Crypto.Signature import DSS

from meshhound import db as dbmod
from meshhound import webpush
from meshhound.core import Hub
from meshhound.db import DB
from tests.test_core import FakeRadio, add_monitor, add_target
from tests.test_net_types import make_cert
from tests.test_templates import change
from tests.test_web import client, csrf, setup_admin  # noqa: F401

u = webpush.unb64u


def test_rfc8291_appendix_a():
    body = webpush.encrypt(
        b"When I grow up, I want to be a watermelon",
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        "BTBZMqHH6r4Tts7J_aSIgg",
        as_private=u("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
        salt=u("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert webpush.b64u(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3"
        "jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )
    with pytest.raises(ValueError):  # a point that isn't on the curve
        webpush.encrypt(b"x", webpush.b64u(b"\4" + b"\1" * 64), "BTBZMqHH6r4Tts7J_aSIgg")


def test_vapid_token():
    private, public = webpush.make_keys()
    header = webpush.vapid("https://push.example.com:8443/send/abc", private, public, "https://nas.local", now=1000)
    token, k = header.removeprefix("vapid t=").split(", k=")
    assert k == public
    head, claims, sig = token.split(".")
    assert json.loads(u(head)) == {"typ": "JWT", "alg": "ES256"}
    assert json.loads(u(claims)) == {
        "aud": "https://push.example.com:8443",
        "exp": 1000 + 12 * 3600,
        "sub": "https://nas.local",
    }
    key = webpush._point(u(public))
    DSS.new(key, "fips-186-3", encoding="binary").verify(SHA256.new(f"{head}.{claims}".encode()), u(sig))


@pytest.mark.parametrize(
    ("url", "allow", "ok"),
    [
        ("https://1.1.1.1/push/x", False, True),
        ("http://1.1.1.1/push/x", False, False),
        ("https://user:pw@1.1.1.1/x", False, False),
        ("https://127.0.0.1/x", False, False),
        ("https://192.168.1.20/x", False, False),
        ("https://[::ffff:10.0.0.1]/x", False, False),
        ("https://192.168.1.20/x", True, True),
        ("ftp://192.168.1.20/x", True, False),
    ],
)
async def test_endpoint_check(url, allow, ok):
    assert (await webpush.check_endpoint(url, allow) is None) == ok


def decrypt(body: bytes, ua: ECC.EccKey, secret: bytes) -> dict:
    """What the browser does with a message (RFC 8291 §3.4, receiving side)."""
    salt, as_public, data = body[:16], body[21:86], body[86:]
    shared = int((webpush._point(as_public).pointQ * ua.d).x).to_bytes(32)
    h = webpush._hmac
    ikm = h(h(secret, shared), b"WebPush: info\0" + webpush._raw(ua) + as_public + b"\1")
    prk = h(salt, ikm)
    cek, nonce = h(prk, b"Content-Encoding: aes128gcm\0\1")[:16], h(prk, b"Content-Encoding: nonce\0\1")[:12]
    plain = AES.new(cek, AES.MODE_GCM, nonce=nonce).decrypt_and_verify(data[:-16], data[-16:])
    assert plain.endswith(b"\2")
    return json.loads(plain[:-1])


class PushService:
    """A push service on 127.0.0.1 over TLS: records each request and answers `status`."""

    def __init__(self):
        self.status, self.got, self.port = 201, [], 0

    async def start(self, pair):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*pair)
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0, ssl=ctx)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, r, w):
        line, headers = await r.readline(), {}
        while (h := await r.readline()) not in (b"\r\n", b""):
            k, _, v = h.decode().partition(":")
            headers[k.strip().lower()] = v.strip()
        self.got.append((line.split()[1].decode(), headers, await r.readexactly(int(headers["content-length"]))))
        w.write(f"HTTP/1.1 {self.status} X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        await w.drain()
        w.close()


@pytest.fixture
async def world(tmp_path, monkeypatch):
    if not shutil.which("openssl"):
        pytest.skip("openssl command not installed")
    pair = make_cert(tmp_path, 30)
    monkeypatch.setattr(webpush, "client", lambda: httpx.AsyncClient(verify=ssl.create_default_context(cafile=pair[0])))
    svc = PushService()
    await svc.start(pair)
    db = DB(str(tmp_path / "p.db"))
    await db.open()
    hub = Hub(db, str(tmp_path))
    hub.radio = FakeRadio()
    try:
        yield hub, svc
    finally:
        if hub._flush_task:
            hub._flush_task.cancel()
        svc.server.close()
        await db.close()


async def subscribe(db, port: int) -> tuple[ECC.EccKey, bytes]:
    uid = await db.execute("INSERT INTO users(username, pw_hash, created) VALUES('viewer', 'x', ?)", (time.time(),))
    ua, secret = ECC.generate(curve="P-256"), b"0123456789abcdef"
    await db.execute(
        "INSERT INTO push_subs(user_id, endpoint, p256dh, auth, origin, created) VALUES(?,?,?,?,?,?)",
        (
            uid,
            f"https://127.0.0.1:{port}/wpush/1",
            webpush.b64u(webpush._raw(ua)),
            webpush.b64u(secret),
            "https://nas.local",
            0,
        ),
    )
    return ua, secret


async def test_alert_reaches_the_browser_and_gone_subscriptions_are_dropped(world):
    hub, svc = world
    db = hub.db
    mid = await add_monitor(db, "NAS")
    tid = await add_target(db, "webpush", {"title_tpl": "{{ monitor.name }} is {{ event }}"}, crit="info")
    await hub.send_test(tid)
    await hub.process_outbox()
    assert (await db.one("SELECT status, last_error FROM outbox"))["status"] == "dropped"  # nobody subscribed yet
    await db.execute("DELETE FROM outbox")
    ua, secret = await subscribe(db, svc.port)
    await hub.send_test(tid)
    await hub.process_outbox()
    assert svc.got == []  # a private address, and the setting doesn't allow it
    row = await db.one("SELECT status, last_error FROM outbox")
    assert row["status"] == "queued" and "private or local" in row["last_error"]
    await db.execute("DELETE FROM outbox")
    await db.set_setting("push_private_endpoints", True)
    await change(hub, mid, False)
    await hub.process_outbox()
    ((path, headers, body),) = svc.got
    assert path == "/wpush/1" and headers["content-encoding"] == "aes128gcm"
    assert headers["ttl"] == str(webpush.TTL) and headers["urgency"] == "high"
    claims = json.loads(u(headers["authorization"].removeprefix("vapid t=").split(".")[1]))
    assert claims["aud"] == f"https://127.0.0.1:{svc.port}" and claims["sub"] == "https://nas.local"
    msg = decrypt(body, ua, secret)
    assert msg == {"title": "NAS is down", "body": msg["body"], "url": f"/monitors/{mid}"} and "NAS" in msg["body"]
    assert (await db.one("SELECT status FROM outbox WHERE target_id=?", (tid,)))["status"] == "sent"
    svc.status = 410
    await hub.send_test(tid)
    await hub.process_outbox()
    assert await db.all("SELECT * FROM push_subs") == []
    assert (await db.one("SELECT status FROM outbox ORDER BY id DESC"))["status"] == "dropped"


async def test_held_while_the_internet_is_down(world):
    hub, _ = world
    tid = await add_target(hub.db, "webpush", {})
    net = await add_monitor(hub.db, "Internet", "internet")
    await change(hub, net, False)
    await hub.process_outbox()
    assert (await hub.db.one("SELECT status FROM outbox WHERE target_id=?", (tid,)))["status"] == "held"


def test_account_subscribe_and_user_delete(client):  # noqa: F811
    setup_admin(client)
    sub = {"endpoint": "https://1.1.1.1/wpush/abc", "p256dh": webpush.b64u(webpush._raw(ECC.generate(curve="P-256")))}
    sub["auth"] = webpush.b64u(b"0123456789abcdef")
    page = client.get("/account").text
    t, key = csrf(page), client.portal.call(webpush.vapid_keys, client.app.state.db)["public"]
    assert f'data-key="{key}"' in page
    post = lambda **kw: client.post("/account/push", data={"csrf": t, "do": "subscribe"} | sub | kw)  # noqa: E731
    assert post(endpoint="http://1.1.1.1/x").json() == {
        "ok": False,
        "msg": "Not turned on: the push address must be a plain https address.",
    }
    assert "keys don't work" in post(auth="c2hvcnQ").json()["msg"]
    assert post().json()["ok"] and post().json()["ok"]  # the same browser again replaces its row
    sql = client.app.state.db.all
    assert [r["origin"] for r in client.portal.call(sql, "SELECT * FROM push_subs")] == ["http://testserver"]
    assert "On for 1 browser of yours" in client.get("/account").text
    assert client.post("/account/push", data={"csrf": t, "do": "unsubscribe"} | sub).json()["ok"]
    assert client.portal.call(sql, "SELECT * FROM push_subs") == []
    post()
    client.post("/users/new", data={"csrf": t, "username": "viewer", "password": "correct horse", "role": "user"})
    viewer = client.portal.call(client.app.state.db.one, "SELECT id FROM users WHERE username='viewer'")["id"]
    client.portal.call(client.app.state.db.execute, "UPDATE push_subs SET user_id=?", (viewer,))
    client.post(f"/users/{viewer}/delete", data={"csrf": t})
    assert client.portal.call(sql, "SELECT * FROM push_subs") == []  # removed with the account


def test_push_target_form_service_worker_and_manifest(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/alerts").text)
    form = {"csrf": t, "kind": "webpush", "name": "Phones", "title_tpl": "{{ monitor.name }}", "digest_at": "08:00"}
    client.post("/targets/new", data=form)
    row = client.portal.call(client.app.state.db.one, "SELECT kind, config FROM targets")
    assert row["kind"] == "webpush" and json.loads(row["config"]) == {"title_tpl": "{{ monitor.name }}"}
    assert 'id="t1-title_tpl"' in client.get("/alerts").text and 'id="t1-url"' not in client.get("/alerts").text
    sw = client.get("/sw.js")
    assert sw.headers["content-type"].startswith("text/javascript") and sw.headers["service-worker-allowed"] == "/"
    assert 'const ROOT = "", VERSION = "' in sw.text and "__ROOT__" not in sw.text
    m = client.get("/manifest.webmanifest").json()
    assert [i["sizes"] for i in m["icons"]] == ["192x192", "512x512"] and m["scope"] == "/"
    assert client.get("/static/icon-512.png").content[:8] == b"\x89PNG\r\n\x1a\n"
    off = client.get("/offline")
    assert off.status_code == 200 and "Can't reach MeshHound" in off.text and "data-push" not in off.text


async def test_upgrade_from_v0_1_1(tmp_path, monkeypatch):
    path = str(tmp_path / "v011.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
    old = DB(path)
    await old.open()
    await old.close()
    monkeypatch.undo()
    new = DB(path)
    await new.open()
    try:
        assert await new.all("SELECT * FROM push_subs") == []
        assert "link" in [r["name"] for r in await new.all("PRAGMA table_info(outbox)")]
    finally:
        await new.close()
