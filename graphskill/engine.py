"""Conditional, evidence-aware execution over a persistent skill graph.

The model proposes semantic decisions. The runtime enforces observable facts,
registered tool scope, existing graph topology, and shared resource budgets.
No tool is inferred or executed merely because it appears in model output.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from .graph import Edge, Graph, Skill, StepRecord


class DecisionModel(Protocol):
    def decide(self, prompt_name: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class ToolRegistryLike(Protocol):
    def specs(self) -> list[dict[str, Any]]: ...
    def names(self) -> set[str]: ...
    def call(self, name: str, arguments: dict[str, Any]) -> Any: ...


class LearnerLike(Protocol):
    graph: Graph
    model: DecisionModel

    def learn(self, goal: str, trajectory: list[StepRecord], initial_state: dict | None = None,
              public_state: dict | None = None, run_id: str | None = None) -> list[dict]: ...


@dataclass(frozen=True)
class RunConfig:
    max_model_calls: int = 80
    max_tool_calls: int = 24
    max_skill_tools: int = 8
    max_cycles: int = 64
    enable_graph: bool = True
    enable_learning: bool = True
    learning_model_reserve: int = 0
    learn_during_task: bool = False
    learning_interval: int = 3

    def __post_init__(self) -> None:
        for name in ("max_model_calls", "max_tool_calls", "max_skill_tools", "max_cycles", "learning_interval"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if type(self.learning_model_reserve) is not int or not 0 <= self.learning_model_reserve < self.max_model_calls:
            raise ValueError("learning_model_reserve must be nonnegative and less than max_model_calls")


@dataclass
class SkillInvocation:
    skill_id: str
    bindings: dict[str, Any]
    outputs: dict[str, Any] = field(default_factory=dict)
    completed: bool = False
    step_ids: list[str] = field(default_factory=list)
    reason: str = ""
    evidence: list[dict] = field(default_factory=list)


@dataclass
class RunResult:
    goal: str
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    answer: str | None = None
    status: str = "failed"
    trajectory: list[StepRecord] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    model_calls: int = 0
    tool_calls: int = 0
    skill_invocations: list[SkillInvocation] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, path: str | Path) -> None:
        """Atomically persist a complete trace for independent evidence review."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=f".{path.name}.", suffix=".tmp", delete=False) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(self.to_dict(), temporary, ensure_ascii=False, indent=2, allow_nan=False)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


class BudgetExceeded(RuntimeError):
    """Internal signal that a run's resource allowance is exhausted."""


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _record_text(observation: Any) -> str:
    return observation if isinstance(observation, str) else _canonical(observation)


def _serialized_record(record: StepRecord) -> dict[str, Any]:
    return {**asdict(record), "observation_text": _record_text(record.observation)}


def _safe_json(value: Any) -> Any:
    """Detach public data from mutable handlers and reject non-JSON objects."""
    return json.loads(_canonical(value))


def _quote_evidence(raw: Any, records: list[StepRecord]) -> list[dict] | None:
    if not isinstance(raw, list) or not raw:
        return None
    by_id = {record.id: record for record in records}
    result = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("step_id"), str):
            return None
        step = by_id.get(item["step_id"])
        quote = item.get("quote")
        if (step is None or not isinstance(quote, str) or not quote.strip()
                or quote not in _record_text(step.observation)):
            return None
        result.append({"step_id": step.id, "quote": quote})
    return result


