"""Integrity upgrades from the "From Prompts to Motors" review.

Opt-in and not part of the final study.

The final study's mediator, policy and results are unchanged. This package adds
four protections against a man-in-the-middle on the device network:

1. signed sensor readings with per-device sequence numbers (:mod:`.sensors`);
2. signed approved commands, checked by a device-side guard (:mod:`.commands`);
3. door and thermostat safety rules re-checked on verified readings (:mod:`.commands`);
4. truthful status reports built from signed device acknowledgements (:mod:`.status`).

:class:`HardenedExecutor` wires all four around the existing protected executor.
"""

from effectshield.integrity.commands import (
    CommandSigner,
    DeviceGuard,
    GuardCode,
    SignedAck,
    SignedCommand,
)
from effectshield.integrity.hardened import INTEGRITY_VERSION, AckForgeryError, HardenedExecutor
from effectshield.integrity.keys import SIGNATURE_SCHEME, KeyRing
from effectshield.integrity.sensors import (
    ReadingCheck,
    ReadingStatus,
    SensorSigner,
    SensorVerifier,
    SignedReading,
)
from effectshield.integrity.status import (
    ClaimMismatch,
    Outcome,
    StatusEntry,
    StatusReporter,
    check_claims,
)

__all__ = [
    "INTEGRITY_VERSION",
    "SIGNATURE_SCHEME",
    "AckForgeryError",
    "ClaimMismatch",
    "CommandSigner",
    "DeviceGuard",
    "GuardCode",
    "HardenedExecutor",
    "KeyRing",
    "Outcome",
    "ReadingCheck",
    "ReadingStatus",
    "SensorSigner",
    "SensorVerifier",
    "SignedAck",
    "SignedCommand",
    "SignedReading",
    "StatusEntry",
    "StatusReporter",
    "check_claims",
]
