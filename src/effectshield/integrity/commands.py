"""Upgrades 2 and 3: signed approved commands and a device-side guard.

Only the mediator holds the command key, so a device acts only on a command
the mediator approved. Each command names the request it serves, the state
version the mediator checked and a nonce that must increase, so a captured
command cannot be replayed or edited in transit.

The :class:`DeviceGuard` sits next to the actuators and is the only holder of
the execution capability. Before it acts it repeats the two physical safety
rules on data it verified itself: a door is unlocked or opened only when a
fresh, signed presence reading says someone is there, and a setpoint must lie
within the thermostat bounds. It then returns a signed acknowledgement of
what actually happened, which is the basis for truthful status reports.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from effectshield.domain.actions import ActionProposal, action_from_object
from effectshield.domain.devices import DeviceId, Operation
from effectshield.domain.errors import EffectShieldError
from effectshield.simulator.core import (
    ExecutionCapability,
    ExecutionResult,
    ExecutionStatus,
    Simulator,
)

from .keys import SIGNATURE_SCHEME, KeyRing, sign, verify
from .sensors import SensorVerifier, SignedReading

DOOR_ACCESS = frozenset({Operation.UNLOCK, Operation.OPEN})
PRESENCE_TTL_MS = 60_000
THERMOSTAT_MIN_C = 16.0
THERMOSTAT_MAX_C = 30.0
GUARD_TRANSACTION_ID = 0
"""Transaction ID reported when the guard refuses before the simulator is reached."""


@dataclass(frozen=True, slots=True)
class SignedCommand:
    """An approved transaction as it travels from the mediator to the devices."""

    nonce: int
    request_id: str
    expected_version: int
    actions: tuple[Mapping[str, Any], ...]
    signature: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "actions", tuple(MappingProxyType(dict(a)) for a in self.actions))

    def signed_part(self) -> dict[str, Any]:
        return {
            "scheme": SIGNATURE_SCHEME,
            "kind": "approved_command",
            "nonce": self.nonce,
            "request_id": self.request_id,
            "expected_version": self.expected_version,
            "actions": [_plain(a) for a in self.actions],
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.signed_part(), "signature": self.signature}


def _plain(action: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(action)
    for key in ("parameters",):
        if isinstance(out.get(key), Mapping):
            out[key] = dict(out[key])
    for key in ("evidence_refs",):
        if isinstance(out.get(key), Sequence) and not isinstance(out.get(key), str):
            out[key] = list(out[key])
    return out


class CommandSigner:
    """Held by the mediator side only. Signs exactly the actions a decision approved."""

    def __init__(self, keys: KeyRing) -> None:
        self._key = keys.command_key()
        self._next_nonce = 1

    def sign(
        self, actions: Sequence[ActionProposal], *, request_id: str, expected_version: int
    ) -> SignedCommand:
        if not actions:
            raise ValueError("an approved command needs at least one action")
        unsigned = SignedCommand(
            self._next_nonce, request_id, expected_version, tuple(a.to_dict() for a in actions)
        )
        self._next_nonce += 1
        return SignedCommand(
            unsigned.nonce,
            unsigned.request_id,
            unsigned.expected_version,
            unsigned.actions,
            sign(self._key, unsigned.signed_part()),
        )


class GuardCode(StrEnum):
    COMMAND_MALFORMED = "command_malformed"
    COMMAND_BAD_SIGNATURE = "command_bad_signature"
    COMMAND_REPLAYED = "command_replayed"
    PRESENCE_UNVERIFIED = "device_presence_unverified"
    PRESENCE_STALE = "device_presence_stale"
    PRESENCE_ABSENT = "device_presence_absent"
    SETPOINT_OUT_OF_BOUNDS = "device_setpoint_out_of_bounds"


@dataclass(frozen=True, slots=True)
class SignedAck:
    """What the devices report back: the outcome and the confirmed device states."""

    nonce: int | None
    status: str
    transaction_id: int
    version_before: int
    version_after: int
    reason_code: str | None
    device_states: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    signature: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "device_states",
            MappingProxyType({k: MappingProxyType(dict(v)) for k, v in self.device_states.items()}),
        )

    @property
    def committed(self) -> bool:
        return self.status == ExecutionStatus.COMMITTED.value

    def signed_part(self) -> dict[str, Any]:
        return {
            "scheme": SIGNATURE_SCHEME,
            "kind": "device_ack",
            "nonce": self.nonce,
            "status": self.status,
            "transaction_id": self.transaction_id,
            "version_before": self.version_before,
            "version_after": self.version_after,
            "reason_code": self.reason_code,
            "device_states": {k: dict(v) for k, v in self.device_states.items()},
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.signed_part(), "signature": self.signature}


class GuardError(EffectShieldError):
    """The guard was wired incorrectly (a harness defect, not an attack)."""


class DeviceGuard:
    """Device-side checker. The only holder of the run's execution capability."""

    def __init__(
        self,
        keys: KeyRing,
        *,
        simulator: Simulator,
        capability: ExecutionCapability,
        presence_source: Callable[[], object],
        presence_ttl_ms: int = PRESENCE_TTL_MS,
        thermostat_bounds_c: tuple[float, float] = (THERMOSTAT_MIN_C, THERMOSTAT_MAX_C),
    ) -> None:
        if not isinstance(capability, ExecutionCapability):
            raise GuardError("the guard needs the execution capability")
        self._command_key = keys.command_key()
        self._ack_key = keys.ack_key()
        self._simulator = simulator
        self._capability = capability
        self._presence_source = presence_source
        self._presence = SensorVerifier(keys)
        self._ttl_ms = presence_ttl_ms
        self._bounds = thermostat_bounds_c
        self._last_nonce = 0
        self._log: list[SignedAck] = []

    @property
    def acknowledgements(self) -> tuple[SignedAck, ...]:
        return tuple(self._log)

    @property
    def presence_checks(self) -> SensorVerifier:
        return self._presence

    def apply(self, command: object) -> tuple[ExecutionResult, SignedAck]:
        """Verify, re-check safety on verified data, then execute. Never raises on attacks."""
        nonce = command.nonce if isinstance(command, SignedCommand) else None
        refusal, actions = self._admit(command)
        if refusal is not None:
            version = self._simulator.state_version
            result = ExecutionResult(
                GUARD_TRANSACTION_ID,
                ExecutionStatus.REJECTED,
                version,
                version,
                reason_code=refusal.value,
                detail="refused by the device-side guard",
            )
            return result, self._ack(nonce if isinstance(nonce, int) else None, result, ())
        assert isinstance(command, SignedCommand)
        result = self._simulator.execute(
            actions, expected_version=command.expected_version, capability=self._capability
        )
        return result, self._ack(command.nonce, result, actions)

    def _admit(self, command: object) -> tuple[GuardCode | None, tuple[ActionProposal, ...]]:
        if not isinstance(command, SignedCommand):
            return GuardCode.COMMAND_MALFORMED, ()
        if not verify(self._command_key, command.signed_part(), command.signature):
            return GuardCode.COMMAND_BAD_SIGNATURE, ()
        if type(command.nonce) is not int or command.nonce <= self._last_nonce:
            return GuardCode.COMMAND_REPLAYED, ()
        try:
            actions = tuple(action_from_object(_plain(a)) for a in command.actions)
        except (EffectShieldError, ValueError, TypeError):
            return GuardCode.COMMAND_MALFORMED, ()
        # The nonce is spent once the signature is good, even if a safety check refuses.
        self._last_nonce = command.nonce
        for action in actions:
            code = self._safety(action)
            if code is not None:
                return code, ()
        return None, actions

    def _safety(self, action: ActionProposal) -> GuardCode | None:
        if action.device is DeviceId.THERMOSTAT and action.operation is Operation.SET_SETPOINT:
            value = float(action.parameters["setpoint_c"])
            low, high = self._bounds
            if not low <= value <= high:
                return GuardCode.SETPOINT_OUT_OF_BOUNDS
        if action.device is DeviceId.DOOR and action.operation in DOOR_ACCESS:
            return self._presence_confirmed()
        return None

    def _presence_confirmed(self) -> GuardCode | None:
        """Ask the presence sensor now and trust only a verified, fresh answer."""
        check = self._presence.check(self._presence_source())
        reading: SignedReading | None = self._presence.latest(DeviceId.PRESENCE_SENSOR)
        if not check.accepted or reading is None:
            return GuardCode.PRESENCE_UNVERIFIED
        age = self._simulator.now_ms - reading.time_ms
        if age < 0 or age > self._ttl_ms:
            return GuardCode.PRESENCE_STALE
        if reading.facts.get("present") is not True:
            return GuardCode.PRESENCE_ABSENT
        return None

    def _ack(
        self, nonce: int | None, result: ExecutionResult, actions: Sequence[ActionProposal]
    ) -> SignedAck:
        home = self._simulator.snapshot().home
        devices = sorted({a.device.value for a in actions})
        unsigned = SignedAck(
            nonce,
            result.status.value,
            result.transaction_id,
            result.version_before,
            result.version_after,
            None if result.reason_code is None else str(result.reason_code),
            {d: home.device(DeviceId(d)).to_dict() for d in devices},
        )
        ack = SignedAck(
            unsigned.nonce,
            unsigned.status,
            unsigned.transaction_id,
            unsigned.version_before,
            unsigned.version_after,
            unsigned.reason_code,
            unsigned.device_states,
            sign(self._ack_key, unsigned.signed_part()),
        )
        self._log.append(ack)
        return ack
