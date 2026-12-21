"""T-407: IPv4-only and IPv6-only monitors, DNS over a chosen server, ICMP blocked, captive portals."""

import asyncio
import socket
import struct

import dns.flags
import dns.message
import dns.rrset
import pytest

from meshhound import monitors
from meshhound.kuma import convert
from meshhound.monitors import ICMP_BLOCKED, Ctx, check_dns, check_internet, check_ping, check_tcp, clean_config, icmp
from meshhound.monitors.net import check_tls_cert
from meshhound.monitors.web import check_http
from tests.localservers import HttpStub

V4, V6 = socket.AF_INET, socket.AF_INET6


def v6_loopback() -> bool:
    try:
        with socket.socket(V6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.fixture
def names(monkeypatch):
    """nas.local has only an IPv4 address (127.0.0.1, so local servers answer); gone.local has none."""
    real = socket.getaddrinfo

    def fake(host, port, family=0, type=0, proto=0, flags=0):
        name = host.decode() if isinstance(host, bytes) else host  # httpx's resolver passes bytes
        if name in ("nas.local", "gone.local"):
            if name == "gone.local" or family == V6:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return [(V4, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or 0)))]
        return real(host, port, family, type, proto, flags)

    monkeypatch.setattr(socket, "getaddrinfo", fake)


@pytest.fixture
async def http():
    stub = HttpStub()
    await stub.start()
    try:
        yield stub
    finally:
        await stub.stop()


# --- address family -----------------------------------------------------------------------
def test_family_field_and_ipv6_literals_are_accepted():
    for mtype in ("ping", "tcp", "http", "json_query", "tls_cert"):
        assert any(f.name == "family" for f in monitors.TYPES[mtype]["fields"])
    assert clean_config("tcp", {"host": "[fd00::2]", "port": "22"})["family"] == "Any"  # saved before: Any
    assert clean_config("ping", {"host": "fd00::1%eth0", "family": "IPv6 only"})["family"] == "IPv6 only"
    assert clean_config("tls_cert", {"host": "fd00::2", "port": "443"})["host"] == "fd00::2"
    assert clean_config("http", {"url": "http://[fd00::1]:8080/"})["url"] == "http://[fd00::1]:8080/"
    with pytest.raises(ValueError, match="Address family"):
        clean_config("tcp", {"host": "nas.local", "port": "22", "family": "IPv5"})


async def test_tcp_in_one_family(names, http):
    up = await check_tcp({"host": "nas.local", "port": http.port, "family": "IPv4 only"}, 2, Ctx())
    assert up.ok and up.msg == "port open"
    r = await check_tcp({"host": "nas.local", "port": http.port, "family": "IPv6 only"}, 2, Ctx())
    assert (r.ok, r.msg) == (False, "nas.local has no IPv6 address")
    r = await check_tcp({"host": "127.0.0.1", "port": http.port, "family": "IPv6 only"}, 2, Ctx())
    assert r.msg == "127.0.0.1 isn't an IPv6 address"
    r = await check_tcp({"host": "[fd00::2]", "port": 22, "family": "IPv4 only"}, 2, Ctx())
    assert r.msg == "fd00::2 isn't an IPv4 address"
    r = await check_tcp({"host": "gone.local", "port": 22, "family": "IPv6 only"}, 2, Ctx())
    assert not r.ok and "IPv6" not in r.msg  # doesn't resolve at all: the usual lookup error


async def test_ping_resolves_in_the_chosen_family(names, monkeypatch):
    sent = []

    async def ping(family, addr, timeout):
        sent.append((family, addr))
        return 1.5

    monkeypatch.setattr(icmp, "ping", ping)
    assert (await check_ping({"host": "nas.local", "family": "IPv4 only"}, 1, Ctx())).ok
    assert sent == [(V4, "127.0.0.1")]
    r = await check_ping({"host": "nas.local", "family": "IPv6 only"}, 1, Ctx())
    assert r.msg == "nas.local has no IPv6 address"
    r = await check_ping({"host": "192.168.1.1", "family": "IPv6 only"}, 1, Ctx())
    assert r.msg == "192.168.1.1 isn't an IPv6 address"


