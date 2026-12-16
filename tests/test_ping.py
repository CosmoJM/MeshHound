"""T-209: ping without root (unprivileged ICMP), the ping command as a fallback, and IPv6."""

import socket
import stat

import pytest

from meshhound import monitors
from meshhound.monitors import NO_PING, Ctx, check_internet, check_ping, check_tcp, icmp, parse_anchor

V4, V6 = socket.AF_INET, socket.AF_INET6


def as_reply(family, request: bytes) -> bytes:
    return bytes([icmp.ECHO_REPLY[family]]) + request[1:]


@pytest.mark.parametrize("family", [V4, V6])
def test_echo_request_and_reply_match(family):
    req = icmp.echo_request(family, 513, b"token-0123456789")
    assert req[0] == icmp.ECHO_REQUEST[family] and len(req) == 8 + 16
    assert icmp.checksum(req) == 0  # a valid ICMP checksum sums to zero
    rep = as_reply(family, req)
    assert icmp.is_reply(family, rep, 513, b"token-0123456789")
    assert not icmp.is_reply(family, rep, 514, b"token-0123456789")
    assert not icmp.is_reply(family, rep, 513, b"another-token-xx")
    assert not icmp.is_reply(family, req, 513, b"token-0123456789")  # our own request is not a reply
    assert not icmp.is_reply(family, b"\0\0", 513, b"")


def test_reply_with_an_ip_header_in_front():
    rep = as_reply(V4, icmp.echo_request(V4, 7, b"abc"))
    header = bytes([0x45]) + bytes(19)  # IPv4, 20-byte header
    assert icmp.is_reply(V4, header + rep, 7, b"abc")


@pytest.fixture
def resolved(monkeypatch):
    calls = []

    def use(family, addr):
        async def resolve(host):
            calls.append(host)
            return family, addr

        monkeypatch.setattr(icmp, "resolve", resolve)
        return calls

    return use


async def test_unprivileged_icmp_is_used_first(monkeypatch, resolved):
    hosts = resolved(V4, "192.168.1.1")

    async def ping(family, addr, timeout):
        return 3.25

    monkeypatch.setattr(icmp, "ping", ping)
    monkeypatch.setattr(monitors.shutil, "which", lambda _n: pytest.fail("the ping command should not run"))
    r = await check_ping({"host": "192.168.1.1"}, 2, Ctx())
    assert (r.ok, r.ms, r.msg) == (True, 3.25, "reply")
    r = await check_ping({"host": "[::1]"}, 2, Ctx())
    assert hosts == ["192.168.1.1", "::1"]  # brackets dropped


async def test_no_reply_and_errors(monkeypatch, resolved):
    resolved(V4, "192.168.1.9")

    async def silent(family, addr, timeout):
        return None

    monkeypatch.setattr(icmp, "ping", silent)
    assert (await check_ping({"host": "192.168.1.9"}, 1, Ctx())).msg == "no reply"

    async def unreachable(family, addr, timeout):
        raise OSError(101, "Network is unreachable")

    monkeypatch.setattr(icmp, "ping", unreachable)
    assert (await check_ping({"host": "192.168.1.9"}, 1, Ctx())).msg == "Network is unreachable"


async def test_unresolvable_and_invalid_hosts(monkeypatch):
    async def fail(host):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(icmp, "resolve", fail)
    assert (await check_ping({"host": "nas.local"}, 1, Ctx())).msg == "can't resolve host"
    assert (await check_ping({"host": "-f"}, 1, Ctx())).msg == "invalid host"
    assert (await check_ping({"host": "a;b"}, 1, Ctx())).msg == "invalid host"


def fake_ping_command(tmp_path, monkeypatch, out: str, code: int = 0):
    log = tmp_path / "args"
    script = tmp_path / "ping"
    script.write_text(f'#!/bin/sh\necho "$@" > {log}\necho "{out}"\nexit {code}\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(tmp_path))

    async def not_allowed(family, addr, timeout):
        raise icmp.NotAllowed("ping_group_range")

    monkeypatch.setattr(icmp, "ping", not_allowed)
    return log


async def test_falls_back_to_the_ping_command(tmp_path, monkeypatch, resolved):
    resolved(V4, "192.168.1.1")
    log = fake_ping_command(tmp_path, monkeypatch, "64 bytes from 192.168.1.1: icmp_seq=1 ttl=64 time=1.52 ms")
    r = await check_ping({"host": "router.local"}, 2, Ctx())
    assert (r.ok, r.ms) == (True, 1.52)
    assert log.read_text().split() == ["-c", "1", "-W", "2", "-n", "--", "192.168.1.1"]


async def test_ping_command_gets_dash_6_for_ipv6(tmp_path, monkeypatch, resolved):
    resolved(V6, "fd00::1")
    log = fake_ping_command(tmp_path, monkeypatch, "1 packets transmitted, 0 received, 100% packet loss", code=1)
    r = await check_ping({"host": "fd00::1"}, 1, Ctx())
    assert (r.ok, r.msg) == (False, "no reply")
    assert log.read_text().split()[0] == "-6"


async def test_clear_message_when_nothing_can_ping(tmp_path, monkeypatch, resolved):
    resolved(V4, "192.168.1.1")
    fake_ping_command(tmp_path, monkeypatch, "ping: socket: Operation not permitted", code=2)
    assert (await check_ping({"host": "192.168.1.1"}, 1, Ctx())).msg == NO_PING
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert (await check_ping({"host": "192.168.1.1"}, 1, Ctx())).msg == NO_PING
    assert "TCP port monitor" in NO_PING


async def test_real_unprivileged_ping_to_localhost():
    try:
        ms = await icmp.ping(V4, "127.0.0.1", 2)
    except icmp.NotAllowed:
        pytest.skip("this machine doesn't allow ICMP datagram sockets (net.ipv4.ping_group_range)")
    assert ms is not None and ms < 1000


@pytest.mark.parametrize(
    ("anchor", "want"),
    [
        ("1.1.1.1:53", ("1.1.1.1", 53)),
        ("dns.example.com", ("dns.example.com", 53)),
        ("nas.local:445", ("nas.local", 445)),
        ("[2606:4700:4700::1111]:53", ("2606:4700:4700::1111", 53)),
        ("[::1]", ("::1", 53)),
        ("2001:db8::1", ("2001:db8::1", 53)),
        ("  9.9.9.9:853 ", ("9.9.9.9", 853)),
    ],
)
def test_parse_anchor(anchor, want):
    assert parse_anchor(anchor) == want


@pytest.mark.parametrize("bad", ["1.1.1.1:dns", "[::1]:0", ":53", "[::1]:70000"])
def test_bad_anchor_is_reported(bad):
    with pytest.raises(ValueError, match="bad anchor"):
        parse_anchor(bad)


async def test_internet_check_names_a_bad_anchor():
    r = await check_internet({"anchors": "1.1.1.1:53, [::1]:x"}, 1, Ctx())
    assert not r.ok and "bad anchor '[::1]:x'" in r.msg


async def test_tcp_drops_brackets(monkeypatch):
    seen = []

    async def connect(host, port):
        seen.append((host, port))
        raise OSError(111, "Connection refused")

    monkeypatch.setattr(monitors.asyncio, "open_connection", connect)
    r = await check_tcp({"host": "[fd00::2]", "port": 445}, 1, Ctx())
    assert seen == [("fd00::2", 445)] and r.msg == "Connection refused"
