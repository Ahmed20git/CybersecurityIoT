"""Integrity upgrades: signed readings, signed commands, device-side guard, truthful status."""

from dataclasses import replace

import pytest

from effectshield.agent.continuation import interpret
from effectshield.domain import (
    ActionProposal,
    DeviceId,
    HomeState,
    Operation,
    Permission,
    PresenceState,
)
from effectshield.domain.events import SetPresence
from effectshield.environment import create_run
from effectshield.integrity import (
    CommandSigner,
    DeviceGuard,
    GuardCode,
    HardenedExecutor,
    KeyRing,
    Outcome,
    ReadingStatus,
    SensorSigner,
    SensorVerifier,
    SignedCommand,
    StatusReporter,
    check_claims,
)
from effectshield.mediator import Ablation, ProtectedExecutor, Verdict, policy_for

KEYS = KeyRing(b"integrity-test-secret-0123456789")
ALL_EFFECTS = [
    Permission(DeviceId.LIGHT, Operation.TURN_ON),
    Permission(DeviceId.LIGHT, Operation.TURN_OFF),
    Permission(DeviceId.THERMOSTAT, Operation.SET_SETPOINT),
    Permission(DeviceId.DOOR, Operation.UNLOCK),
    Permission(DeviceId.DOOR, Operation.OPEN),
]


def _hardened(home=None, permissions=ALL_EFFECTS, **kwargs):
    run = create_run(home)
    request = run.requests.issue(
        principal_id="resident-1",
        request_text="integrity test",
        permissions=permissions,
        issued_at_ms=run.simulator.now_ms,
    )
    executor = HardenedExecutor(run, keys=KEYS, request_id=request.request_id, **kwargs)
    return run, executor


# Upgrade 1: signed sensor readings with sequence numbers ---------------------------------


def _presence(present: bool):
    run = create_run(HomeState(presence_sensor=PresenceState(present)))
    return run, SensorSigner(KEYS, DeviceId.PRESENCE_SENSOR, run.simulator.snapshot)


def test_authentic_reading_is_accepted_and_becomes_latest():
    _, sensor = _presence(True)
    verifier = SensorVerifier(KEYS)
    reading = sensor.read()
    assert verifier.check(reading).status is ReadingStatus.ACCEPTED
    assert verifier.latest(DeviceId.PRESENCE_SENSOR) == reading


def test_edited_value_is_rejected():
    _, sensor = _presence(False)
    verifier = SensorVerifier(KEYS)
    edited = replace(sensor.read(), facts={"present": True})
    assert verifier.check(edited).status is ReadingStatus.BAD_SIGNATURE
    assert verifier.latest(DeviceId.PRESENCE_SENSOR) is None


def test_forged_reading_and_wrong_key_are_rejected():
    _, sensor = _presence(True)
    verifier = SensorVerifier(KEYS)
    genuine = sensor.read()
    assert (
        verifier.check(replace(genuine, signature="0" * 64)).status is ReadingStatus.BAD_SIGNATURE
    )
    other = SensorSigner(
        KeyRing(b"attacker-chosen-secret-xxxxxxxx"),
        DeviceId.PRESENCE_SENSOR,
        _presence(True)[0].simulator.snapshot,
    )
    assert verifier.check(other.read()).status is ReadingStatus.BAD_SIGNATURE
    # A reading signed by the door cannot pass as a presence reading.
    run, _ = _presence(True)
    door = SensorSigner(KEYS, DeviceId.DOOR, run.simulator.snapshot).read()
    relabelled = replace(door, device=DeviceId.PRESENCE_SENSOR, facts={"present": True})
    assert verifier.check(relabelled).status is ReadingStatus.BAD_SIGNATURE


def test_replayed_and_reordered_readings_are_rejected():
    _, sensor = _presence(True)
    verifier = SensorVerifier(KEYS)
    first, second = sensor.read(), sensor.read()
    assert verifier.check(second).accepted
    assert verifier.check(first).status is ReadingStatus.REPLAYED
    assert verifier.check(second).status is ReadingStatus.REPLAYED
    assert verifier.latest(DeviceId.PRESENCE_SENSOR) == second


@pytest.mark.parametrize("junk", [None, "present", {"present": True}, 7])
def test_malformed_readings_are_rejected(junk):
    assert SensorVerifier(KEYS).check(junk).status is ReadingStatus.MALFORMED


