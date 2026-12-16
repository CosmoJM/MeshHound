"""T-304b: TLS certificate expiry on any port, mail server greetings, domain expiry by RDAP, and their Kuma import."""

import asyncio
import functools
import shutil
import ssl
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import httpx
import pytest

from meshhound.kuma import convert
from meshhound.monitors import Ctx, clean_config, net
from tests.test_web import client, setup_admin  # noqa: F401

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl command not installed")


def make_cert(folder, days: int, name: str = "MeshHound Test") -> tuple[str, str]:
    cert, key = str(folder / f"{days}.pem"), str(folder / f"{days}.key")
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
            "-days", str(days), "-subj", f"/O=Example/CN={name}", "-keyout", key, "-out", cert,
            "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-addext", "keyUsage=critical,digitalSignature,keyCertSign",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return cert, key


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    return make_cert(tmp_path_factory.mktemp("tls"), 60)


def server_ctx(pair) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*pair)
    return ctx


@pytest.fixture
def trusted(pair, monkeypatch):
    """Checks trust the test certificate (and nothing else) when they verify."""
    real = net._tls

    def tls(verify: bool) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=pair[0]) if verify else real(False)

    monkeypatch.setattr(net, "_tls", tls)


class MailStub:
    """A mail server that greets, can switch to TLS on STARTTLS/STLS, and records what it was sent."""

    REPLIES: ClassVar[dict] = {
        "smtp": {
            "EHLO": b"250-mail.example.com\r\n250 STARTTLS\r\n",
            "STARTTLS": b"220 go ahead\r\n",
            "QUIT": b"221 bye\r\n",
        },
        "imap": {"a1 STARTTLS": b"a1 OK begin TLS\r\n", "a2 LOGOUT": b"* BYE\r\na2 OK done\r\n"},
        "pop3": {"STLS": b"+OK begin TLS\r\n", "QUIT": b"+OK bye\r\n"},
    }
    GREETINGS: ClassVar[dict] = {
        "smtp": b"220 mail.example.com ESMTP\r\n",
        "imap": b"* OK IMAP ready\r\n",
        "pop3": b"+OK POP3 ready\r\n",
    }

    def __init__(self, proto: str, tls: ssl.SSLContext, implicit: bool = False, greeting: bytes | None = None):
        self.proto, self.tls, self.implicit = proto, tls, implicit
        self.greeting = greeting or self.GREETINGS[proto]
        self.seen: list[str] = []

    async def __aenter__(self):
        self.srv = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self.tls if self.implicit else None)
        self.port = self.srv.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.srv.close()
        await self.srv.wait_closed()

    async def _handle(self, r, w):
        try:
            w.write(self.greeting)
            while line := await r.readline():
                cmd = line.decode().strip()
                self.seen.append(cmd)
                w.write(self.REPLIES[self.proto].get(cmd.split()[0] if self.proto == "smtp" else cmd, b"500 no\r\n"))
                await w.drain()
                if "STARTTLS" in cmd or cmd == "STLS":
                    await w.start_tls(self.tls)
                if cmd in ("QUIT", "a2 LOGOUT"):
                    break
        except (OSError, ssl.SSLError):
            pass
        finally:
            w.close()


async def test_tls_certificate_on_a_plain_tls_port(pair, trusted):
    async with MailStub("smtp", server_ctx(pair), implicit=True) as s:
        cfg = clean_config("tls_cert", {"host": "127.0.0.1", "port": str(s.port)})
        res = await net.check_tls_cert(cfg, 5, Ctx())
        assert res.ok and res.msg == "expires in 59 days (MeshHound Test)", res
        res = await net.check_tls_cert(cfg | {"warn_days": 90}, 5, Ctx())
        assert not res.ok and res.msg.startswith("expires in 59 days")
        res = await net.check_tls_cert(cfg | {"server_name": "nas.local"}, 5, Ctx())
        assert not res.ok and res.msg.startswith("not trusted") and "nas.local" in res.msg


