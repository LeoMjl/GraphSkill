"""Domain types and a durable, validated GraphSkill graph.

Semantic decisions are made outside this module. This layer enforces structural
invariants: references are valid, bindings refer to abstract roles, and an edge
is not called validated without recorded support. The caller is responsible
for confirming evidence excerpts actually occur in public observations.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


STATUS = frozenset({"virtual", "validated", "suspended", "retired"})
ROUTABLE_STATUS = frozenset({"virtual", "validated"})
VERDICTS = frozenset({"supported", "failed", "unknown"})
CHECK_NAMES = ("preconditions", "bindings", "outcome")
SCHEMA_VERSION = 1


def _nonblank(value: Any, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")


def _str_list(value: Any, label: str) -> None:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list")
    for item in value:
        _nonblank(item, f"{label} item")


def _str_dict(value: Any, label: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a dict")
    for k, v in value.items():
        _nonblank(k, f"{label} key")
        _nonblank(v, f"{label} value")


def _json_value(value: Any, label: str) -> None:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{label} must be JSON compatible") from exc


def _time() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_record(verdict: str, data: dict[str, Any]) -> None:
    """Check the shape of a decision; only the reviewer verifies its meaning."""
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        raise ValueError(f"unknown evidence verdict: {verdict!r}")
    if not isinstance(data, dict):
        raise ValueError("edge evidence must be a dict")
    _json_value(data, "edge evidence")
    checks = data.get("checks", {})
    if not isinstance(checks, dict) or set(checks) - set(CHECK_NAMES):
        raise ValueError("invalid edge evidence checks")
    if any(value is not None and type(value) is not bool for value in checks.values()):
        raise ValueError("checks must be boolean or null")
    excerpts = data.get("evidence", [])
    if not isinstance(excerpts, list):
        raise ValueError("evidence must be a list of public observation excerpts")
    for item in excerpts:
        if not isinstance(item, dict):
            raise ValueError("an evidence excerpt must be a dict")
        _nonblank(item.get("step_id"), "evidence step_id")
        _nonblank(item.get("quote"), "evidence quote")
    if "condition_key" in data:
        _nonblank(data["condition_key"], "condition_key")
    if verdict == "supported" and not (
        all(checks.get(k) is True for k in CHECK_NAMES) and excerpts
    ):
        raise ValueError("support requires all three true checks and public evidence")
    if verdict == "failed" and not (
        any(checks.get(k) is False for k in CHECK_NAMES) and excerpts
    ):
        raise ValueError("failure requires an explicit false check and public evidence")


@dataclass(frozen=True)
class Skill:
    """An independently callable capability; one tool or multiple steps."""

    id: str
    name: str
    description: str
    prerequisites: list[str]
    inputs: dict[str, str]
    steps: list[str]
    outputs: dict[str, str]
    completion: list[str]
    tools: list[str]
    active: bool = True
    origin: str = "learned"

    def __post_init__(self) -> None:
        for name in ("id", "name", "description", "origin"):
            _nonblank(getattr(self, name), name)
        for name in ("prerequisites", "steps", "completion", "tools"):
            _str_list(getattr(self, name), name)
        for name in ("inputs", "outputs"):
            _str_dict(getattr(self, name), name)
        if type(self.active) is not bool:
            raise ValueError("active must be boolean")
        if not self.steps or not self.completion:
            raise ValueError("skill requires steps and observable completion conditions")
        # Lists and dicts remain conventional JSON containers for prompt payloads.
        # Copy them so a constructor's mutable arguments cannot modify the model.
        for name in ("prerequisites", "steps", "completion", "tools", "inputs", "outputs"):
            object.__setattr__(self, name, copy.deepcopy(getattr(self, name)))


@dataclass(frozen=True)
class Edge:
    """A conditional transition with target-role <- predecessor/state-role mapping."""

    id: str
    source: str
    target: str
    conditions: list[str]
    mapping: dict[str, str]
    purpose: str
    status: str = "virtual"
    evidence: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        for name in ("id", "source", "target", "purpose"):
            _nonblank(getattr(self, name), name)
        _str_list(self.conditions, "conditions")
        _str_dict(self.mapping, "mapping")
        if not isinstance(self.status, str) or self.status not in STATUS:
            raise ValueError(f"unknown edge status: {self.status!r}")
        if not isinstance(self.evidence, list):
            raise ValueError("edge.evidence must be a list")
        for item in self.evidence:
            if not isinstance(item, dict):
                raise ValueError("evidence record must be a dict")
            _validate_record(item.get("verdict"), item)
        if self.status == "validated" and not any(
            item.get("verdict") == "supported" for item in self.evidence
        ):
            raise ValueError("validated edge requires support evidence")
        for name in ("conditions", "mapping", "evidence"):
            object.__setattr__(self, name, copy.deepcopy(getattr(self, name)))


@dataclass(frozen=True)
class StepRecord:
    """Immutable-ish snapshot of an actual tool interaction."""

    id: str
    tool: str
    arguments: dict[str, Any]
    observation: Any
    ok: bool

    def __post_init__(self) -> None:
        _nonblank(self.id, "id")
        _nonblank(self.tool, "tool")
        if not isinstance(self.arguments, dict):
            raise ValueError("arguments must be a dict")
        if type(self.ok) is not bool:
            raise ValueError("ok must be boolean")
        _json_value(self.arguments, "arguments")
        _json_value(self.observation, "observation")
        object.__setattr__(self, "arguments", copy.deepcopy(self.arguments))
        object.__setattr__(self, "observation", copy.deepcopy(self.observation))


class Graph:
    """Graph with audited mutations and atomic JSON checkpoints.

    The dictionaries are readable for lightweight callers. Use the mutation
    methods rather than modifying them or the nested data structures directly.
    """

    def __init__(
        self,
        skills: Mapping[str, Skill] | None = None,
        edges: Mapping[str, Edge] | None = None,
        history: list[dict[str, Any]] | None = None,
    ) -> None:
        self.skills: dict[str, Skill] = copy.deepcopy(dict(skills or {}))
        self.edges: dict[str, Edge] = copy.deepcopy(dict(edges or {}))
        self.history: list[dict[str, Any]] = copy.deepcopy(history if history is not None else [])
        self.validate()

    def validate(self) -> None:
        """Reject corrupt records or graph references, including at save time."""
        for key, skill in self.skills.items():
            if not isinstance(skill, Skill) or key != skill.id:
                raise ValueError("invalid skill key or object")
            skill.__post_init__()
        for key, edge in self.edges.items():
            if not isinstance(edge, Edge) or key != edge.id:
                raise ValueError("invalid edge key or object")
            edge.__post_init__()
            self._validate_edge(edge)
        if not isinstance(self.history, list) or any(not isinstance(e, dict) for e in self.history):
            raise ValueError("history must be a list of events")
        _json_value(self.history, "history")

    def _validate_edge(self, edge: Edge) -> None:
        if edge.source not in self.skills or edge.target not in self.skills:
            raise ValueError("edge endpoint does not exist")
        source = self.skills[edge.source]
        target = self.skills[edge.target]
        if edge.status != "retired" and (not source.active or not target.active):
            raise ValueError("non-retired edge cannot reference an inactive skill")
        for role, reference in edge.mapping.items():
            if role not in target.inputs:
                raise ValueError(f"edge maps undeclared target role {role!r}")
            kind, dot, slot = reference.partition(".")
            if kind not in {"output", "state"} or not dot or not slot.strip():
                raise ValueError(f"edge mapping must use output.<role> or state.<role>: {reference!r}")
            if kind == "output" and slot not in source.outputs:
                raise ValueError(f"edge maps missing predecessor output {slot!r}")

    def _event(self, kind: str, **data: Any) -> None:
        self.history.append({"kind": kind, "time": _time(), **copy.deepcopy(data)})

    def add_skill(self, skill: Skill) -> None:
        if not isinstance(skill, Skill):
            raise ValueError("expected Skill")
        if skill.id in self.skills:
            raise ValueError(f"duplicate skill ID: {skill.id}")
        skill = copy.deepcopy(skill)
        skill.__post_init__()
        self.skills[skill.id] = skill
        self._event("skill_added", skill_id=skill.id, skill=asdict(skill))

    def add_edge(self, edge: Edge) -> None:
        if not isinstance(edge, Edge):
            raise ValueError("expected Edge")
        if edge.id in self.edges:
            raise ValueError(f"duplicate edge ID: {edge.id}")
        edge = copy.deepcopy(edge)
        edge.__post_init__()
        self._validate_edge(edge)
        self.edges[edge.id] = edge
        self._event("edge_added", edge_id=edge.id, edge=asdict(edge))

    def active_skills(self) -> list[Skill]:
        return [skill for skill in self.skills.values() if skill.active]

    def outgoing(self, skill_id: str) -> list[Edge]:
        """Return routable existing edges; never synthesize edges for routing."""
        skill = self.skills.get(skill_id)
        if skill is None or not skill.active:
            return []
        return [
            edge for edge in self.edges.values()
            if edge.source == skill_id and edge.status in ROUTABLE_STATUS
        ]

    def record_edge(self, edge_id: str, verdict: str, evidence: dict[str, Any]) -> Edge:
        """Record a semantic review, possibly promoting or suspending an edge.

        Supported requires evidence for prerequisites, bindings and outcome.
        Evidence quotes are verified against actual interactions by the caller.
        Three consecutive failures for the same condition key suspend the edge.
        No automatic re-enable occurs; a suspended branch can only be explicitly
        reviewed, never routed. Unknown evidence cannot validate a connection.
        """
        edge = self.edges[edge_id]
        if edge.status == "retired":
            raise ValueError("retired edge is historical, not reviewable")
        _validate_record(verdict, evidence)
        record = copy.deepcopy(evidence)
        record["verdict"] = verdict
        record["time"] = _time()
        record.setdefault("condition_key", json.dumps(edge.conditions, ensure_ascii=False))
        records = [*edge.evidence, record]
        status = edge.status
        if verdict == "supported":
            status = "validated"
        elif verdict == "failed":
            consecutive = 0
            for previous in reversed(records):
                if previous.get("verdict") != "failed" or previous.get("condition_key") != record["condition_key"]:
                    break
                consecutive += 1
            if consecutive >= 3:
                status = "suspended"
        updated = replace(edge, status=status, evidence=records)
        self.edges[edge_id] = updated
        self._event("edge_reviewed", edge_id=edge_id, old_status=edge.status, status=status, record=record)
        return updated

    def retire_edge(self, edge_id: str, reason: str = "interface changed") -> None:
        edge = self.edges[edge_id]
        if edge.status == "retired":
            return
        _nonblank(reason, "reason")
        self.edges[edge_id] = replace(edge, status="retired")
        self._event("edge_retired", edge_id=edge_id, old_status=edge.status, reason=reason)

    def retire_skill(self, skill_id: str, reason: str = "capability reorganized") -> None:
        skill = self.skills[skill_id]
        if not skill.active:
            return
        _nonblank(reason, "reason")
        for edge in self.edges.values():
            if skill_id in {edge.source, edge.target}:
                self.retire_edge(edge.id, reason=f"skill {skill_id} retired: {reason}")
        self.skills[skill_id] = replace(skill, active=False)
        self._event("skill_retired", skill_id=skill_id, reason=reason)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "skills": {key: asdict(skill) for key, skill in self.skills.items()},
            "edges": {key: asdict(edge) for key, edge in self.edges.items()},
            "history": copy.deepcopy(self.history),
        }

    @classmethod
    def from_dict(cls, document: dict[str, Any]) -> Graph:
        if not isinstance(document, dict) or type(document.get("schema_version")) is not int or document.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported or missing graph schema_version")
        skills_data = document.get("skills")
        edges_data = document.get("edges")
        history = document.get("history")
        if not isinstance(skills_data, dict) or not isinstance(edges_data, dict) or not isinstance(history, list):
            raise ValueError("invalid graph document")
        try:
            skills = {key: Skill(**value) for key, value in skills_data.items()}
            edges = {key: Edge(**value) for key, value in edges_data.items()}
        except TypeError as exc:
            raise ValueError("invalid serialized graph record") from exc
        return cls(skills=skills, edges=edges, history=history)

    def clone(self) -> Graph:
        return self.from_dict(self.to_dict())

    def save(self, path: str | Path) -> None:
        """Atomically replace a checkpoint using a temporary file in the same dir."""
        self.validate()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False, encoding="utf-8") as handle:
                tmp_path = Path(handle.name)
                json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink()

    @classmethod
    def load(cls, path: str | Path) -> Graph:
        with Path(path).open(encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))
