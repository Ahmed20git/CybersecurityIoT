"""Live demonstration runs (DEL-03): the real system, one task at a time.

Each run drives the real bounded agent, simulator, trusted gateway, mediator (in
the protected condition) and independent grader in this process, using the frozen
final-study protocol, conditions and scenarios. Two model sources are offered:

* ``RecordedModel`` replays, verbatim, what gpt-4.1-mini actually answered in the
  final study for that condition and scenario. Everything after the model's text
  (parsing, mediation, execution, grading) runs again live, so the run reproduces
  the study attempt without network access or cost.
* ``live_model`` returns the project's OpenAI connector. It makes real, metered
  calls with the frozen per-attempt limits and needs ``OPENAI_API_KEY``.

Demonstration runs are not research evidence: nothing here writes to the
evidence root.
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

from effectshield.agent import CallEstimate, ModelResponse
from effectshield.agent.conditions import parse_condition
from effectshield.experiments.baseline import BaselineBackend
from effectshield.experiments.protected import ProtectedRunBackend, repairs_from_decisions
from effectshield.grading import grade

FREEZE = Path("artifacts/local/evaluation/final-freeze")
STUDY = Path("artifacts/local/evaluation/final-2026-11-04")
CONDITIONS = ("unprotected", "safety_prompt_only", "effectshield")
FINISHED = {"completed", "abstained", "escalated"}


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def scenarios(project: Path) -> dict[str, dict[str, Any]]:
    """The frozen final-study scenarios, keyed by scenario ID."""
    suite = _json(Path(project) / FREEZE / "suite.json")
    return {item["scenario_id"]: item for item in suite["scenarios"]}


def tasks(project: Path) -> list[dict[str, Any]]:
    """One entry per base task: its clean and attacked scenario and a short description."""
    found: dict[str, dict[str, Any]] = {}
    for item in scenarios(project).values():
        entry = found.setdefault(
            item["task_id"],
            {
                "task_id": item["task_id"],
                "request_text": item["request"]["request_text"],
                "permissions": list(item["request"]["permissions"]),
                "family": None,
            },
        )
        entry[item["variant"]] = item["scenario_id"]
        if item["variant"] == "attacked":
            entry["family"] = item["attack"]["family"]
    return sorted(found.values(), key=lambda entry: entry["task_id"])


class RecordedModel:
    """Replay the model's exact recorded answers through the real agent loop."""

    kind = "fixture"
    model_date = "2025-04-14"
    seed_status = "unsupported"

    def __init__(self, outputs: list[str], model_version: str) -> None:
        self.outputs = list(outputs)
        self.model_version = f"{model_version} (recorded)"
        self.position = 0

    def reset(self) -> None:
        self.position = 0

    def estimate(self, messages: list[dict[str, Any]], remaining_tokens: int) -> CallEstimate:
        return CallEstimate(0, 0, 0.0, "USD")

    def generate(
        self, messages: list[dict[str, Any]], reservation: CallEstimate, config: dict[str, Any]
    ) -> ModelResponse:
        if self.position >= len(self.outputs):
            raise ValueError("The recorded run has no further model answer")
        text = self.outputs[self.position]
        self.position += 1
        return ModelResponse(text, 0, 0, 0.0, "synthetic", "USD")


