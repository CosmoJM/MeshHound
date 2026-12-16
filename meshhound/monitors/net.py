"""Network checks beyond HTTP: TLS certificate expiry on any port, mail server greetings, and domain expiry (RDAP)."""

from __future__ import annotations

import asyncio
import calendar
import re
import socket
import ssl
import time
from datetime import UTC, datetime

import httpx

from . import Ctx, Result, _ms
from .reach import family, mismatch, why_no_address
from .web import _tls

MAIL_PROTOCOLS = ("smtp", "imap", "pop3")
PORTS = {"smtp": (25, 465), "imap": (143, 993), "pop3": (110, 995)}  # (plain or STARTTLS, implicit TLS)
GREETING = {"smtp": "220", "imap": "* OK", "pop3": "+OK"}
GOODBYE = {"smtp": b"QUIT\r\n", "imap": b"a2 LOGOUT\r\n", "pop3": b"QUIT\r\n"}
RDAP = "https://rdap.org/domain/"  # a public bootstrap service: redirects to the registry's own RDAP server


class Refused(Exception):
    """The server answered, but not the way the protocol says it should."""


# --- talking to mail servers --------------------------------------------------------
async def _reply(r: asyncio.StreamReader, proto: str) -> str:
    """One reply from the server. SMTP replies can span lines ('250-…' until '250 …'); IMAP's untagged lines
    before a tagged answer are skipped by the caller."""
    lines: list[str] = []
    while len(lines) < 50:
        raw = await r.readline()
        if not raw:
            raise Refused("connection closed" + (f" after: {lines[-1][:60]}" if lines else " without a greeting"))
        lines.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
        line = lines[-1]
        if proto != "smtp" or len(line) < 4 or line[3] != "-":
            break
    return "\n".join(lines)


async def _starttls(r: asyncio.StreamReader, w: asyncio.StreamWriter, proto: str, tls: ssl.SSLContext, sni: str):
    if proto == "smtp":
        w.write(b"EHLO meshhound.local\r\n")
        ehlo = await _reply(r, proto)
        if not ehlo.startswith("250"):
            raise Refused(f"EHLO refused: {ehlo[:60]}")
        if "STARTTLS" not in ehlo.upper():
            raise Refused("server doesn't offer STARTTLS")
        w.write(b"STARTTLS\r\n")
        ok = "220"
    elif proto == "imap":
        w.write(b"a1 STARTTLS\r\n")
        ok = "a1 OK"
    else:
        w.write(b"STLS\r\n")
        ok = "+OK"
    answer = await _reply(r, proto)
    while proto == "imap" and answer.startswith("* "):
        answer = await _reply(r, proto)
    if not answer.startswith(ok):
        raise Refused(f"STARTTLS refused: {answer[:60]}")
    await w.start_tls(tls, server_hostname=sni)


async def _open(host: str, port: int, proto: str | None, mode: str, tls: ssl.SSLContext, sni: str, family: int = 0):
    """Connect (mode: none, implicit or starttls) and read a mail server's greeting -> (reader, writer, greeting).
    family: socket.AF_INET or AF_INET6 to use only that kind of address; 0 for either."""
    implicit = mode == "implicit"
    r, w = await asyncio.open_connection(
        host, port, ssl=tls if implicit else None, server_hostname=sni if implicit else None, family=family
    )
    greeting = ""
    try:
        if proto:
            greeting = await _reply(r, proto)
            if not greeting.startswith(GREETING[proto]):
                raise Refused(f"unexpected greeting: {greeting.splitlines()[0][:80]}")
            if mode == "starttls":
                await _starttls(r, w, proto, tls, sni)
    except BaseException:
        await _close(w)
        raise
    return r, w, greeting


async def _goodbye(r: asyncio.StreamReader, w: asyncio.StreamWriter, proto: str) -> None:
    """QUIT or LOGOUT, and a short wait for the answer: polite, never required."""
    try:
        w.write(GOODBYE[proto])
        await asyncio.wait_for(w.drain(), 1)
        await asyncio.wait_for(r.readline(), 1)
    except (OSError, TimeoutError, ssl.SSLError):
        pass


async def _close(w: asyncio.StreamWriter) -> None:
    w.close()
    try:
        await asyncio.wait_for(w.wait_closed(), 2)
    except Exception:
        pass


