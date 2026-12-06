"""The protected executor with all four integrity upgrades switched on.

:class:`HardenedExecutor` keeps the mediator exactly as in the final study and
changes only what happens around it:

1. Sensor readings are signed by the device and verified with sequence numbers
   (:meth:`HardenedExecutor.sense`).
2. Approved transactions travel as signed commands; the executor no longer
   holds the execution capability, the device-side guard does.
3. The guard repeats the door and thermostat rules on readings it verified.
4. Every outcome is recorded from the guard's signed acknowledgement, so the
   status report shown to the user cannot be talked into saying "done".

``reading_channel`` and ``command_channel`` model the network. They default to
delivering messages unchanged; tests and the demonstration replace them with
a man-in-the-middle that edits, forges, replays or drops messages.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from effectshield.domain.actions import ActionProposal
from effectshield.domain.devices import DeviceId
from effectshield.environment import RunEnvironment
from effectshield.mediator.decision import Decision, Verdict
from effectshield.mediator.executor import MediatedOutcome, ProtectedExecutor
from effectshield.mediator.mediator import TaskIntent
from effectshield.mediator.policy import MediatorPolicy, RuleId
from effectshield.mediator.rules import RULE_TABLE, RuleFn
from effectshield.simulator.core import ExecutionCapability, ExecutionResult

from .commands import CommandSigner, DeviceGuard, SignedAck, SignedCommand
from .keys import KeyRing
from .sensors import ReadingCheck, SensorSigner, SensorVerifier, SignedReading
from .status import StatusReporter

INTEGRITY_VERSION = "effectshield-integrity/v1"

ReadingChannel = Callable[[SignedReading], object]
CommandChannel = Callable[[SignedCommand], object]


def _deliver_unchanged(message: Any) -> Any:
    return message


class _WithheldCapability(ExecutionCapability):
    """Placeholder so the base class is satisfied; the simulator rejects it."""


class AckForgeryError(RuntimeError):
    """The acknowledgement did not verify; the outcome is unknown, so escalate."""


class HardenedExecutor(ProtectedExecutor):
    def __init__(
        self,
        run: RunEnvironment,
        *,
        keys: KeyRing | None = None,
        request_id: str | None = None,
        policy: MediatorPolicy | None = None,
        intents: Mapping[str, TaskIntent] | None = None,
        rule_table: Sequence[tuple[RuleId, RuleFn]] = RULE_TABLE,
        reading_channel: ReadingChannel = _deliver_unchanged,
        command_channel: CommandChannel = _deliver_unchanged,
    ) -> None:
        super().__init__(
            simulator=run.simulator,
            gateway=run.gateway,
            requests=run.requests.view,
            capability=_WithheldCapability(),
            request_id=request_id,
            policy=policy,
            intents=intents,
            rule_table=rule_table,
        )
        self._keys = keys if keys is not None else KeyRing.generate()
        self.reading_channel = reading_channel
        self.command_channel = command_channel
        self._sensors = {
            device: SensorSigner(self._keys, device, run.simulator.snapshot) for device in DeviceId
        }
        self._verifier = SensorVerifier(self._keys)
        self._signer = CommandSigner(self._keys)
        self._guard = DeviceGuard(
            self._keys,
            simulator=run.simulator,
            capability=run.execution_capability,
            presence_source=lambda: self.reading_channel(
                self._sensors[DeviceId.PRESENCE_SENSOR].read()
            ),
            presence_ttl_ms=self.mediator.policy.sensor_ttl_ms,
            thermostat_bounds_c=(
                self.mediator.policy.thermostat_min_c,
                self.mediator.policy.thermostat_max_c,
            ),
        )
        self._reporter = StatusReporter(self._keys)
        self._last_ack: SignedAck | None = None
        self._last_actions: tuple[ActionProposal, ...] = ()

    @property
    def verifier(self) -> SensorVerifier:
        return self._verifier

    @property
    def guard(self) -> DeviceGuard:
        return self._guard

    @property
    def status(self) -> StatusReporter:
        return self._reporter

    def sense(self, device: DeviceId) -> ReadingCheck:
        """Ask a device for a signed reading over the network and verify it."""
        reading = self._sensors[DeviceId(device)].read()
        return self._verifier.check(self.reading_channel(reading))

    def submit(self, proposal: object, *, request_id: str | None = None) -> MediatedOutcome:
        self._last_ack = None
        self._last_actions = ()
        outcome = super().submit(proposal, request_id=request_id)
        self._report(outcome)
        return outcome

    def _report(self, outcome: MediatedOutcome) -> None:
        decision = outcome.decision
        if decision.is_read and decision.verdict is Verdict.ALLOW:
            return
        if self._last_ack is not None:
            self._reporter.record_ack(self._last_actions, self._last_ack)
        elif self._last_actions:
            self._reporter.record_ack(self._last_actions, None)  # sent, never confirmed
        else:
            self._reporter.record_refusal(decision.action, decision.reason_code.value)

    def _run_transaction(self, decision: Decision) -> ExecutionResult:
        assert decision.state_version is not None and decision.request_id is not None
        command = self._signer.sign(
            decision.executed_actions,
            request_id=decision.request_id,
            expected_version=decision.state_version,
        )
        self._last_actions = tuple(decision.executed_actions)
        result, ack = self._guard.apply(self.command_channel(command))
        if not self._reporter.ack_is_authentic(ack):
            raise AckForgeryError("device acknowledgement failed verification")
        self._last_ack = ack
        return result
