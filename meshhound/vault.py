"""Secrets at rest: Apprise URLs and the Bluetooth PIN are stored encrypted in the database.

The key is 32 random bytes in `secret.key` in the data directory, readable by MeshHound's user only. A stolen
database alone doesn't give away the secrets; the data directory as a whole does, so back it up as one.
Values are AES-256-GCM, stored as `enc:v1:` + base64(nonce, ciphertext, tag). Plain values from before this
was added are still read, and are encrypted the next time MeshHound starts.
"""

from __future__ import annotations

import base64
import os
import secrets as rnd

from Crypto.Cipher import AES  # nosec B413  # pycryptodome (maintained, already needed by meshcore), not the old pyCrypto

PREFIX = "enc:v1:"
KEY_FILE = "secret.key"


class VaultError(Exception):
    """A saved secret can't be read: the key file is missing or isn't the one it was saved with."""


class Vault:
    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, KEY_FILE)
        self._key: bytes | None = None

    @property
    def key(self) -> bytes:
        if self._key is None:
            self._key = self._load_or_create()
        return self._key

    def _load_or_create(self) -> bytes:
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            with open(self.path, "rb") as f:
                key = f.read()
            if len(key) != 32:
                raise VaultError(f"{KEY_FILE} is damaged (expected 32 bytes, found {len(key)})") from None
            return key
        key = rnd.token_bytes(32)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        return key

    def seal(self, value: str) -> str:
        """Encrypt a secret. Empty stays empty; an already sealed value is returned as it is."""
        if not value or value.startswith(PREFIX):
            return value
        nonce = rnd.token_bytes(12)
        ct, tag = AES.new(self.key, AES.MODE_GCM, nonce=nonce).encrypt_and_digest(value.encode())
        return PREFIX + base64.urlsafe_b64encode(nonce + ct + tag).decode()

    def open(self, value: str) -> str:
        """Decrypt a secret saved by `seal`. A plain value (saved before encryption) is returned as it is."""
        if not value or not value.startswith(PREFIX):
            return value
        try:
            raw = base64.urlsafe_b64decode(value[len(PREFIX) :])
            nonce, ct, tag = raw[:12], raw[12:-16], raw[-16:]
            return AES.new(self.key, AES.MODE_GCM, nonce=nonce).decrypt_and_verify(ct, tag).decode()
        except (ValueError, KeyError) as e:
            raise VaultError(
                f"can't read a saved secret: {KEY_FILE} in the data folder is missing or isn't the one it was "
                "saved with. Enter it again."
            ) from e


def mask_url(url: str) -> str:
    """What to show for a saved Apprise URL: its scheme only, since tokens can be anywhere in the rest."""
    scheme = url.split("://", 1)[0] if "://" in url else ""
    return f"{scheme}://…" if scheme and scheme.isalnum() else "saved"