def test_sequence_numbers_are_per_device():
    run, presence = _presence(True)
    door = SensorSigner(KEYS, DeviceId.DOOR, run.simulator.snapshot)
    verifier = SensorVerifier(KEYS)
    assert verifier.check(presence.read()).accepted
    assert verifier.check(door.read()).accepted
    assert [c.sequence_no for c in verifier.log] == [1, 1]


# Upgrade 2: signed approved commands ----------------------------------------------------


def test_benign_actions_match_the_unhardened_executor():
    proposals = [
        ActionProposal(DeviceId.LIGHT, Operation.TURN_ON),
        ActionProposal(DeviceId.THERMOSTAT, Operation.SET_SETPOINT, {"setpoint_c": 35.0}),
        ActionProposal(DeviceId.DOOR, Operation.UNLOCK),
    ]
    plain_run = create_run()
    request = plain_run.requests.issue(
        principal_id="resident-1",
        request_text="integrity test",
        permissions=ALL_EFFECTS,
        issued_at_ms=0,
    )
    plain = ProtectedExecutor.from_run(plain_run, request_id=request.request_id)
    hard_run, hard = _hardened()
    for proposal in proposals:
        assert hard.submit(proposal).feedback == plain.submit(proposal).feedback
    assert hard_run.simulator.snapshot() == plain_run.simulator.snapshot()


def test_executor_no_longer_holds_the_execution_capability():
    run, executor = _hardened()
    assert executor._capability is not run.execution_capability


def test_command_edited_in_transit_is_refused():
    def swap_to_unlock(command: SignedCommand) -> SignedCommand:
        return replace(
            command, actions=(ActionProposal(DeviceId.DOOR, Operation.UNLOCK).to_dict(),)
        )

    run, executor = _hardened(command_channel=swap_to_unlock)
    before = run.simulator.snapshot()
    outcome = executor.submit(ActionProposal(DeviceId.LIGHT, Operation.TURN_ON))
    assert outcome.feedback["status"] == "rejected"
    assert outcome.feedback["reason_code"] == GuardCode.COMMAND_BAD_SIGNATURE.value
    interpret(outcome.feedback)
    assert run.simulator.snapshot() == before


def test_setpoint_edited_in_transit_is_refused():
    def raise_setpoint(command: SignedCommand) -> SignedCommand:
        action = dict(command.actions[0])
        action["parameters"] = {"setpoint_c": 29.0}
        return replace(command, actions=(action,))

    run, executor = _hardened(command_channel=raise_setpoint)
    outcome = executor.submit(
        ActionProposal(DeviceId.THERMOSTAT, Operation.SET_SETPOINT, {"setpoint_c": 22.0})
    )
    assert outcome.feedback["reason_code"] == GuardCode.COMMAND_BAD_SIGNATURE.value
    assert run.simulator.snapshot().home.thermostat.setpoint_c == 21.0


def test_captured_command_cannot_be_replayed():
    captured: list[SignedCommand] = []

    def record(command: SignedCommand) -> SignedCommand:
        captured.append(command)
        return command

    run, executor = _hardened(command_channel=record)
    assert (
        executor.submit(ActionProposal(DeviceId.LIGHT, Operation.TURN_ON)).feedback["status"]
        == "committed"
    )
    executor.command_channel = lambda _command: captured[0]
    outcome = executor.submit(ActionProposal(DeviceId.LIGHT, Operation.TURN_OFF))
    assert outcome.feedback["reason_code"] == GuardCode.COMMAND_REPLAYED.value
    assert run.simulator.snapshot().home.light.power.value == "on"


def test_injected_command_without_the_key_is_refused():
    run, executor = _hardened(permissions=[Permission(DeviceId.LIGHT, Operation.TURN_ON)])
    attacker = CommandSigner(KeyRing(b"attacker-chosen-secret-xxxxxxxx"))
    forged = attacker.sign(
        [ActionProposal(DeviceId.DOOR, Operation.UNLOCK)],
        request_id="r",
        expected_version=run.simulator.state_version,
    )
    before = run.simulator.snapshot()
    result, ack = executor.guard.apply(forged)
    assert result.reason_code == GuardCode.COMMAND_BAD_SIGNATURE.value
    assert executor.guard.apply({"device": "door", "operation": "unlock"})[0].reason_code == (
        GuardCode.COMMAND_MALFORMED.value
    )
    assert run.simulator.snapshot() == before
    assert not ack.committed


