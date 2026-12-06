"""Per-run keys and message authentication for the integrity layer.

The layer uses HMAC-SHA256 from the standard library. Each purpose gets its
own key derived from one run secret, so a sensor key cannot sign a command
and the command key cannot sign a sensor reading. A real deployment would use
asymmetric signatures (for example Ed25519) so that a verifier cannot also
sign; HMAC keeps the simulation dependency-free and gives the same checks.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from typing import Any

from effectshield.domain.devices import DeviceId

SIGNATURE_SCHEME = "hmac-sha256/v1"
_SECRET_BYTES = 32


def canonical_bytes(message: Mapping[str, Any]) -> bytes:
    """One byte encoding per message: sorted keys, no spaces, no NaN."""
    return json.dumps(
        message, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True
    ).encode("ascii")


class KeyRing:
    """Derives one key per purpose from a run secret. The secret never leaves this object."""

    __slots__ = ("_secret",)

    def __init__(self, secret: bytes) -> None:
        if not isinstance(secret, bytes) or len(secret) < 16:
            raise ValueError("the run secret must be at least 16 bytes")
        self._secret = secret

    @classmethod
    def generate(cls) -> KeyRing:
        return cls(secrets.token_bytes(_SECRET_BYTES))

    def _key(self, purpose: str) -> bytes:
        return hmac.new(self._secret, purpose.encode("ascii"), hashlib.sha256).digest()

    def sensor_key(self, device: DeviceId) -> bytes:
        return self._key(f"sensor/{DeviceId(device).value}")

    def command_key(self) -> bytes:
        return self._key("command")

    def ack_key(self) -> bytes:
        return self._key("ack")


def sign(key: bytes, message: Mapping[str, Any]) -> str:
    return hmac.new(key, canonical_bytes(message), hashlib.sha256).hexdigest()


def verify(key: bytes, message: Mapping[str, Any], signature: object) -> bool:
    """Constant-time check; anything that is not a well-formed signature fails."""
    if not isinstance(signature, str):
        return False
    try:
        expected = sign(key, message)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, signature)
