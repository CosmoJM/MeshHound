"""Ping without root: ICMP echo over an unprivileged datagram socket.

Linux lets a process send ICMP echo requests on a SOCK_DGRAM socket when its group is in
`net.ipv4.ping_group_range` (systemd sets it to every group by default; Docker does too). The kernel fills in
the identifier and only hands this socket the replies to its own requests, so no root and no CAP_NET_RAW.
"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import time

ECHO_REQUEST = {socket.AF_INET: 8, socket.AF_INET6: 128}
ECHO_REPLY = {socket.AF_INET: 0, socket.AF_INET6: 129}
PROTO = {socket.AF_INET: socket.IPPROTO_ICMP, socket.AF_INET6: socket.IPPROTO_ICMPV6}


class NotAllowed(Exception):
    """This process may not open an ICMP datagram socket (ping_group_range, or no IPv6)."""


def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def echo_request(family: int, seq: int, token: bytes) -> bytes:
    """An echo request; the kernel rewrites the identifier (and the checksum for IPv6)."""
    head = struct.pack("!BBHHH", ECHO_REQUEST[family], 0, 0, 0, seq)
    return struct.pack("!BBHHH", ECHO_REQUEST[family], 0, checksum(head + token), 0, seq) + token


def is_reply(family: int, packet: bytes, seq: int, token: bytes) -> bool:
    if family == socket.AF_INET and packet and packet[0] >> 4 == 4:  # some kernels include the IP header
        packet = packet[(packet[0] & 0x0F) * 4 :]
    if len(packet) < 8:
        return False
    kind, _code, _sum, _ident, rseq = struct.unpack("!BBHHH", packet[:8])
    return kind == ECHO_REPLY[family] and rseq == seq and packet[8:] == token


async def resolve(host: str, family: int = socket.AF_UNSPEC) -> tuple[int, str]:
    """(family, address) for a host name or address, in one family or (AF_UNSPEC) IPv4 first when a name has both."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, family=family, type=socket.SOCK_DGRAM)
    infos.sort(key=lambda i: i[0] != socket.AF_INET)
    family, *_, addr = infos[0]
    return family, addr[0]


async def ping(family: int, address: str, timeout: float) -> float | None:
    """Round-trip time in ms, or None on timeout. Raises NotAllowed when unprivileged ICMP isn't permitted."""
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM, PROTO[family])
    except (PermissionError, OSError) as e:
        raise NotAllowed(str(e)) from None
    loop = asyncio.get_running_loop()
    seq, token = int.from_bytes(os.urandom(2), "big"), os.urandom(16)
    try:
        sock.setblocking(False)
        t0 = time.monotonic()
        await loop.sock_sendto(sock, echo_request(family, seq, token), (address, 0))
        deadline = t0 + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                packet = await asyncio.wait_for(loop.sock_recv(sock, 1024), left)
            except TimeoutError:
                return None
            if is_reply(family, packet, seq, token):
                return round((time.monotonic() - t0) * 1000, 2)
        return None
    finally:
        sock.close()