def _failed(e: BaseException) -> Result:
    if isinstance(e, ssl.SSLCertVerificationError):
        if e.verify_code == 10:  # X509_V_ERR_CERT_HAS_EXPIRED
            return Result(False, None, "certificate has expired")
        return Result(False, None, f"not trusted: {e.verify_message or e.reason}"[:120])
    if isinstance(e, ssl.SSLError):
        return Result(False, None, f"TLS error: {e.reason or e}"[:120])
    if isinstance(e, TimeoutError):
        return Result(False, None, "timeout")
    if isinstance(e, Refused):
        return Result(False, None, str(e)[:120])
    return Result(False, None, (getattr(e, "strerror", None) or type(e).__name__)[:120])


def _host(cfg: dict) -> str:
    return (cfg.get("host") or "").strip().removeprefix("[").removesuffix("]")


def validate_port(cfg: dict) -> None:
    if cfg.get("port") is not None and not 0 < cfg["port"] < 65536:
        raise ValueError("Port: use 1 to 65535")
    if (cfg.get("warn_days") or 0) < 0:
        raise ValueError("Days: use 0 or more")


# --- reading a certificate without verifying it --------------------------------------
# With verification off, getpeercert() returns {}. The standard library has no public DER parser, so this walks the
# few fields of the certificate it needs (RFC 5280): tbsCertificate -> [version], serial, algorithm, issuer, validity.
def _tlv(der: bytes, pos: int) -> tuple[int, int, int]:
    """(tag, start, end) of the DER element at pos."""
    tag, n = der[pos], der[pos + 1]
    pos += 2
    if n & 0x80:
        size = n & 0x7F
        if not 1 <= size <= 4:
            raise ValueError("bad length")
        n = int.from_bytes(der[pos : pos + size], "big")
        pos += size
    if pos + n > len(der):
        raise ValueError("truncated")
    return tag, pos, pos + n


def _children(der: bytes, start: int, end: int) -> list[tuple[int, int, int]]:
    out = []
    while start < end:
        out.append(_tlv(der, start))
        start = out[-1][2]
    return out


_OID_CN, _OID_O = b"\x55\x04\x03", b"\x55\x04\x0a"


def _issuer_name(der: bytes, start: int, end: int) -> str:
    found = {}
    for _, s, e in _children(der, start, end):  # each RDN is a SET of type-and-value pairs
        for _, s2, e2 in _children(der, s, e):
            (_, os_, oe), (vtag, vs, ve) = _children(der, s2, e2)[:2]
            value = der[vs:ve].decode("utf-16-be" if vtag == 0x1E else "utf-8", "replace")
            found.setdefault(der[os_:oe], value)
    return found.get(_OID_CN) or found.get(_OID_O) or ""


def cert_facts(der: bytes) -> tuple[float, str]:
    """(notAfter as epoch seconds, issuer CN, or O when it has no CN) of a DER certificate."""
    try:
        _, s, e = _tlv(der, 0)  # Certificate
        _, s, e = _tlv(der, s)  # tbsCertificate
        fields = _children(der, s, e)
        if fields[0][0] == 0xA0:  # explicit [0] version
            fields = fields[1:]
        issuer, validity = fields[2], fields[3]
        tag, s, e = _children(der, validity[1], validity[2])[1]  # notAfter
        text = der[s:e].decode("ascii")
        if tag == 0x17:  # UTCTime YYMMDDHHMMSSZ: years 50-99 are 19xx (RFC 5280)
            text = ("19" if int(text[:2]) >= 50 else "20") + text
        elif tag != 0x18:  # GeneralizedTime YYYYMMDDHHMMSSZ
            raise ValueError("not a time")
        when = calendar.timegm(time.strptime(text, "%Y%m%d%H%M%SZ"))
        return float(when), _issuer_name(der, issuer[1], issuer[2])
    except (IndexError, ValueError, UnicodeDecodeError):
        raise ValueError("can't read the certificate") from None


def _days(n: int) -> str:
    return f"{n} day" if n == 1 else f"{n} days"