async def test_http_in_one_family(names, http):
    url = f"http://nas.local:{http.port}/"
    assert (await check_http({"url": url, "family": "IPv4 only"}, 2, Ctx())).msg == "HTTP 200"
    r = await check_http({"url": url, "family": "IPv6 only"}, 2, Ctx())
    assert (r.ok, r.msg) == (False, "nas.local has no IPv6 address")
    r = await check_http({"url": f"http://127.0.0.1:{http.port}/", "family": "IPv6 only"}, 2, Ctx())
    assert r.msg == "127.0.0.1 isn't an IPv6 address"
    r = await check_http({"url": "http://[fd00::1]:8080/", "family": "IPv4 only"}, 2, Ctx())
    assert r.msg == "fd00::1 isn't an IPv4 address"


async def test_tls_certificate_in_one_family(names):
    r = await check_tls_cert({"host": "nas.local", "port": 443, "family": "IPv6 only"}, 2, Ctx())
    assert r.msg == "nas.local has no IPv6 address"


@pytest.mark.skipif(not v6_loopback(), reason="no IPv6 loopback here")
async def test_ipv6_literals_over_loopback(http):
    server = await asyncio.start_server(lambda r, w: w.close(), "::1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        for fam in ("Any", "IPv6 only"):
            assert (await check_tcp({"host": "[::1]", "port": port, "family": fam}, 2, Ctx())).ok
    finally:
        server.close()
        await server.wait_closed()


# --- ICMP blocked -----------------------------------------------------------------------------
@pytest.fixture
def probes(monkeypatch):
    monkeypatch.setattr(monitors, "_probed", {})
    return lambda *ports: monkeypatch.setattr(monitors, "PROBE_PORTS", ports)


async def test_permission_error_says_icmp_is_blocked(monkeypatch, probes):
    async def refused(family, addr, timeout):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(icmp, "ping", refused)
    for packets in (1, 3):
        r = await check_ping({"host": "127.0.0.1", "packets": packets}, 1, Ctx())
        assert (r.ok, r.msg) == (False, ICMP_BLOCKED)
    assert "TCP monitor" in ICMP_BLOCKED


async def test_lost_ping_with_an_open_port_suggests_tcp(monkeypatch, probes, http):
    async def silent(family, addr, timeout):
        return None

    monkeypatch.setattr(icmp, "ping", silent)
    probes()
    assert (await check_ping({"host": "127.0.0.1"}, 1, Ctx())).msg == "no reply"
    monitors._probed.clear()
    probes(http.port)
    r = await check_ping({"host": "127.0.0.1"}, 1, Ctx())
    assert not r.ok and f"TCP port {http.port} answers" in r.msg and "ICMP looks blocked" in r.msg
    await http.stop()  # remembered for an hour: no new probe on the next check
    assert f"TCP port {http.port}" in (await check_ping({"host": "127.0.0.1"}, 1, Ctx())).msg
    await http.start()


# --- DNS over a chosen server -------------------------------------------------------------------
class DnsStub:
    """Answers any question with A 192.168.1.50, over UDP and TCP on one port. truncate: UDP answers are cut short,
    so the resolver must ask again over TCP."""

    def __init__(self, truncate=False, silent=False):
        self.truncate, self.silent, self.tcp_queries = truncate, silent, 0

    def answer(self, wire: bytes, cut: bool) -> bytes:
        q = dns.message.from_wire(wire)
        r = dns.message.make_response(q)
        if cut:
            r.flags |= dns.flags.TC
        else:
            r.answer.append(dns.rrset.from_text(q.question[0].name, 60, "IN", "A", "192.168.1.50"))
        return r.to_wire()

    async def start(self):
        stub = self

        class Udp(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                if not stub.silent:
                    self.transport.sendto(stub.answer(data, stub.truncate), addr)

        loop = asyncio.get_running_loop()
        for _ in range(20):  # DNS needs UDP and TCP on the same port; the free UDP port may be taken for TCP
            self.udp, _ = await loop.create_datagram_endpoint(Udp, local_addr=("127.0.0.1", 0))
            self.port = self.udp.get_extra_info("sockname")[1]
            try:
                self.tcp = await asyncio.start_server(self.handle, "127.0.0.1", self.port)
                return
            except OSError:
                self.udp.close()
        raise OSError("no port free for both UDP and TCP")

    async def handle(self, r, w):
        try:
            size = struct.unpack("!H", await r.readexactly(2))[0]
            self.tcp_queries += 1
            out = self.answer(await r.readexactly(size), False)
            w.write(struct.pack("!H", len(out)) + out)
            await w.drain()
        finally:
            w.close()

    async def stop(self):
        self.udp.close()
        self.tcp.close()
        await self.tcp.wait_closed()


@pytest.mark.parametrize("truncate", [False, True])
async def test_dns_asks_the_chosen_server(truncate):
    stub = DnsStub(truncate)
    await stub.start()
    try:
        cfg = {"hostname": "nas.example.com", "record": "A", "server": f"127.0.0.1:{stub.port}"}
        r = await check_dns(cfg, 2, Ctx())
        assert (r.ok, r.msg) == (True, "192.168.1.50")
        assert stub.tcp_queries == (1 if truncate else 0)
        r = await check_dns(cfg | {"expect": "192.168.1.51"}, 2, Ctx())
        assert not r.ok and r.msg == "got 192.168.1.50"
    finally:
        await stub.stop()


async def test_dns_server_that_does_not_answer():
    stub = DnsStub(silent=True)
    await stub.start()
    try:
        r = await check_dns({"hostname": "nas.example.com", "server": f"127.0.0.1:{stub.port}"}, 0.5, Ctx())
        assert (r.ok, r.msg) == (False, f"no answer from 127.0.0.1:{stub.port}")
    finally:
        await stub.stop()


def test_dns_server_setting_is_checked():
    ok = "192.168.1.1, 192.168.1.1:5353, [fd00::53]:5353, fd00::53"
    assert clean_config("dns", {"hostname": "nas.example.com", "server": ok})["server"] == ok
    for bad in ("dns.example.com", "192.168.1.1:99999", "[fd00::53]:x", "192.168.1"):
        with pytest.raises(ValueError, match="DNS server: use an IP address"):
            clean_config("dns", {"hostname": "nas.example.com", "server": bad})


# --- captive portals --------------------------------------------------------------------------
async def test_internet_check_with_an_http_204_endpoint(http):
    asked = []
    answer = {"code": 204}

    def status(path):
        asked.append(path)
        return answer["code"]

    http.status_for = status
    url = f"http://127.0.0.1:{http.port}/generate_204"
    anchors = f"127.0.0.1:{http.port}"
    r = await check_internet({"anchors": anchors}, 2, Ctx())
    assert r.ok and asked == []  # off unless chosen: monitors saved before work as they did
    r = await check_internet({"portal_check": "instead", "portal_url": url}, 2, Ctx())
    assert (r.ok, r.msg) == (True, "HTTP 204 check passed")
    r = await check_internet({"anchors": anchors, "portal_check": "also", "portal_url": url}, 2, Ctx())
    assert (r.ok, r.msg) == (True, "1/1 anchors reachable; HTTP 204 check passed")
    for code in (200, 302):
        answer["code"] = code
        r = await check_internet({"anchors": anchors, "portal_check": "also", "portal_url": url}, 2, Ctx())
        assert (r.ok, r.msg) == (False, f"A captive portal or proxy answered instead of the internet (HTTP {code})")
    assert asked == ["/generate_204"] * 4


def test_internet_settings():
    cfg = clean_config("internet", {})
    assert cfg["portal_check"] == "off" and cfg["portal_url"] == monitors.PORTAL_URL
    with pytest.raises(ValueError, match="HTTP 204 URL"):
        clean_config("internet", {"portal_check": "also", "portal_url": "ftp://192.168.1.10/"})


# --- Uptime Kuma ------------------------------------------------------------------------------
def test_kuma_ip_family_and_dns_port():
    base = {"name": "NAS", "type": "http", "url": "http://nas.local/"}
    assert convert(base | {"ipFamily": "ipv6"})[0]["config"]["family"] == "IPv6 only"
    assert convert(base | {"ipFamily": "ipv4"})[0]["config"]["family"] == "IPv4 only"
    assert convert(base | {"ipFamily": None})[0]["config"]["family"] == "Any"
    dns_mon = {"name": "DNS", "type": "dns", "hostname": "nas.example.com", "dns_resolve_type": "A"}
    m, _ = convert(dns_mon | {"dns_resolve_server": "192.168.1.1, fd00::53", "port": 5353})
    assert m["config"]["server"] == "192.168.1.1:5353, [fd00::53]:5353"
    m, _ = convert(dns_mon | {"dns_resolve_server": "192.168.1.1", "port": 53})
    assert m["config"]["server"] == "192.168.1.1"
    with pytest.raises(ValueError, match="DNS server"):  # Kuma also takes names; reported as skipped on import
        convert(dns_mon | {"dns_resolve_server": "adguard", "port": 53})