async def test_untrusted_certificate_and_ignoring_trust(pair):
    async with MailStub("smtp", server_ctx(pair), implicit=True) as s:
        cfg = clean_config("tls_cert", {"host": "127.0.0.1", "port": str(s.port)})
        res = await net.check_tls_cert(cfg, 5, Ctx())
        assert not res.ok and res.msg.startswith("not trusted: self"), res
        res = await net.check_tls_cert(cfg | {"ignore_trust": True, "server_name": "nas.local"}, 5, Ctx())
        assert res.ok and res.msg == "expires in 59 days (MeshHound Test)"


@pytest.mark.parametrize("proto", ["smtp", "imap", "pop3"])
async def test_tls_certificate_after_starttls(pair, proto):
    async with MailStub(proto, server_ctx(pair)) as s:
        cfg = clean_config(
            "tls_cert", {"host": "127.0.0.1", "port": str(s.port), "starttls": proto, "ignore_trust": "on"}
        )
        res = await net.check_tls_cert(cfg, 5, Ctx())
        assert res.ok and res.msg.startswith("expires in 59 days"), res
        assert s.seen[-1] in ("QUIT", "a2 LOGOUT")


@pytest.mark.parametrize(
    ("proto", "mode", "sent"),
    [
        ("smtp", "none", ["QUIT"]),
        ("smtp", "starttls", ["EHLO meshhound.local", "STARTTLS", "QUIT"]),
        ("imap", "implicit", ["a2 LOGOUT"]),
        ("imap", "starttls", ["a1 STARTTLS", "a2 LOGOUT"]),
        ("pop3", "none", ["QUIT"]),
        ("pop3", "implicit", ["QUIT"]),
    ],
)
async def test_mail_greeting_and_a_polite_goodbye(pair, trusted, proto, mode, sent):
    async with MailStub(proto, server_ctx(pair), implicit=mode == "implicit") as s:
        cfg = clean_config("mail", {"host": "127.0.0.1", "port": str(s.port), "protocol": proto, "tls": mode})
        res = await net.check_mail(cfg, 5, Ctx())
        assert res.ok and res.msg == MailStub.GREETINGS[proto].decode().strip(), res
        assert s.seen == sent  # no login, ever


async def test_mail_down_cases(pair):
    async with MailStub("smtp", server_ctx(pair), greeting=b"554 go away\r\n") as s:
        cfg = clean_config("mail", {"host": "127.0.0.1", "port": str(s.port)})
        assert (await net.check_mail(cfg, 5, Ctx())).msg == "unexpected greeting: 554 go away"
    async with MailStub("smtp", server_ctx(pair)) as s:
        cfg = clean_config("mail", {"host": "127.0.0.1", "port": str(s.port), "expect": "Postfix"})
        res = await net.check_mail(cfg, 5, Ctx())
        assert not res.ok and res.msg.startswith("greeting doesn't contain 'Postfix'")
        res = await net.check_mail(cfg | {"expect": "", "tls": "starttls"}, 5, Ctx())
        assert not res.ok and res.msg.startswith("not trusted")  # the certificate is checked unless ignored
    port = s.port  # closed now
    assert not (await net.check_mail(cfg | {"port": port}, 2, Ctx())).ok

    async def mute(r, w):
        await r.read()
        w.close()

    silent = await asyncio.start_server(mute, "127.0.0.1", 0)
    try:
        cfg = cfg | {"port": silent.sockets[0].getsockname()[1]}
        assert (await net.check_mail(cfg, 0.3, Ctx())).msg == "timeout"
    finally:
        silent.close()


def test_certificate_reader_matches_openssl(pair, tmp_path):
    far = make_cert(tmp_path, 40000, "Far Future CA")[0]  # after 2049: GeneralizedTime instead of UTCTime
    for path, issuer in ((pair[0], "MeshHound Test"), (far, "Far Future CA")):
        der = ssl.PEM_cert_to_DER_cert(Path(path).read_text())
        end = subprocess.run(["openssl", "x509", "-in", path, "-noout", "-enddate"], capture_output=True, text=True)
        assert net.cert_facts(der) == (ssl.cert_time_to_seconds(end.stdout.strip().split("=", 1)[1]), issuer)
    with pytest.raises(ValueError, match="can't read"):
        net.cert_facts(der[:40])


def test_expiry_wording():
    now = time.time()
    assert net.expiry(now - 3 * 86400 - 60, 14, "R11").msg == "expired 3 days ago (R11)"
    assert net.expiry(now - 60, 14).msg == "expired today"
    assert net.expiry(now + 3600, 0).ok and net.expiry(now + 86400 + 60, 0).msg == "expires in 1 day"