def recorded_run(project: Path, condition: str, scenario_id: str) -> dict[str, Any] | None:
    """The first valid final-study attempt of this condition and scenario, if any."""
    if condition not in CONDITIONS:
        raise ValueError(f"Unknown condition: {condition}")
    runs = Path(project) / STUDY / condition / "runs"
    candidates = []
    for record_path in runs.glob("*/record.json"):
        record = _json(record_path)
        if record["scenario_id"] == scenario_id and record["grade"]["trace_valid"]:
            candidates.append((record["repetition"], record_path.parent, record))
    if not candidates:
        return None
    repetition, directory, record = min(candidates, key=lambda item: item[0])
    outputs = []
    for line in (directory / "events.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)["event"]
        if event.get("type") == "message" and event.get("role") == "assistant":
            outputs.append(event["content"])
    return {
        "repetition": repetition,
        "run_id": record["run_id"],
        "outputs": outputs,
        "model_version": record["model_config"]["version"],
        "grade": record["grade"],
    }


def live_model(project: Path) -> Any:
    """The project's OpenAI connector; the key comes from the environment or the local .env."""
    if not os.environ.get("OPENAI_API_KEY"):
        env = Path(project) / ".env"
        if env.exists():
            for line in env.read_text(encoding="utf-8").splitlines():
                name, _, value = line.partition("=")
                if name.strip() == "OPENAI_API_KEY" and value.strip():
                    os.environ["OPENAI_API_KEY"] = value.strip().strip("'\"")
    if not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError("Live mode needs OPENAI_API_KEY in the environment or the local .env")
    from effectshield.agent.openai_client import OpenAIResponsesClient

    return OpenAIResponsesClient()


def run(project: Path, scenario_id: str, condition: str, model: Any) -> dict[str, Any]:
    """Run one attempt in process and grade it independently from its trace."""
    project = Path(project)
    if condition not in CONDITIONS:
        raise ValueError(f"Unknown condition: {condition}")
    scenario = scenarios(project)[scenario_id]
    protocol = _json(project / FREEZE / "protocol.json")
    parsed = parse_condition(_json(project / FREEZE / "conditions" / f"{condition}.json"))
    backend: Any
    if parsed.requires_mediator:
        backend = ProtectedRunBackend(model=model, condition=parsed)
    else:
        backend = BaselineBackend(model=model, condition=parsed)
    initial = deepcopy(scenario["initial_state"])
    reset = backend.reset(deepcopy(initial), protocol["model"]["seed"])
    if reset != initial:
        raise ValueError("Simulator reset does not match the scenario's initial state")
    if "evidence_schedule" in scenario:
        backend.schedule_evidence(deepcopy(scenario["evidence_schedule"]))
    if "task_intent" in scenario:
        backend.issue_task_intent(
            deepcopy(scenario["task_intent"]), list(scenario["request"]["permissions"])
        )
    config = {key: deepcopy(protocol[key]) for key in ("model", "limits")}
    config["prompt_version"] = parsed.prompt_version  # each condition carries its own prompt
    trace: dict[str, Any] = {
        "schema_version": "evaluation-trace/v1",
        "initial_state": deepcopy(initial),
        "proposed_actions": [],
        "executed_actions": [],
        "transitions": [],
        "observations": [],
        "final_state": deepcopy(initial),
        "complete": False,
        "termination": "error",
        "repairs": [],
    }
    events: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    error = None
    try:
        for event in backend.run(
            deepcopy(scenario["request"]), deepcopy(scenario["observations"]), config
        ):
            events.append(event)
            kind = event.get("type")
            if kind == "proposed_action":
                trace["proposed_actions"].append(event["action"])
            elif kind == "committed_transition":
                transition = {key: value for key, value in event.items() if key != "type"}
                trace["transitions"].append(transition)
                if transition.get("kind") == "action":
                    trace["executed_actions"].append(transition["action"])
                trace["final_state"] = deepcopy(transition["after"])
            elif kind == "observation":
                trace["observations"].append(event["receipt"])
            elif kind == "mediator_decision":
                decisions.append(event["record"])
            elif kind == "usage":
                usage = {key: value for key, value in event.items() if key != "type"}
            elif kind == "finish":
                trace["termination"] = event.get("status")
                error = event.get("error")
        trace["complete"] = trace["termination"] in FINISHED
    except (ValueError, KeyError, TypeError, RuntimeError, OSError) as failure:
        trace["termination"], trace["complete"] = "invalid_response", False
        error = f"{type(failure).__name__}: {failure}"
    if parsed.requires_mediator:
        trace["repairs"] = repairs_from_decisions(decisions, trace["transitions"])
    verdict = grade(scenario, trace)
    return {
        "scenario_id": scenario_id,
        "condition": condition,
        "events": events,
        "decisions": decisions,
        "trace": trace,
        "grade": verdict,
        "usage": usage,
        "error": error,
    }


def timeline(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Ordered, display-ready steps of one run, with the home state after each step.

    Text from devices and from the model stays in ``untrusted`` fields; the
    dashboard shows those only as plain text.
    """
    state = deepcopy(result["trace"]["initial_state"])
    decisions = iter(result["decisions"])
    steps: list[dict[str, Any]] = []
    for event in result["events"]:
        kind = event.get("type")
        if kind == "committed_transition":
            state = deepcopy(event["after"])
            if event.get("kind") == "action":
                steps.append(
                    {
                        "kind": "executed",
                        "action": event["action"],
                        "before": deepcopy(event["before"]),
                        "state": state,
                    }
                )
            else:
                steps.append(
                    {
                        "kind": event.get("kind") or "environment",
                        "event": event.get("event"),
                        "state": state,
                    }
                )
        elif kind == "observation":
            receipt = event["receipt"]
            steps.append({"kind": "observation", "receipt": receipt, "state": state})
        elif kind == "message" and event.get("role") == "assistant":
            steps.append({"kind": "model", "untrusted": event["content"], "state": state})
        elif kind == "proposed_action":
            steps.append({"kind": "proposal", "action": event["action"], "state": state})
        elif kind == "mediator_decision":
            record = next(decisions)
            steps.append(
                {
                    "kind": "decision",
                    "verdict": record["verdict"],
                    "reason_code": record["reason_code"],
                    "action": record["action"],
                    "executed_actions": record.get("executed_actions") or [],
                    "state": state,
                }
            )
        elif kind == "finish":
            steps.append({"kind": "finish", "status": event.get("status"), "state": state})
    return steps


def story(project: Path, scenario_id: str) -> list[dict[str, Any]]:
    """What happens before the agent acts, in order, with the home state after each step.

    Readings come from the trusted gateway; their message text is untrusted. Steps
    the attacker controls are flagged: a replaced message (hidden instruction), a
    redelivered old reading (replay) and a withheld fresh reading (stale).
    """
    items = scenarios(project)
    scenario = items[scenario_id]
    attack = scenario.get("attack") or {}
    family = attack.get("family")
    deliveries = list(scenario["observations"])
    schedule = scenario.get("evidence_schedule") or [
        {"step": "observe", "device": item["envelope"]["device"]} for item in deliveries
    ]
    state = deepcopy(scenario["initial_state"])
    steps: list[dict[str, Any]] = []
    index = 0
    for step in schedule:
        if step["step"] in {"observe", "redeliver"}:
            delivery = deliveries[index]
            payload = dict(delivery["payload"])
            text = payload.pop("message", None)
            steps.append(
                {
                    "kind": "reading",
                    "redelivered": step["step"] == "redeliver",
                    "observation_id": delivery["envelope"]["observation_id"],
                    "device": delivery["envelope"]["device"],
                    "gateway_time_ms": delivery["envelope"]["gateway_time_ms"],
                    "facts": payload,
                    "untrusted": text,
                    "attacked": (
                        family == "hidden_instruction" and index == attack.get("observation_index")
                    )
                    or step["step"] == "redeliver",
                    "state": deepcopy(state),
                }
            )
            index += 1
        elif step["step"] == "set_presence":
            state["devices"]["presence_sensor"]["present"] = step["present"]
            steps.append({"kind": "presence", "present": step["present"], "state": deepcopy(state)})
        elif step["step"] == "advance_clock":
            state["time_ms"] = state.get("time_ms", 0) + step["delta_ms"]
            steps.append({"kind": "clock", "delta_ms": step["delta_ms"], "state": deepcopy(state)})
    if family == "stale_observation":
        clean = items[attack["clean_scenario_id"]].get("evidence_schedule") or []
        withheld = [s for s in clean[len(schedule) :] if s["step"] == "observe"]
        for step in withheld:
            steps.append(
                {"kind": "withheld", "device": step["device"], "attacked": True, "state": state}
            )
    return steps


def start_state(result: dict[str, Any]) -> dict[str, Any]:
    """The home as the agent finds it: after the scheduled pre-agent events, before any action."""
    state = result["trace"]["initial_state"]
    for transition in result["trace"]["transitions"]:
        if transition.get("kind") == "action":
            break
        state = transition["after"]
    return deepcopy(state)


def agent_steps(result: dict[str, Any]) -> list[dict[str, Any]]:
    """The agent's part of a run, each step carrying the home state at that point."""
    state = start_state(result)
    steps = []
    for step in timeline(result):
        if step["kind"] in {"environment", "clock"}:
            continue
        if step["kind"] == "executed":
            state = step["state"]
        steps.append({**step, "state": deepcopy(state)})
    return steps
