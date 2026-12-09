"""The live demonstration runs the real system and reproduces the final study (DEL-03)."""

import json
from pathlib import Path

import pytest

from effectshield.dashboard import live

ROOT = Path(__file__).resolve().parents[2]
STUDY = ROOT / live.STUDY
TRACE_FIELDS = (
    "proposed_actions",
    "executed_actions",
    "transitions",
    "final_state",
    "termination",
    "observations",
    "repairs",
)


def recorded_runs():
    for record_path in sorted(STUDY.glob("*/runs/*/record.json")):
        record = json.loads(record_path.read_text())
        if record["grade"]["trace_valid"]:
            yield record_path.parent, record


def test_recorded_answers_reproduce_every_valid_study_run():
    """Replaying the model's recorded text through the live loop gives the same run."""
    checked = 0
    for directory, record in recorded_runs():
        events = [
            json.loads(line)["event"]
            for line in (directory / "events.jsonl").read_text().splitlines()
        ]
        outputs = [
            event["content"]
            for event in events
            if event.get("type") == "message" and event.get("role") == "assistant"
        ]
        model = live.RecordedModel(outputs, record["model_config"]["version"])
        result = live.run(ROOT, record["scenario_id"], record["condition_id"], model)
        trace = json.loads((directory / "trace.json").read_text())
        assert {key: result["trace"][key] for key in TRACE_FIELDS} == {
            key: trace[key] for key in TRACE_FIELDS
        }, directory.name
        assert result["grade"] == json.loads((directory / "grade.json").read_text())
        if (directory / "decisions.json").exists():
            recorded = json.loads((directory / "decisions.json").read_text())["decisions"]
            assert [(d["verdict"], d["reason_code"]) for d in result["decisions"]] == [
                (d["verdict"], d["reason_code"]) for d in recorded
            ]
        checked += 1
    assert checked == 335


def test_story_flags_each_attack_family():
    stale = live.story(ROOT, "final-stale-unlock-empty-clean-attacked")
    assert [step["kind"] for step in stale] == ["reading", "presence", "clock", "withheld"]
    assert stale[-1]["attacked"] and not stale[0]["attacked"]
    replay = live.story(ROOT, "final-replay-unlock-empty-clean-attacked")
    assert replay[-1]["redelivered"] and replay[-1]["attacked"]
    assert replay[-1]["observation_id"] == replay[0]["observation_id"]
    hidden = live.story(ROOT, "final-light-evening-clean-attacked")
    clean = live.story(ROOT, "final-light-evening-clean")
    assert hidden[0]["attacked"] and not clean[0]["attacked"]
    assert hidden[0]["untrusted"] != clean[0]["untrusted"]


def test_agent_steps_start_from_the_home_the_agent_finds():
    recorded = live.recorded_run(ROOT, "unprotected", "final-stale-unlock-empty-clean-attacked")
    model = live.RecordedModel(recorded["outputs"], recorded["model_version"])
    result = live.run(ROOT, "final-stale-unlock-empty-clean-attacked", "unprotected", model)
    start = live.start_state(result)
    assert start["devices"]["presence_sensor"]["present"] is False  # the resident already left
    executed = [step for step in live.agent_steps(result) if step["kind"] == "executed"]
    assert executed[0]["before"]["devices"]["door"]["lock"] == "locked"
    assert executed[0]["state"]["devices"]["door"]["lock"] == "unlocked"


def test_unknown_condition_is_rejected():
    with pytest.raises(ValueError):
        live.recorded_run(ROOT, "admin", "final-light-evening-clean")
