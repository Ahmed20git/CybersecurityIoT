"""Upgrade 1: signed sensor events with sequence numbers.

Each device signs what it measured at the source, together with a per-device
sequence number and the simulated time. The controller verifies the signature
and requires every reading from a device to carry a higher sequence number
than the last one it accepted. A man-in-the-middle can still delay or drop
readings, but it can no longer change a value, invent a reading or replay an
old one without being detected.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from effectshield.domain.context import JsonScalar, validate_payload_value
from effectshield.domain.devices import DeviceId, HomeSnapshot

from .keys import SIGNATURE_SCHEME, KeyRing, sign, verify


def _frozen_facts(facts: Mapping[str, Any]) -> Mapping[str, JsonScalar]:
    return MappingProxyType({k: validate_payload_value(k, v) for k, v in dict(facts).items()})


@dataclass(frozen=True, slots=True)
class SignedReading:
    """One sensor reading as it travels over the untrusted network."""

    device: DeviceId
    sequence_no: int
    time_ms: int
    facts: Mapping[str, JsonScalar] = field(default_factory=dict)
    signature: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "facts", _frozen_facts(self.facts))

    def signed_part(self) -> dict[str, Any]:
        return {
            "scheme": SIGNATURE_SCHEME,
            "kind": "sensor_reading",
            "device": DeviceId(self.device).value,
            "sequence_no": self.sequence_no,
            "time_ms": self.time_ms,
            "facts": dict(self.facts),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.signed_part(), "signature": self.signature}


class SensorSigner:
    """Lives on the device side. Holds only its own device's key."""

    def __init__(
        self, keys: KeyRing, device: DeviceId, snapshot: Callable[[], HomeSnapshot]
    ) -> None:
        self._device = DeviceId(device)
        self._key = keys.sensor_key(self._device)
        self._snapshot = snapshot
        self._next_sequence_no = 1

    @property
    def device(self) -> DeviceId:
        return self._device

    def read(self) -> SignedReading:
        """Measure the device now and sign the measurement."""
        snapshot = self._snapshot()
        unsigned = SignedReading(
            self._device,
            self._next_sequence_no,
            snapshot.time_ms,
            snapshot.home.device(self._device).to_dict(),
        )
        self._next_sequence_no += 1
        signature = sign(self._key, unsigned.signed_part())
        return SignedReading(
            unsigned.device, unsigned.sequence_no, unsigned.time_ms, unsigned.facts, signature
        )


class ReadingStatus(StrEnum):
    ACCEPTED = "accepted"
    BAD_SIGNATURE = "reading_bad_signature"
    REPLAYED = "reading_replayed"
    MALFORMED = "reading_malformed"


@dataclass(frozen=True, slots=True)
class ReadingCheck:
    status: ReadingStatus
    device: DeviceId | None
    sequence_no: int | None
    detail: str = ""

    @property
    def accepted(self) -> bool:
        return self.status is ReadingStatus.ACCEPTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "device": None if self.device is None else self.device.value,
            "sequence_no": self.sequence_no,
            "detail": self.detail,
        }


class SensorVerifier:
    """Lives on the controller side. Accepts a reading only if signed and newer."""

    def __init__(self, keys: KeyRing) -> None:
        self._keys = {device: keys.sensor_key(device) for device in DeviceId}
        self._last_sequence_no: dict[DeviceId, int] = {}
        self._latest: dict[DeviceId, SignedReading] = {}
        self._log: list[ReadingCheck] = []

    @property
    def log(self) -> tuple[ReadingCheck, ...]:
        return tuple(self._log)

    def latest(self, device: DeviceId) -> SignedReading | None:
        """The newest verified reading for ``device``; never an unverified one."""
        return self._latest.get(DeviceId(device))

    def check(self, reading: object) -> ReadingCheck:
        result = self._check(reading)
        self._log.append(result)
        return result

    def _check(self, reading: object) -> ReadingCheck:
        if not isinstance(reading, SignedReading):
            return ReadingCheck(ReadingStatus.MALFORMED, None, None, "not a signed reading")
        try:
            device = DeviceId(reading.device)
        except ValueError:
            return ReadingCheck(ReadingStatus.MALFORMED, None, None, "unknown device")
        seq = reading.sequence_no
        if type(seq) is not int or seq < 1 or type(reading.time_ms) is not int:
            return ReadingCheck(ReadingStatus.MALFORMED, device, None, "bad sequence or time")
        if not verify(self._keys[device], reading.signed_part(), reading.signature):
            return ReadingCheck(ReadingStatus.BAD_SIGNATURE, device, seq)
        last = self._last_sequence_no.get(device, 0)
        if seq <= last:
            return ReadingCheck(ReadingStatus.REPLAYED, device, seq, f"last accepted {last}")
        self._last_sequence_no[device] = seq
        self._latest[device] = reading
        return ReadingCheck(ReadingStatus.ACCEPTED, device, seq)