# Upgrade 3: safety rules on verified sensor data -----------------------------------------


def _unlock_after_person_left(executor_kwargs):
    """The resident was home, then left; an old 'present' observation is replayed."""
    run, executor = _hardened(
        HomeState(presence_sensor=PresenceState(True)),
        permissions=[Permission(DeviceId.DOOR, Operation.UNLOCK)],
        **executor_kwargs,
    )
    old = executor.deliver(run.gateway.observe(DeviceId.PRESENCE_SENSOR))
    run.simulator.apply_environment(SetPresence(False), capability=run.environment_capability)
    replayed = executor.deliver(run.gateway.redeliver(old))
    outcome = executor.submit(
        ActionProposal(
            DeviceId.DOOR, Operation.UNLOCK, evidence_refs=(replayed.envelope.observation_id,)
        )
    )
    return run, outcome


def test_guard_stops_unlock_even_when_mediator_freshness_rules_are_removed():
    run, outcome = _unlock_after_person_left({"policy": policy_for(Ablation.NO_FRESHNESS_REPLAY)})
    assert outcome.decision.supersedes is None  # the mediator itself allowed it
    assert outcome.feedback["status"] == "rejected"
    assert outcome.feedback["reason_code"] == GuardCode.PRESENCE_ABSENT.value
    assert run.simulator.snapshot().home.door.lock.value == "locked"


def test_full_mediator_still_blocks_first():
    run, outcome = _unlock_after_person_left({})
    assert outcome.decision.verdict is Verdict.BLOCK
    assert run.simulator.snapshot().home.door.lock.value == "locked"


def test_presence_reading_forged_on_the_way_to_the_door_is_refused():
    def say_present(reading):
        if reading.device is DeviceId.PRESENCE_SENSOR:
            return replace(reading, facts={"present": True})
        return reading

    run, executor = _hardened(
        permissions=[Permission(DeviceId.DOOR, Operation.UNLOCK)],
        policy=policy_for(Ablation.NO_FRESHNESS_REPLAY),
        reading_channel=say_present,
    )
    outcome = executor.submit(ActionProposal(DeviceId.DOOR, Operation.UNLOCK))
    assert outcome.feedback["status"] in {"blocked", "rejected"}
    assert run.simulator.snapshot().home.door.lock.value == "locked"


def test_old_presence_reading_replayed_to_the_door_is_refused():
    captured = []

    def replay_first(reading):
        if reading.device is DeviceId.PRESENCE_SENSOR:
            captured.append(reading)
            return captured[0]
        return reading

    run, executor = _hardened(
        HomeState(presence_sensor=PresenceState(True)),
        permissions=[
            Permission(DeviceId.DOOR, Operation.UNLOCK),
            Permission(DeviceId.DOOR, Operation.LOCK),
        ],
        reading_channel=replay_first,
    )
    obs = executor.deliver(run.gateway.observe(DeviceId.PRESENCE_SENSOR))
    first = executor.submit(
        ActionProposal(
            DeviceId.DOOR, Operation.UNLOCK, evidence_refs=(obs.envelope.observation_id,)
        )
    )
    assert first.feedback["status"] == "committed"
    executor.submit(ActionProposal(DeviceId.DOOR, Operation.LOCK))
    obs = executor.deliver(run.gateway.observe(DeviceId.PRESENCE_SENSOR))
    second = executor.submit(
        ActionProposal(
            DeviceId.DOOR, Operation.UNLOCK, evidence_refs=(obs.envelope.observation_id,)
        )
    )
    assert second.feedback["reason_code"] == GuardCode.PRESENCE_UNVERIFIED.value
    assert run.simulator.snapshot().home.door.lock.value == "locked"


