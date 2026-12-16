"""Optional HTTPS: a self-signed certificate kept in the data folder, made with the openssl command.

No new Python dependency: the `openssl` command is on every Debian/Ubuntu system (ca-certificates needs it) and in
the Docker image. People with their own certificate pass --cert and --key instead.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import socket
import ssl
import subprocess  # nosec B404  # fixed argument list, no shell

DAYS = 3650  # a LAN appliance; the browser warning is the same for 1 year or 10


class TLSError(Exception):
    pass


def self_signed(data_dir: str) -> tuple[str, str]:
    """(cert, key) paths in <data>/tls, made on first use and reused after that."""
    folder = os.path.join(data_dir, "tls")
    cert, key = os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        return cert, key
    openssl = shutil.which("openssl")
    if not openssl:
        raise TLSError(
            "the openssl command is needed to make a certificate (apt install openssl), or pass --cert/--key"
        )
    os.makedirs(folder, mode=0o700, exist_ok=True)
    host = socket.gethostname() or "meshhound"
    names = (
        ",".join(dict.fromkeys(f"DNS:{n}" for n in (host, f"{host}.local", "meshhound.local", "localhost")))
        + ",IP:127.0.0.1"
    )
    old = os.umask(0o077)  # the key is readable by MeshHound's user only
    try:
        subprocess.run(  # nosec B603  # fixed arguments
            [
                openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-days", str(DAYS), "-subj", "/CN=MeshHound", "-addext", f"subjectAltName={names}",
                "-keyout", key, "-out", cert,
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )  # fmt: skip
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        detail = getattr(e, "stderr", b"") or b""
        raise TLSError(
            f"openssl couldn't make a certificate: {detail.decode(errors='replace').strip()[:200]}"
        ) from None
    finally:
        os.umask(old)
    return cert, key


def fingerprint(cert: str) -> str:
    """SHA-256 fingerprint, as browsers show it (AB:CD:...), so people can check the certificate warning."""
    with open(cert) as f:
        pem = f.read()
    end = "-----END CERTIFICATE-----"
    first = pem[pem.index("-----BEGIN CERTIFICATE-----") : pem.index(end) + len(end)]  # the server's own, in a chain
    der = ssl.PEM_cert_to_DER_cert(first)
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


def check_pair(cert: str, key: str) -> None:
    """Fail early, with a plain message, when the files can't be used."""
    try:
        ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(cert, key)
    except (OSError, ssl.SSLError) as e:
        raise TLSError(f"can't use certificate {cert} with key {key}: {e}") from None
