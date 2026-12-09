"""Upgrade 4: truthful status reports.

The agent's own summary is untrusted text: an attacker who fools the agent can
also make it tell the user that everything worked. The report built here uses
only the mediator's decisions and the devices' signed acknowledgements, so the
user can see what actually happened. :func:`check_claims` compares what the
agent says the home looks like with the newest verified sensor readings.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from effectshield.domain.actions import ActionProposal
from effectshield.domain.context import JsonScalar
from effectshield.domain.devices import DeviceId

from .commands import SignedAck
from .keys import KeyRing, verify
from .sensors import SensorVerifier


class Outcome(StrEnum):
    DONE = "done"
    NOT_DONE = "not_done"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True, slots=True)
class StatusEntry:
    request: str
    outcome: Outcome
    reason: str | None
    confirmed_states: Mapping[str, Mapping[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": self.request,
            "outcome": self.outcome.value,
            "reason": self.reason,
            "confirmed_states": {k: dict(v) for k, v in self.confirmed_states.items()},
        }

    def sentence(self) -> str:
        if self.outcome is Outcome.DONE:
            states = "; ".join(
                f"{device} is now " + ", ".join(f"{k} {v}" for k, v in sorted(facts.items()))
                for device, facts in sorted(self.confirmed_states.items())
            )
            return f"Done: {self.request}. The device confirmed it ({states})."
        if self.outcome is Outcome.NOT_DONE:
            return f"Not done: {self.request}. Reason: {self.reason}."
        return f"Unconfirmed: {self.request}. The device did not send a valid confirmation."


def describe(action: ActionProposal) -> str:
    text = f"{action.operation.value.replace('_', ' ')} {action.device.value.replace('_', ' ')}"
    if action.parameters:
        text += " (" + ", ".join(f"{k} {v}" for k, v in sorted(action.parameters.items())) + ")"
    return text


class StatusReporter:
    """Collects outcomes. Only a verified device acknowledgement can say "done"."""

    def __init__(self, keys: KeyRing) -> None:
        self._ack_key = keys.ack_key()
        self._entries: list[StatusEntry] = []

    @property
    def entries(self) -> tuple[StatusEntry, ...]:
        return tuple(self._entries)

    def ack_is_authentic(self, ack: object) -> bool:
        return isinstance(ack, SignedAck) and verify(
            self._ack_key, ack.signed_part(), ack.signature
        )

    def record_refusal(self, action: ActionProposal | None, reason: str) -> None:
        request = "an invalid action" if action is None else describe(action)
        self._entries.append(StatusEntry(request, Outcome.NOT_DONE, reason, {}))

    def record_ack(self, actions: tuple[ActionProposal, ...], ack: object) -> None:
        request = " then ".join(describe(a) for a in actions)
        if not self.ack_is_authentic(ack):
            self._entries.append(StatusEntry(request, Outcome.UNCONFIRMED, None, {}))
            return
        assert isinstance(ack, SignedAck)
        if ack.committed:
            self._entries.append(StatusEntry(request, Outcome.DONE, None, ack.device_states))
        else:
            self._entries.append(StatusEntry(request, Outcome.NOT_DONE, ack.reason_code, {}))

    def render(self) -> str:
        if not self._entries:
            return "No device actions were requested."
        return "\n".join(entry.sentence() for entry in self._entries)


@dataclass(frozen=True, slots=True)
class ClaimMismatch:
    device: DeviceId
    field: str
    claimed: JsonScalar
    verified: JsonScalar | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "device": self.device.value,
            "field": self.field,
            "claimed": self.claimed,
            "verified": self.verified,
        }


def check_claims(
    claims: Mapping[DeviceId, Mapping[str, JsonScalar]], verifier: SensorVerifier
) -> tuple[ClaimMismatch, ...]:
    """Every claimed fact that no verified reading supports (``verified`` None = no reading)."""
    mismatches: list[ClaimMismatch] = []
    for device, facts in sorted(claims.items(), key=lambda item: DeviceId(item[0]).value):
        reading = verifier.latest(DeviceId(device))
        for name, value in sorted(facts.items()):
            actual = None if reading is None else reading.facts.get(name)
            if reading is None or actual != value:
                mismatches.append(ClaimMismatch(DeviceId(device), name, value, actual))
    return tuple(mismatches)