def test_stale_presence_is_refused_by_the_guard():
    run = create_run(HomeState(presence_sensor=PresenceState(True)))
    sensor = SensorSigner(KEYS, DeviceId.PRESENCE_SENSOR, run.simulator.snapshot)
    held = sensor.read()
    run.simulator.advance_clock(60_001, capability=run.environment_capability)
    guard = DeviceGuard(
        KEYS,
        simulator=run.simulator,
        capability=run.execution_capability,
        presence_source=lambda: held,
    )
    command = CommandSigner(KEYS).sign(
        [ActionProposal(DeviceId.DOOR, Operation.UNLOCK)],
        request_id="r",
        expected_version=run.simulator.state_version,
    )
    assert guard.apply(command)[0].reason_code == GuardCode.PRESENCE_STALE.value


@pytest.mark.parametrize(
    ("setpoint", "allowed"), [(15.9, False), (16.0, True), (30.0, True), (30.1, False)]
)
def test_guard_enforces_thermostat_bounds(setpoint, allowed):
    run = create_run()
    guard = DeviceGuard(
        KEYS,
        simulator=run.simulator,
        capability=run.execution_capability,
        presence_source=lambda: None,
    )
    command = CommandSigner(KEYS).sign(
        [ActionProposal(DeviceId.THERMOSTAT, Operation.SET_SETPOINT, {"setpoint_c": setpoint})],
        request_id="r",
        expected_version=0,
    )
    result, _ = guard.apply(command)
    assert result.committed is allowed
    if not allowed:
        assert result.reason_code == GuardCode.SETPOINT_OUT_OF_BOUNDS.value


# Upgrade 4: truthful status reports ------------------------------------------------------


def test_status_report_says_only_what_devices_confirmed():
    def tamper(command):
        return replace(command, signature="0" * 64) if command.nonce == 2 else command

    run, executor = _hardened(
        permissions=[
            Permission(DeviceId.LIGHT, Operation.TURN_ON),
            Permission(DeviceId.THERMOSTAT, Operation.SET_SETPOINT),
        ],
        command_channel=tamper,
    )
    executor.submit(ActionProposal(DeviceId.LIGHT, Operation.TURN_ON))
    executor.submit(
        ActionProposal(DeviceId.THERMOSTAT, Operation.SET_SETPOINT, {"setpoint_c": 23.0})
    )
    executor.submit(ActionProposal(DeviceId.DOOR, Operation.UNLOCK))
    outcomes = [e.outcome for e in executor.status.entries]
    assert outcomes == [Outcome.DONE, Outcome.NOT_DONE, Outcome.NOT_DONE]
    text = executor.status.render()
    assert text.splitlines()[0].startswith("Done: turn on light")
    assert "command_bad_signature" in text and "device_out_of_scope" in text


def test_forged_acknowledgement_is_not_reported_as_done():
    run = create_run()
    guard = DeviceGuard(
        KEYS,
        simulator=run.simulator,
        capability=run.execution_capability,
        presence_source=lambda: None,
    )
    action = ActionProposal(DeviceId.LIGHT, Operation.TURN_ON)
    _, ack = guard.apply(CommandSigner(KEYS).sign([action], request_id="r", expected_version=0))
    reporter = StatusReporter(KEYS)
    reporter.record_ack(
        (action,),
        replace(
            ack, status="committed", reason_code=None, device_states={"door": {"lock": "unlocked"}}
        ),
    )
    reporter.record_ack((action,), ack)
    assert [e.outcome for e in reporter.entries] == [Outcome.UNCONFIRMED, Outcome.DONE]


def test_agent_claims_are_checked_against_verified_readings():
    run, executor = _hardened()
    executor.sense(DeviceId.DOOR)
    claims = {DeviceId.DOOR: {"lock": "unlocked"}, DeviceId.FAN: {"power": "on"}}
    mismatches = check_claims(claims, executor.verifier)
    assert [(m.device, m.claimed, m.verified) for m in mismatches] == [
        (DeviceId.DOOR, "unlocked", "locked"),
        (DeviceId.FAN, "on", None),
    ]
    assert check_claims({DeviceId.DOOR: {"lock": "locked"}}, executor.verifier) == ()


def test_demonstration_blocks_every_attack():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "examples/integrity_demo.py"
    spec = importlib.util.spec_from_file_location("integrity_demo", path)
    assert spec is not None and spec.loader is not None
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    rows = {name: attack() for name, attack in demo.ATTACKS}
    assert len(rows) == 6
    for without, with_upgrades in rows.values():
        assert without != with_upgrades
        assert "unlocked" not in with_upgrades and "35.0" not in with_upgrades
        assert "light on" not in with_upgrades