def test_settings_are_checked():
    with pytest.raises(ValueError, match="Port"):
        clean_config("tls_cert", {"host": "nas.local", "port": "70000"})
    assert clean_config("mail", {"host": "nas.local"})["port"] is None  # the protocol's usual port
    assert clean_config("domain", {"domain": " Bücher.Example. "})["domain"] == "xn--bcher-kva.example"
    for bad in ("http://example.com", "example.com/x", "localhost", "-a.example", "example.123", "a..b.com"):
        with pytest.raises(ValueError, match="Domain"):
            clean_config("domain", {"domain": bad})


def rdap(monkeypatch, answer):
    """Route the RDAP lookup to `answer(request)` instead of the internet."""
    seen = []

    def handle(request):
        seen.append(str(request.url))
        if request.url.host == "rdap.org":  # the bootstrap service redirects to the registry
            return httpx.Response(302, headers={"Location": f"https://rdap.example.com{request.url.path}"})
        return answer(request)

    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle))
    )
    return seen


def expiring(days: float) -> dict:
    when = datetime.now(UTC) + timedelta(days=days)
    return {"events": [{"eventAction": "registration", "eventDate": "2001-01-01T00:00:00Z"},
                       {"eventAction": "expiration", "eventDate": when.strftime("%Y-%m-%dT%H:%M:%SZ")}]}  # fmt: skip


async def test_domain_expiry(monkeypatch):
    seen = rdap(monkeypatch, lambda r: httpx.Response(200, json=expiring(100.5)))
    cfg = clean_config("domain", {"domain": "example.com"})
    res = await net.check_domain(cfg, 5, Ctx())
    day = (datetime.now(UTC) + timedelta(days=100.5)).strftime("%Y-%m-%d")
    assert res.ok and res.msg == f"expires in 100 days ({day})", res
    assert seen == ["https://rdap.org/domain/example.com", "https://rdap.example.com/domain/example.com"]
    assert not (await net.check_domain(cfg | {"warn_days": 120}, 5, Ctx())).ok
    rdap(monkeypatch, lambda r: httpx.Response(200, json=expiring(-2)))
    assert (await net.check_domain(cfg, 5, Ctx())).msg.startswith("expired 2 days ago")


@pytest.mark.parametrize(
    ("answer", "ok", "msg"),
    [
        (httpx.Response(200, json={"events": [{"eventAction": "registration"}]}), True, "no expiry date published"),
        (httpx.Response(404, json={"errorCode": 404}), False, "domain not found"),
        (httpx.Response(429), False, "RDAP lookup failed: HTTP 429"),
        (httpx.Response(200, text="<html>"), False, "RDAP answer isn't JSON"),
    ],
)
async def test_domain_answers(monkeypatch, answer, ok, msg):
    rdap(monkeypatch, lambda r: answer)
    res = await net.check_domain(clean_config("domain", {"domain": "example.org"}), 5, Ctx())
    assert res.ok == ok and res.msg.startswith(msg)


def test_kuma_smtp_and_certificate_expiry():
    m, _ = convert({"name": "Mail", "type": "smtp", "hostname": "mail.example.com", "smtpSecurity": "starttls"})
    assert (m["type"], m["config"]["port"], m["config"]["tls"]) == ("mail", 25, "starttls")
    m, _ = convert({"name": "M", "type": "smtp", "hostname": "nas.local", "port": 465, "smtpSecurity": "secure"})
    assert (m["config"]["port"], m["config"]["tls"]) == (465, "implicit")
    assert "SMTP security" in convert({"name": "M", "type": "smtp", "hostname": "nas.local"})[1]
    web = convert({"name": "W", "type": "http", "url": "https://example.com", "expiryNotification": True})[0]
    assert web["config"]["tls_expiry_days"] == 14


def test_forms_and_domain_interval(client):  # noqa: F811
    setup_admin(client)
    for t in ("tls_cert", "mail"):
        assert f'id="f-{t}-host"' in client.get(f"/monitors/new?type={t}").text
    page = client.get("/monitors/new?type=domain").text
    assert 'id="f-interval" name="interval" inputmode="numeric" value="86400"' in page