class _BudgetedModel:
    def __init__(self, model: DecisionModel, result: RunResult, config: RunConfig, reserve: bool):
        self.model = model
        self.result = result
        self.total = config.max_model_calls
        self.limit = self.total - (config.learning_model_reserve if reserve else 0)
        self.exhaustion_attempts = 0

    def decide(self, prompt_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.result.model_calls >= self.limit:
            self.exhaustion_attempts += 1
            raise BudgetExceeded("model call allowance exhausted")
        self.result.model_calls += 1
        try:
            response = self.model.decide(prompt_name, copy.deepcopy(payload))
            if not isinstance(response, dict):
                raise ValueError("model response must be a JSON object")
            response = _safe_json(response)
        except Exception as exc:
            # Count unsuccessful calls as well, without exposing credentials or URLs.
            self.result.events.append({"event": "model_error", "prompt": prompt_name,
                                       "type": type(exc).__name__})
            raise
        return response


@dataclass
class _CompletedSkill:
    invocation: SkillInvocation
    records: list[StepRecord]


class Engine:
    def __init__(
        self,
        graph: Graph,
        model: DecisionModel,
        tools: ToolRegistryLike,
        learner: LearnerLike | None = None,
        config: RunConfig = RunConfig(),
        checkpoint: str | Path | None = None,
        evaluator: Callable[[str, str, dict[str, Any], list[StepRecord]], bool] | None = None,
        run_logs_dir: str | Path | None = None,
    ) -> None:
        if learner is not None and learner.graph is not graph:
            raise ValueError("engine and learner must share the same graph instance")
        self.graph = graph
        self.model = model
        self.tools = tools
        self.learner = learner
        self.config = config
        self.checkpoint = checkpoint
        self.evaluator = evaluator
        self.run_logs_dir = Path(run_logs_dir) if run_logs_dir is not None else None

    def _save(self) -> None:
        if self.checkpoint is not None:
            self.graph.save(self.checkpoint)

    def run(self, goal: str, state: dict[str, Any] | None = None) -> RunResult:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be non-empty text")
        if state is not None and not isinstance(state, dict):
            raise ValueError("state must be a dictionary of public values")
        initial_state = _safe_json(state or {})
        result = RunResult(goal=goal, state=_safe_json(initial_state))
        learning = self.learner is not None and self.config.enable_graph and self.config.enable_learning
        budget = _BudgetedModel(self.model, result, self.config, reserve=learning)
        session = _Session(self, result, budget, initial_state, learning)
        try:
            session.execute()
        except BudgetExceeded as exc:
            result.status = "budget_exhausted"
            session.emit("budget_exhausted", reason=str(exc))
        finally:
            self._save()

        # Learning has access to actual trajectory records, never the evaluator's
        # answer key or private environment state. All requests count toward the
        # same budget, including extraction, validation, admission and fission.
        session.learn_if_needed(final=True)
        if self.run_logs_dir is not None:
            result.save(self.run_logs_dir / f"{result.run_id}.json")
        return result


class _Session:
    """One run's transient routing state; no state leaks across tasks."""

    def __init__(self, engine: Engine, result: RunResult, model: _BudgetedModel,
                 initial_state: dict, learning: bool):
        self.engine = engine
        self.graph = engine.graph
        self.tools = engine.tools
        self.config = engine.config
        self.result = result
        self.model = model
        self.initial_state = initial_state
        self.learning = learning
        self.last_learning_step_count = 0
        self.attempted_entries: set[str] = set()

    def emit(self, event: str, **details: Any) -> None:
        self.result.events.append({"event": event, **details})

    def common(self) -> dict[str, Any]:
        return {"goal": self.result.goal, "state": self.result.state,
                "trajectory": [_serialized_record(r) for r in self.result.trajectory]}

    def decide(self, prompt_name: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return self.model.decide(prompt_name, payload)
        except BudgetExceeded:
            raise
        except Exception:
            return None

    def learn_if_needed(self, *, final: bool = False) -> None:
        learner = self.engine.learner
        count = len(self.result.trajectory)
        delta = count - self.last_learning_step_count
        if not self.learning or learner is None or delta <= 0:
            return
        if not final and (not self.config.learn_during_task or delta < self.config.learning_interval):
            return
        # Only invoked at a conventional action boundary or after the run.
        # Never mutate the graph during an internally selected edge transition.
        self.last_learning_step_count = count
        previous_model = learner.model
        previous_limit = self.model.limit
        previous_attempts = self.model.exhaustion_attempts
        if final:
            self.model.limit = self.model.total
        learner.model = self.model
        self.emit("learning_boundary", step_count=count, final=final)
        try:
            events = learner.learn(self.result.goal, copy.deepcopy(self.result.trajectory),
                                   initial_state=_safe_json(self.initial_state),
                                   public_state=_safe_json(self.result.state), run_id=self.result.run_id)
            if isinstance(events, list):
                self.result.events.extend(events)
        except BudgetExceeded:
            pass
        except Exception as exc:
            self.emit("learning_error", error_type=type(exc).__name__)
        finally:
            learner.model = previous_model
            self.model.limit = previous_limit
            if self.model.exhaustion_attempts > previous_attempts:
                self.emit("learning_budget_exhausted", final=final)
            self.engine._save()

    def _execute_tool(self, name: Any, arguments: Any, scope: set[str]) -> StepRecord | None:
        if (not isinstance(name, str) or name not in scope or name not in self.tools.names()
                or not isinstance(arguments, dict)):
            self.emit("tool_rejected", reason="invalid tool, scope or arguments", tool=name if isinstance(name, str) else None)
            return None
        if self.result.tool_calls >= self.config.max_tool_calls:
            raise BudgetExceeded("tool call allowance exhausted")
        self.result.tool_calls += 1
        try:
            response = self.tools.call(name, _safe_json(arguments))
            observation = _safe_json(response.observation)
            ok = response.ok is True
        except Exception as exc:
            observation = {"error_type": type(exc).__name__}
            ok = False
        record = StepRecord(id=f"step-{self.result.tool_calls:04d}", tool=name,
                            arguments=_safe_json(arguments), observation=observation, ok=ok)
        self.result.trajectory.append(record)
        self.result.state["last_observation"] = observation
        self.emit("tool_result", step_id=record.id, tool=name, ok=ok)
        return record

    @staticmethod
    def _bindings(skill: Skill, raw: Any) -> bool:
        return isinstance(raw, dict) and set(raw) == set(skill.inputs) and all(v is not None for v in raw.values())

    def _active_inventory(self) -> dict:
        inventory = self.graph.to_dict()
        inventory["history"] = []
        inventory["skills"] = {sid: spec for sid, spec in inventory["skills"].items() if spec["active"]}
        inventory["edges"] = {eid: {**spec, "evidence": []}
                              for eid, spec in inventory["edges"].items()
                              if spec["source"] in inventory["skills"] and spec["target"] in inventory["skills"]
                              and spec["status"] in {"virtual", "validated"}}
        return inventory

    def _entry_key(self, inventory: dict | None = None) -> str:
        return _canonical({"state": self.result.state, "graph": inventory if inventory is not None else self._active_inventory()})

    def entry(self) -> tuple[Skill, dict] | None:
        inventory = self._active_inventory()
        state_key = self._entry_key(inventory)
        if state_key in self.attempted_entries:
            self.emit("entry_skipped", reason="same public state and active graph were already considered")
            return None
        self.attempted_entries.add(state_key)
        if not inventory["skills"]:
            self.emit("entry_declined", reason="no active skills")
            return None
        decision = self.decide("entry", {**self.common(), "graph": inventory,
                                           "available_tools": self.tools.specs()})
        if not decision or decision.get("skill_id") is None:
            self.emit("entry_declined", reason="no applicable entry or invalid response")
            return None
        sid = decision.get("skill_id")
        skill = self.graph.skills.get(sid) if isinstance(sid, str) else None
        bindings = decision.get("bindings")
        if skill is None or not skill.active or not self._bindings(skill, bindings):
            self.emit("entry_rejected", reason="inactive/unknown skill or invalid bindings")
            return None
        self.emit("entry", skill_id=skill.id, bindings=bindings)
        return skill, bindings

    def execute_skill(self, skill: Skill, bindings: dict) -> _CompletedSkill:
        invocation = SkillInvocation(skill_id=skill.id, bindings=_safe_json(bindings))
        self.result.skill_invocations.append(invocation)
        records: list[StepRecord] = []
        scope = set(skill.tools) & self.tools.names()
        if scope != set(skill.tools):
            invocation.reason = "skill requires unavailable registered tools"
        else:
            try:
                while True:
                    payload = {**self.common(), "skill": asdict(skill), "bindings": bindings,
                               "local_trajectory": [_serialized_record(r) for r in records],
                               "available_tools": [s for s in self.tools.specs() if s.get("name") in scope],
                               "remaining_skill_tools": self.config.max_skill_tools - len(records)}
                    decision = self.decide("skill_action", payload)
                    if not decision:
                        invocation.reason = "invalid skill action"
                        break
                    if decision.get("action") == "tool":
                        if len(records) >= self.config.max_skill_tools:
                            invocation.reason = "skill tool allowance exhausted"
                            break
                        record = self._execute_tool(decision.get("tool"), decision.get("arguments"), scope)
                        if record is None:
                            invocation.reason = "tool action rejected"
                            break
                        records.append(record)
                        invocation.step_ids.append(record.id)
                    elif decision.get("action") == "complete":
                        outputs = decision.get("outputs")
                        proposed_quotes = _quote_evidence(decision.get("evidence"), records)
                        ok_ids = {r.id for r in records if r.ok}
                        if (not isinstance(outputs, dict) or set(outputs) != set(skill.outputs)
                                or any(value is None for value in outputs.values())
                                or not proposed_quotes or not any(q["step_id"] in ok_ids for q in proposed_quotes)):
                            invocation.reason = "unobserved completion or invalid output roles"
                            break
                        verification = self.decide("validate_skill", {**self.common(), "skill": asdict(skill),
                                                                      "bindings": bindings, "outputs": outputs,
                                                                      "proposed_evidence": proposed_quotes,
                                                                      "local_trajectory": [_serialized_record(r) for r in records]})
                        quotes = _quote_evidence(verification.get("evidence"), records) if verification else None
                        if not (verification and verification.get("supported") is True and quotes
                                and any(q["step_id"] in ok_ids for q in quotes)):
                            invocation.reason = "skill completion was not supported by observed evidence"
                            break
                        invocation.outputs = _safe_json(outputs)
                        invocation.evidence = quotes
                        invocation.completed = True
                        invocation.reason = str(verification.get("reason", "supported"))
                        # Make successful outputs available by their declared role;
                        # only verified local results enter the public state.
                        prior = self.result.state.get("outputs")
                        merged = {**(prior if isinstance(prior, dict) else {}), **invocation.outputs}
                        for role, value in invocation.outputs.items():
                            if role not in {"outputs", "last_observation"}:
                                self.result.state[role] = value
                        self.result.state["outputs"] = merged
                        break
                    elif decision.get("action") == "fail":
                        invocation.reason = str(decision.get("reason", "model reported skill failure"))
                        break
                    else:
                        invocation.reason = "unknown skill action"
                        break
            except BudgetExceeded:
                invocation.reason = "interrupted by run budget"
                self.emit("skill_interrupted", skill_id=skill.id, step_ids=invocation.step_ids)
                raise
        self.emit("skill_completed" if invocation.completed else "skill_failed", skill_id=skill.id,
                  step_ids=invocation.step_ids, reason=invocation.reason)
        return _CompletedSkill(invocation, records)

    def _mapping_agrees(self, edge: Edge, outputs: dict, state: dict, bindings: dict) -> bool:
        for target_role, reference in edge.mapping.items():
            namespace, separator, role = reference.partition(".")
            source = outputs if namespace == "output" else state if namespace == "state" else None
            if (not separator or source is None or role not in source or target_role not in bindings
                    or _canonical(source[role]) != _canonical(bindings[target_role])):
                return False
        return True

    def successor(self, source: _CompletedSkill) -> tuple[Edge, Skill, dict, dict] | None:
        source_id = source.invocation.skill_id
        outgoing = self.graph.outgoing(source_id)
        if not outgoing:
            self.emit("graph_exit", reason="no existing eligible outgoing edge", skill_id=source_id)
            return None
        entry_state = _safe_json(self.result.state)
        decision = self.decide("successor", {**self.common(), "skill": asdict(self.graph.skills[source_id]),
                                             "bindings": source.invocation.bindings,
                                             "source_outputs": source.invocation.outputs,
                                             "outgoing_edges": [asdict(e) for e in outgoing],
                                             "successor_skills": [asdict(self.graph.skills[e.target]) for e in outgoing],
                                             "available_tools": self.tools.specs()})
        if not decision or decision.get("edge_id") is None:
            self.emit("graph_exit", reason="no suitable successor", skill_id=source_id)
            return None
        chosen = next((edge for edge in outgoing if edge.id == decision.get("edge_id")), None)
        if chosen is None:
            self.emit("successor_rejected", reason="edge is not an existing eligible outgoing edge", skill_id=source_id)
            return None
        target = self.graph.skills[chosen.target]
        bindings = decision.get("bindings")
        if (not target.active or not self._bindings(target, bindings)
                or not self._mapping_agrees(chosen, source.invocation.outputs, entry_state, bindings)):
            self.emit("successor_rejected", reason="target bindings do not agree with edge mapping", edge_id=chosen.id)
            return None
        self.emit("edge_selected", edge_id=chosen.id, source=source_id, target=target.id)
        return chosen, target, bindings, entry_state

    def validate_edge(self, edge: Edge, source: _CompletedSkill, target: _CompletedSkill, entry_state: dict) -> str:
        records = source.records + target.records
        src = source.invocation
        dst = target.invocation
        verification = self.decide("validate_edge", {
            "goal": self.result.goal, "edge": asdict(edge),
            "source_skill": asdict(self.graph.skills[edge.source]), "target_skill": asdict(self.graph.skills[edge.target]),
            "source_outputs": src.outputs, "source_completed": src.completed,
            "entry_state": entry_state, "target_bindings": dst.bindings,
            "target_outputs": dst.outputs, "target_completed": dst.completed,
            "trajectory": [_serialized_record(r) for r in records],
            "source_step_ids": src.step_ids, "target_step_ids": dst.step_ids,
        })
        raw_checks = verification.get("checks") if verification else None
        keys = {"preconditions", "bindings", "outcome"}
        checks = raw_checks if (isinstance(raw_checks, dict) and set(raw_checks) == keys
                                and all(v is None or type(v) is bool for v in raw_checks.values())) else None
        quotes = _quote_evidence(verification.get("evidence"), records) if verification else None
        mapping_ok = self._mapping_agrees(edge, src.outputs, entry_state, dst.bindings)
        src_ids = {r.id for r in source.records if r.ok}
        dst_ids = {r.id for r in target.records if r.ok}
        quoted_ids = {q["step_id"] for q in quotes or []}
        model_verdict = verification.get("verdict") if verification else None
        verdict = "unknown"
        if (model_verdict == "supported" and checks and all(v is True for v in checks.values()) and quotes
                and src.completed and dst.completed and mapping_ok and quoted_ids & src_ids and quoted_ids & dst_ids):
            verdict = "supported"
        elif (model_verdict == "failed" and checks and any(v is False for v in checks.values()) and quotes
              and quoted_ids & set(dst.step_ids)):
            verdict = "failed"
        if verdict == "unknown":
            checks = {key: None for key in keys}
        data = {"checks": checks, "evidence": quotes or [],
                "run_id": self.result.run_id,
                "condition_key": _canonical(edge.conditions),
                "reason": str(verification.get("reason", "insufficient observed evidence")) if verification else "invalid verification"}
        self.graph.record_edge(edge.id, verdict, data)
        self.engine._save()
        self.emit("edge_evidence", edge_id=edge.id, verdict=verdict)
        return verdict

    def _finish(self, answer: str) -> None:
        self.result.answer = answer
        self.result.status = "unverified"
        if self.engine.evaluator is not None:
            try:
                verified = self.engine.evaluator(self.result.goal, answer,
                                                 _safe_json(self.result.state), copy.deepcopy(self.result.trajectory))
            except Exception as exc:
                self.emit("evaluator_error", error_type=type(exc).__name__)
            else:
                if verified is True:
                    self.result.status = "verified"
                elif verified is False:
                    self.result.status = "failed"
        self.emit("finished", status=self.result.status)

    def execute(self) -> None:
        # A completed skill can only be followed by one of its existing edges.
        # A missing/invalid edge exits to ReAct, which alone may propose Finish.
        # Graph re-entry always follows a real conventional action and changed state.
        mode = "entry" if self.config.enable_graph else "react"
        current: tuple[Skill, dict] | None = None
        pending: tuple[Edge, _CompletedSkill, dict] | None = None
        completed: _CompletedSkill | None = None
        require_action = False
        for _ in range(self.config.max_cycles):
            if mode == "entry":
                current = self.entry()
                if current is None:
                    mode = "react"
                else:
                    mode = "skill"
            elif mode == "skill":
                assert current is not None
                skill, bindings = current
                completed = self.execute_skill(skill, bindings)
                transition_verdict = None
                if pending is not None:
                    edge, source, entry_state = pending
                    transition_verdict = self.validate_edge(edge, source, completed, entry_state)
                    pending = None
                if completed.invocation.completed and transition_verdict in {None, "supported"}:
                    mode = "successor"
                else:
                    require_action = True
                    mode = "react"
                    self.emit("graph_exit", reason="skill failed" if not completed.invocation.completed else
                              "transition was not supported by execution evidence", skill_id=skill.id)
            elif mode == "successor":
                assert completed is not None
                selected = self.successor(completed)
                if selected is None:
                    mode = "react"
                    # ReAct may directly finish a successfully completed task,
                    # but cannot return to the graph without a real tool action.
                else:
                    edge, skill, bindings, entry_state = selected
                    pending = (edge, completed, entry_state)
                    current = (skill, bindings)
                    mode = "skill"
            else:
                decision = self.decide("react", {**self.common(), "available_tools": self.tools.specs(),
                                                  "requires_action": require_action})
                if not decision:
                    continue
                action = decision.get("action")
                if action == "tool":
                    before = self._entry_key() if self.config.enable_graph else None
                    record = self._execute_tool(decision.get("tool"), decision.get("arguments"), self.tools.names())
                    if record is None:
                        continue
                    self.emit("react_action", step_id=record.id)
                    require_action = False
                    self.learn_if_needed()
                    if self.config.enable_graph:
                        after = self._entry_key()
                        if after != before and after not in self.attempted_entries:
                            mode = "entry"
                elif action == "finish":
                    answer = decision.get("answer")
                    if not isinstance(answer, str) or not answer.strip():
                        self.emit("finish_rejected", reason="answer must be non-empty text")
                        continue
                    if require_action:
                        self.emit("finish_after_graph_failure", reason="no claim of success without independent evaluator")
                    self._finish(answer)
                    return
                elif action == "fail":
                    self.result.status = "failed"
                    self.emit("run_failed", reason=str(decision.get("reason", "model reported task failure")))
                    return
                else:
                    self.emit("react_rejected", reason="unknown action")
        raise BudgetExceeded("execution cycle allowance exhausted")
