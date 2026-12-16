"""T-210: optional HTTPS (self-signed or your own certificate), secure cookies, and trusted reverse proxies."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meshhound import __main__ as cli
from meshhound import tls
from meshhound.web.app import create_app

needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl command not installed")


@needs_openssl
def test_self_signed_is_made_once_and_kept_private(tmp_path):
    cert, key = tls.self_signed(str(tmp_path))
    assert cert == str(tmp_path / "tls" / "cert.pem") and os.path.exists(key)
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "tls").st_mode) == 0o700
    before = Path(cert).read_text()
    assert tls.self_signed(str(tmp_path)) == (cert, key) and Path(cert).read_text() == before  # reused, not remade
    tls.check_pair(cert, key)
    text = subprocess.run(["openssl", "x509", "-in", cert, "-noout", "-text"], capture_output=True, text=True).stdout
    assert "DNS:meshhound.local" in text and "IP Address:127.0.0.1" in text


@needs_openssl
def test_fingerprint_matches_openssl(tmp_path):
    cert, _ = tls.self_signed(str(tmp_path))
    out = subprocess.run(
        ["openssl", "x509", "-in", cert, "-noout", "-fingerprint", "-sha256"], capture_output=True, text=True
    ).stdout
    assert tls.fingerprint(cert) == out.strip().split("=", 1)[1]
    # the first certificate of a chain file is the server's own
    chain = tmp_path / "chain.pem"
    chain.write_text(Path(cert).read_text() * 2)
    assert tls.fingerprint(str(chain)) == tls.fingerprint(cert)


def test_no_openssl_is_a_plain_error(tmp_path, monkeypatch):
    monkeypatch.setattr(tls.shutil, "which", lambda _n: None)
    with pytest.raises(tls.TLSError, match="openssl command is needed"):
        tls.self_signed(str(tmp_path))


def test_mismatched_files_are_refused(tmp_path):
    (tmp_path / "c.pem").write_text("not a certificate")
    with pytest.raises(tls.TLSError, match="can't use certificate"):
        tls.check_pair(str(tmp_path / "c.pem"), str(tmp_path / "c.pem"))


@pytest.fixture
def served(monkeypatch):
    runs = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: runs.append((app, kw)))
    return runs


@needs_openssl
def test_cli_tls_flag(tmp_path, served, capsys):
    assert cli.main(["--data", str(tmp_path), "serve", "--tls", "--port", "9443"]) == 0
    app, kw = served[0]
    assert kw["ssl_certfile"].endswith("tls/cert.pem") and kw["ssl_keyfile"].endswith("tls/key.pem")
    assert kw["proxy_headers"] is False  # handled in the app, with the trusted list
    out = capsys.readouterr().out
    assert "open https://<this-box>:9443/" in out and "Certificate SHA-256 fingerprint: " in out
    assert app.state.tls_fingerprint == tls.fingerprint(kw["ssl_certfile"])


@needs_openssl
def test_cli_tls_from_the_environment_and_own_cert(tmp_path, served, monkeypatch):
    monkeypatch.setenv("MESHHOUND_TLS", "1")
    assert cli.main(["--data", str(tmp_path), "serve"]) == 0
    assert "ssl_certfile" in served[-1][1]
    monkeypatch.delenv("MESHHOUND_TLS")
    cert, key = tls.self_signed(str(tmp_path / "own"))
    assert cli.main(["--data", str(tmp_path), "serve", "--cert", cert, "--key", key]) == 0
    assert served[-1][1]["ssl_certfile"] == cert


def test_cli_plain_http_by_default_and_bad_combos(tmp_path, served, capsys):
    assert cli.main(["--data", str(tmp_path), "serve"]) == 0
    assert "ssl_certfile" not in served[-1][1]
    assert "open http://" in capsys.readouterr().out
    assert cli.main(["--data", str(tmp_path), "serve", "--cert", "/nope.pem"]) == 2
    assert "--cert and --key go together" in capsys.readouterr().err


def login(c):
    c.post("/setup", data={"username": "admin", "password": "correct horse", "password2": "correct horse"})
    return c.cookies


def session_cookie_header(c, **kw):
    r = c.post(
        "/setup",
        data={"username": "admin", "password": "correct horse", "password2": "correct horse"},
        follow_redirects=False,
        **kw,
    )
    return next(v for k, v in r.headers.multi_items() if k == "set-cookie" and v.startswith("mh_session="))


def test_cookie_is_secure_over_https(tmp_path):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path), start_hub=False)
    with TestClient(app, base_url="https://testserver") as c:
        assert "secure" in session_cookie_header(c).lower()


def test_cookie_is_not_secure_over_http(tmp_path):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path), start_hub=False)
    with TestClient(app) as c:
        assert "secure" not in session_cookie_header(c).lower()


def test_trusted_proxy_makes_it_https(tmp_path):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path), start_hub=False, forwarded_allow_ips="testclient")
    with TestClient(app) as c:
        hdr = session_cookie_header(c, headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "192.168.1.50"})
        assert "secure" in hdr.lower()
        session = hdr.split(";", 1)[0]  # the client won't send a secure cookie over its plain-http test link
        c.cookies.clear()
        html = c.get("/settings", headers={"X-Forwarded-Proto": "https", "Cookie": session}).text
        assert "over <b>HTTPS</b> (through a proxy)" in html


def test_untrusted_proxy_headers_are_ignored(tmp_path):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path), start_hub=False)  # trusts 127.0.0.1 only
    with TestClient(app) as c:
        assert "secure" not in session_cookie_header(c, headers={"X-Forwarded-Proto": "https"}).lower()
        assert "plain <b>HTTP</b>" in c.get("/settings", headers={"X-Forwarded-Proto": "https"}).text


def test_settings_shows_the_fingerprint(tmp_path):
    app = create_app(str(tmp_path / "w.db"), str(tmp_path), start_hub=False, tls_fingerprint="AB:CD:EF")
    with TestClient(app, base_url="https://testserver") as c:
        login(c)
        assert "AB:CD:EF" in c.get("/settings").text


def test_healthcheck(monkeypatch):
    seen = []

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(url, timeout, context):
        seen.append((url, context is not None))
        return Resp()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setenv("MESHHOUND_PORT", "8787")
    monkeypatch.delenv("MESHHOUND_TLS", raising=False)
    monkeypatch.delenv("MESHHOUND_TLS_CERT", raising=False)
    assert cli.main(["healthcheck"]) == 0
    monkeypatch.setenv("MESHHOUND_TLS", "true")
    assert cli.main(["healthcheck"]) == 0
    assert seen == [("http://127.0.0.1:8787/healthz", False), ("https://127.0.0.1:8787/healthz", True)]

    def down(*a, **k):
        raise OSError("Connection refused")

    monkeypatch.setattr("urllib.request.urlopen", down)
    assert cli.main(["healthcheck"]) == 1