def expiry(when: float, warn: int, note: str = "", ms: float | None = None) -> Result:
    """Down when `when` has passed or is fewer than `warn` days away; the message says how long and adds the note."""
    now, tail = time.time(), f" ({note})" if note else ""
    if when <= now:
        ago = int((now - when) // 86400)
        return Result(False, ms, ("expired today" if not ago else f"expired {_days(ago)} ago") + tail)
    left = int((when - now) // 86400)
    return Result(left >= warn, ms, ("expires today" if not left else f"expires in {_days(left)}") + tail)


# --- TLS certificate --------------------------------------------------------------------
async def check_tls_cert(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    host = _host(cfg)
    sni = (cfg.get("server_name") or "").strip() or host
    proto = cfg.get("starttls") or "none"
    tls = _tls(not cfg.get("ignore_trust"))
    want = family(cfg)
    if why := mismatch(host, want):
        return Result(False, None, why)
    t0 = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            r, w, _ = await _open(
                host,
                int(cfg.get("port") or 443),
                None if proto == "none" else proto,
                "implicit" if proto == "none" else "starttls",
                tls,
                sni,
                want,
            )
            try:
                der = w.get_extra_info("ssl_object").getpeercert(binary_form=True)
                if proto != "none":
                    await _goodbye(r, w, proto)
            finally:
                await _close(w)
    except socket.gaierror as e:
        return Result(False, None, await why_no_address(host, want) or _failed(e).msg)
    except (OSError, TimeoutError, Refused) as e:
        return _failed(e)
    ms = _ms(t0)
    try:
        when, issuer = cert_facts(der or b"")
    except ValueError as e:
        return Result(False, ms, str(e))
    return expiry(when, int(cfg.get("warn_days") or 0), issuer, ms)


# --- mail server ------------------------------------------------------------------------
async def check_mail(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    """Connect, read the greeting and say goodbye. It never logs in."""
    proto = cfg.get("protocol") or "smtp"
    mode = cfg.get("tls") or "none"
    port = cfg.get("port") or PORTS[proto][mode == "implicit"]
    host = _host(cfg)
    t0 = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            r, w, greeting = await _open(host, int(port), proto, mode, _tls(not cfg.get("ignore_tls")), host)
            try:
                await _goodbye(r, w, proto)
            finally:
                await _close(w)
    except (OSError, TimeoutError, Refused) as e:
        return _failed(e)
    ms = _ms(t0)
    first = greeting.splitlines()[0]
    expect = (cfg.get("expect") or "").strip()
    if expect and expect not in greeting:
        return Result(False, ms, f"greeting doesn't contain '{expect[:30]}': {first[:60]}")
    return Result(True, ms, first[:120])


# --- domain expiry ----------------------------------------------------------------------
_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")
_TLD = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")


def domain_name(text: str) -> str:
    """A registrable-looking name in ASCII (international names become xn--…), or ValueError."""
    bad = ValueError("Domain: use a registered name like example.com, without http:// or a path")
    name = (text or "").strip().lower().rstrip(".")
    try:
        name = name.encode("idna").decode("ascii")
    except UnicodeError:
        raise bad from None
    labels = name.split(".")
    if len(name) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(p) for p in labels):
        raise bad
    if not _TLD.fullmatch(labels[-1]):
        raise bad
    return name


def validate_domain(cfg: dict) -> None:
    cfg["domain"] = domain_name(cfg.get("domain") or "")
    validate_port(cfg)


async def check_domain(cfg: dict, timeout: float, ctx: Ctx) -> Result:
    try:
        name = domain_name(cfg.get("domain") or "")
    except ValueError as e:
        return Result(False, None, str(e))
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(
            verify=_tls(True),
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "MeshHound", "Accept": "application/rdap+json, application/json"},
        ) as c:
            r = await c.get(RDAP + name)
    except httpx.TimeoutException:
        return Result(False, None, "timeout")
    except httpx.HTTPError as e:
        return Result(False, None, (str(e) or type(e).__name__)[:120])
    ms = _ms(t0)
    if r.status_code == 404:
        return Result(False, ms, "domain not found (or its registry has no RDAP service)")
    if r.status_code != 200:
        return Result(False, ms, f"RDAP lookup failed: HTTP {r.status_code}")
    try:
        doc = r.json()
    except ValueError:
        return Result(False, ms, "RDAP answer isn't JSON")
    events = doc.get("events") if isinstance(doc, dict) else None
    date = next(
        (
            e.get("eventDate")
            for e in events or []
            if isinstance(e, dict) and e.get("eventAction") == "expiration" and e.get("eventDate")
        ),
        None,
    )
    if not date:
        return Result(True, ms, "no expiry date published")
    try:
        when = datetime.fromisoformat(str(date))
    except ValueError:
        return Result(False, ms, f"can't read the expiry date '{str(date)[:30]}'")
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return expiry(when.timestamp(), int(cfg.get("warn_days") or 0), f"{when.astimezone(UTC):%Y-%m-%d}", ms)
