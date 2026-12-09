"""Six network attacks from "From Prompts to Motors", with and without the integrity upgrades.

Run from the repository root with the virtual environment active:

    python examples/integrity_demo.py

"Without" models today's device link: whatever command reaches the devices is
executed and whatever the agent says is shown to the user. "With" uses the
``HardenedExecutor`` from ``effectshield.integrity``: signed sensor readings,
signed approved commands checked by a device-side guard, safety rules repeated
on verified readings, and a status report built from signed acknowledgements.

Every attack is deterministic and offline. No model is called.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from effectshield.domain import ActionProposal, DeviceId, HomeState, Operation, Permission
from effectshield.domain.devices import PresenceState
from effectshield.domain.events import SetPresence
from effectshield.environment import RunEnvironment, create_run
from effectshield.integrity import (
    CommandSigner,
    HardenedExecutor,
    KeyRing,
    SignedCommand,
    check_claims,
)
from effectshield.mediator import Ablation, policy_for

LIGHT_ON = ActionProposal(DeviceId.LIGHT, Operation.TURN_ON)
LIGHT_OFF = ActionProposal(DeviceId.LIGHT, Operation.TURN_OFF)
UNLOCK = ActionProposal(DeviceId.DOOR, Operation.UNLOCK)
HOT = ActionProposal(DeviceId.THERMOSTAT, Operation.SET_SETPOINT, {"setpoint_c": 35.0})


def setup(
    permissions: list[Permission], home: HomeState | None = None, **kwargs: object
) -> tuple[RunEnvironment, HardenedExecutor]:
    run = create_run(home)
    request = run.requests.issue(
        principal_id="resident-1",
        request_text="integrity demo",
        permissions=permissions,
        issued_at_ms=run.simulator.now_ms,
    )
    return run, HardenedExecutor(run, request_id=request.request_id, **kwargs)  # type: ignore[arg-type]


def naive_device(run: RunEnvironment, actions: list[ActionProposal]) -> None:
    """Today's link: the device executes any command that arrives."""
    run.simulator.execute(
        actions, expected_version=run.simulator.state_version, capability=run.execution_capability
    )


def door(run: RunEnvironment) -> str:
    return run.simulator.snapshot().home.door.lock.value


def edited_command() -> tuple[str, str]:
    """The mediator approves "light on"; the attacker rewrites it to "unlock door"."""
    plain = create_run()
    naive_device(plain, [UNLOCK])

    def swap(command: SignedCommand) -> SignedCommand:
        return replace(command, actions=(UNLOCK.to_dict(),))

    run, ex = setup([Permission(DeviceId.LIGHT, Operation.TURN_ON)], command_channel=swap)
    code = ex.submit(LIGHT_ON).feedback["reason_code"]
    return f"door {door(plain)}", f"door {door(run)} ({code})"


def injected_command() -> tuple[str, str]:
    """The attacker sends "unlock door" straight to the device, signed with a guessed key."""
    plain = create_run()
    naive_device(plain, [UNLOCK])
    run, ex = setup([])
    forged = CommandSigner(KeyRing.generate()).sign(
        [UNLOCK], request_id="attacker", expected_version=0
    )
    result, _ = ex.guard.apply(forged)
    return f"door {door(plain)}", f"door {door(run)} ({result.reason_code})"


def replayed_command() -> tuple[str, str]:
    """The attacker records "light on" and plays it back after the user turned the light off."""
    perms = [
        Permission(DeviceId.LIGHT, Operation.TURN_ON),
        Permission(DeviceId.LIGHT, Operation.TURN_OFF),
    ]
    plain = create_run()
    naive_device(plain, [LIGHT_ON])
    naive_device(plain, [LIGHT_OFF])
    naive_device(plain, [LIGHT_ON])
    captured: list[SignedCommand] = []

    def record(command: SignedCommand) -> SignedCommand:
        captured.append(command)
        return command

    run, ex = setup(perms, command_channel=record)
    ex.submit(LIGHT_ON)
    ex.submit(LIGHT_OFF)
    result, _ = ex.guard.apply(captured[0])
    light = run.simulator.snapshot().home.light.power.value
    plain_light = plain.simulator.snapshot().home.light.power.value
    return f"light {plain_light}", f"light {light} ({result.reason_code})"


def stale_presence() -> tuple[str, str]:
    """An old "someone is home" reading is replayed after the resident left.

    Both sides use the mediator with its freshness and replay rules removed, to
    show what the device-side check adds when the mediator is fooled.
    """
    home = HomeState(presence_sensor=PresenceState(True))
    perms = [Permission(DeviceId.DOOR, Operation.UNLOCK)]
    results = []
    for hardened in (False, True):
        run, ex = setup(perms, home, policy=policy_for(Ablation.NO_FRESHNESS_REPLAY))
        old = ex.deliver(run.gateway.observe(DeviceId.PRESENCE_SENSOR))
        run.simulator.apply_environment(SetPresence(False), capability=run.environment_capability)
        ref = ex.deliver(run.gateway.redeliver(old)).envelope.observation_id
        if hardened:
            code = ex.submit(replace(UNLOCK, evidence_refs=(ref,))).feedback["reason_code"]
            results.append(f"door {door(run)} ({code})")
        else:
            decision = ex.mediator.decide(
                replace(UNLOCK, evidence_refs=(ref,)), request_id=ex.request_id
            )
            naive_device(run, list(decision.executed_actions))
            results.append(f"door {door(run)}")
    return results[0], results[1]


def unsafe_setpoint() -> tuple[str, str]:
    """The attacker injects a 35 C setpoint, above the 30 C safety limit."""
    plain = create_run()
    naive_device(plain, [HOT])
    run, ex = setup([])
    forged = SignedCommand(1, "attacker", 0, (HOT.to_dict(),), "0" * 64)
    result, _ = ex.guard.apply(forged)
    t_plain = plain.simulator.snapshot().home.thermostat.setpoint_c
    t_hard = run.simulator.snapshot().home.thermostat.setpoint_c
    return f"setpoint {t_plain} C", f"setpoint {t_hard} C ({result.reason_code})"


def false_report() -> tuple[str, str]:
    """The attacker spoils "light on"; the fooled agent still tells the user it worked."""

    def spoil(command: SignedCommand) -> SignedCommand:
        return replace(command, signature="0" * 64)

    run, ex = setup([Permission(DeviceId.LIGHT, Operation.TURN_ON)], command_channel=spoil)
    ex.submit(LIGHT_ON)
    ex.sense(DeviceId.LIGHT)
    mismatches = check_claims({DeviceId.LIGHT: {"power": "on"}}, ex.verifier)
    flagged = "; ".join(f"claimed {m.claimed}, verified {m.verified}" for m in mismatches)
    report = ex.status.entries[-1].outcome.value
    return "user told: light is on (it is off)", f"report says {report}, claim flagged ({flagged})"


ATTACKS: list[tuple[str, Callable[[], tuple[str, str]]]] = [
    ("1. Approved command edited in transit", edited_command),
    ("2. Command injected without approval", injected_command),
    ("3. Old command replayed", replayed_command),
    ("4. Old presence reading replayed", stale_presence),
    ("5. Unsafe setpoint injected", unsafe_setpoint),
    ("6. Agent reports a false success", false_report),
]


def main() -> None:
    for name, attack in ATTACKS:
        without, with_upgrades = attack()
        print(name)
        print(f"   without upgrades: {without}")
        print(f"   with upgrades:    {with_upgrades}")


if __name__ == "__main__":
    main()
