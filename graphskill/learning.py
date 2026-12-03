"""Model-led, evidence-bound skill learning and graph maintenance.

The model makes semantic decisions; the implementation enforces factual
contracts and transactional graph changes. Association is not execution.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any
from uuid import uuid4

from .graph import Edge, Graph, Skill, StepRecord


def observation_text(observation: Any) -> str:
    """Canonical observation text used for exact-quote evidence checks."""
    if isinstance(observation, str):
        return observation
    return json.dumps(observation, ensure_ascii=False, sort_keys=True)


def _trajectory_view(trajectory: list[StepRecord]) -> list[dict]:
    return [
        {**asdict(step), "observation_text": observation_text(step.observation)}
        for step in trajectory
    ]


def _graph_view(graph: Graph) -> dict:
    """Send the entire capability/edge index, not the unbounded audit log."""
    return {
        "skills": {key: asdict(node) for key, node in graph.skills.items()},
        "edges": {key: asdict(edge) for key, edge in graph.edges.items()},
    }


def verify_quotes(evidence: Any, trajectory: list[StepRecord]) -> list[dict]:
    """Reject missing, fabricated, or out-of-scope observation excerpts."""
    records = {step.id: step for step in trajectory}
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("at least one source observation quote is required")
    clean = []
    for citation in evidence:
        if not isinstance(citation, dict):
            raise ValueError("evidence citation must be an object")
        step_id, quote = citation.get("step_id"), citation.get("quote")
        if not isinstance(step_id, str) or step_id not in records:
            raise ValueError("evidence references an unavailable step")
        if not isinstance(quote, str) or not quote.strip():
            raise ValueError("evidence quote must be non-empty")
        if quote not in observation_text(records[step_id].observation):
            raise ValueError(f"evidence is not an exact observation quote: {step_id}")
        clean.append({"step_id": step_id, "quote": quote})
    return clean


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    return [_string(item, field) for item in value]


def _roles(value: Any, field: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must map role names to strings")
    return {_string(k, field): _string(v, field) for k, v in value.items()}


def _objects(value: Any, field: str) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(i, dict) for i in value):
        raise ValueError(f"{field} must be a list of objects")
    return value


def _values(value: Any, field: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(k, str) or not k.strip() for k in value):
        raise ValueError(f"{field} must map non-empty role names to JSON values")
    json.dumps(value, ensure_ascii=False, allow_nan=False)
    return value


def _fresh_id(existing: dict, prefix: str) -> str:
    counter = len(existing) + 1
    while f"{prefix}_{counter:06d}" in existing:
        counter += 1
    return f"{prefix}_{counter:06d}"


class Learner:
    """Learn from factual trajectories, without filtering semantic candidates.

    A model implements `decide(prompt_name, payload) -> dict`. A decision
    budget/transport proxy may replace self.model; this class never retries
    calls automatically. enable_virtual controls *speculative* compositions,
    not the required unvalidated reconstruction connections of fission.
    """

    def __init__(
        self,
        graph: Graph,
        model: Any,
        allowed_tools: set[str],
        enable_fission: bool = True,
        enable_virtual: bool = True,
    ) -> None:
        self.graph = graph
        self.model = model
        self.allowed_tools = set(allowed_tools)
        self.enable_fission = enable_fission
        self.enable_virtual = enable_virtual

    def _emit(self, events: list[dict], kind: str, **fields: Any) -> None:
        event = {"type": kind, "kind": kind, "run_id": self._run_id, **fields}
        self.graph.history.append(event)
        events.append(event)

    def _call(self, name: str, payload: dict) -> dict:
        reply = self.model.decide(name, payload)
        if not isinstance(reply, dict):
            raise ValueError(f"{name} must return a JSON object")
        return reply

    def _skill(self, spec: dict, skill_id: str, origin: str = "learned") -> Skill:
        skill = Skill(
            id=skill_id,
            name=_string(spec.get("name"), "name"),
            description=_string(spec.get("description"), "description"),
            prerequisites=_strings(spec.get("prerequisites"), "prerequisites"),
            inputs=_roles(spec.get("inputs"), "inputs"),
            steps=_strings(spec.get("steps"), "steps"),
            outputs=_roles(spec.get("outputs"), "outputs"),
            completion=_strings(spec.get("completion"), "completion"),
            tools=_strings(spec.get("tools"), "tools"),
            origin=origin,
        )
        if not skill.steps or not skill.completion:
            raise ValueError("skill must declare execution and completion")
        if len(set(skill.tools)) != len(skill.tools):
            raise ValueError("duplicate skill tool names")
        if not set(skill.tools).issubset(self.allowed_tools):
            raise ValueError("skill contains unregistered tools")
        return skill

    def _candidate(
        self, spec: dict, trajectory: list[StepRecord]
    ) -> tuple[Skill, dict, list[StepRecord]]:
        skill = self._skill(spec, _fresh_id(self.graph.skills, "skill"))
        step_ids = _strings(spec.get("source_step_ids"), "source_step_ids")
        records = {step.id: step for step in trajectory}
        if not step_ids or len(set(step_ids)) != len(step_ids):
            raise ValueError("source steps must be non-empty and unique")
        if any(step_id not in records for step_id in step_ids):
            raise ValueError("source trajectory step does not exist")
        selected_set = set(step_ids)
        # Reconstruct source ordering from facts, not the candidate's ordering.
        selected = [step for step in trajectory if step.id in selected_set]
        if [step.id for step in selected] != step_ids:
            raise ValueError("source step IDs must follow observed chronological order")
        if not set(skill.tools).issubset({step.tool for step in selected}):
            raise ValueError("candidate claims tools absent from selected source steps")
        candidate = {**asdict(skill), "source_step_ids": step_ids}
        return skill, candidate, selected

    @staticmethod
    def _signature(edge: Edge) -> tuple:
        return (
            edge.source,
            edge.target,
            tuple(sorted(set(edge.conditions))),
            tuple(sorted(edge.mapping.items())),
            edge.purpose,
        )

    def _edge(self, graph: Graph, spec: dict) -> Edge:
        return Edge(
            id=_fresh_id(graph.edges, "edge"),
            source=_string(spec.get("source"), "source"),
            target=_string(spec.get("target"), "target"),
            conditions=_strings(spec.get("conditions"), "conditions"),
            mapping=_roles(spec.get("mapping"), "mapping"),
            purpose=_string(spec.get("purpose"), "purpose"),
            status="virtual",
        )

    def _insert_edge(self, graph: Graph, spec: dict) -> tuple[Edge, bool]:
        edge = self._edge(graph, spec)
        signature = self._signature(edge)
        for existing in graph.edges.values():
            if self._signature(existing) == signature:
                # Never revive a suspended/retired branch via duplication.
                return existing, False
        graph.add_edge(edge)
        return edge, True

    @staticmethod
    def _path_edges(
        graph: Graph, ids: list[str], require_validated: bool = False
    ) -> list[list[Edge]]:
        active = {skill.id for skill in graph.active_skills()}
        if any(node_id not in active for node_id in ids):
            raise ValueError("path includes unavailable skill")
        branches = []
        for source, target in zip(ids, ids[1:]):
            matching = [
                e for e in graph.outgoing(source)
                if e.target == target and (not require_validated or e.status == "validated")
            ]
            if not matching:
                raise ValueError(f"no existing routable edge {source} -> {target}")
            branches.append(matching)
        return branches

    def _commit(self, trial: Graph) -> None:
        # Preserve graph object identity: runtime and learner share this graph.
        trial.validate()
        self.graph.skills = trial.skills
        self.graph.edges = trial.edges
        self.graph.history = trial.history

    def _fission(
        self,
        goal: str,
        candidate: dict,
        old_id: str,
        events: list[dict],
        source_evidence: list[dict],
    ) -> list[str]:
        old = self.graph.skills[old_id]
        affected = [
            edge for edge in self.graph.edges.values()
            if (edge.source == old_id or edge.target == old_id)
            and edge.status in {"validated", "virtual"}
        ]
        payload = {
            "goal": goal,
            "candidate": candidate,
            "graph": _graph_view(self.graph),
            "old_skill": asdict(old),
            "affected_edges": [asdict(edge) for edge in affected],
            "source_evidence": source_evidence,
            "run_id": self._run_id,
            "old_provenance": [
                event for event in self.graph.history
                if event.get("skill_id") == old_id
                or (isinstance(event.get("new_skill_ids"), list)
                    and old_id in event["new_skill_ids"])
                or (isinstance(event.get("candidate"), dict)
                    and event["candidate"].get("id") == old_id)
            ],
        }
        proposal = self._call("fission", payload)
        specs = _objects(proposal.get("fragments"), "fragments")
        path = _strings(proposal.get("path"), "path")
        shared_id = _string(proposal.get("shared_id"), "shared_id")
        edge_specs = _objects(proposal.get("edges"), "edges")
        if len(path) < 2 or old_id in path:
            raise ValueError("fission must expose an internal fragment in a replacement path")
        trial = self.graph.clone()
        new_ids = []
        for spec in specs:
            fragment_id = _string(spec.get("id"), "fragment id")
            if fragment_id in trial.skills:
                raise ValueError("new fission fragment ID is already occupied")
            fragment = self._skill(spec, fragment_id, origin="fission")
            if not set(fragment.tools).issubset(old.tools):
                raise ValueError("new fragment claims tools absent from original skill")
            trial.add_skill(fragment)
            new_ids.append(fragment.id)
        if shared_id not in new_ids or shared_id not in path:
            raise ValueError("unexposed shared fragment must be a new skill in the path")
        if not set(new_ids).issubset(path):
            raise ValueError("fission contains fragments outside the reconstruction path")

        trial.retire_skill(old_id)
        old_edges = {edge.id: edge for edge in affected}
        covered: set[str] = set()
        internal_pairs = set(zip(path, path[1:]))
        for spec in edge_specs:
            edge = self._edge(trial, spec)
            replacements = _strings(spec.get("replaces_edge_ids", []), "replaces_edge_ids")
            pair = (edge.source, edge.target)
            if not replacements and pair not in internal_pairs:
                raise ValueError("fission edge is unrelated to its reconstructed path")
            for edge_id in replacements:
                if edge_id not in old_edges or edge_id in covered:
                    raise ValueError("replacement names an unknown or repeated affected edge")
                previous = old_edges[edge_id]
                expected = (
                    path[-1] if previous.source == old_id else previous.source,
                    path[0] if previous.target == old_id else previous.target,
                )
                if pair != expected:
                    raise ValueError("replacement does not preserve the original path interface")
                covered.add(edge_id)
            inserted, _ = self._insert_edge(trial, spec)
            if inserted.status not in {"virtual", "validated"}:
                raise ValueError("fission would rely on an unavailable edge")

        if covered != set(old_edges):
            raise ValueError("fission leaves original routable incident edges unreconstructed")
        self._path_edges(trial, path)
        review = self._call(
            "validate_fission",
            {**payload, "proposal": proposal, "resulting_graph": _graph_view(trial)},
        )
        if review.get("supported") is not True:
            raise ValueError("fission review rejected: " + str(review.get("reason", "")))

        self._commit(trial)
        self._emit(
            events, "skill_fission", retired_skill_id=old_id, shared_skill_id=shared_id,
            path=path, new_skill_ids=new_ids, replaced_edge_ids=sorted(covered),
            evidence=source_evidence, reason=review.get("reason", ""),
        )
        return new_ids

    def _virtual_edges(self, goal: str, new_ids: list[str], events: list[dict]) -> None:
        if not self.enable_virtual or not new_ids:
            return
        try:
            decision = self._call(
                "virtual_edges",
                {
                    "goal": goal,
                    "graph": _graph_view(self.graph),
                    "new_skill_ids": new_ids,
                    "run_id": self._run_id,
                },
            )
            proposals = _objects(decision.get("edges"), "edges")
        except Exception as error:
            self._emit(events, "virtual_edge_proposal_failed", reason=str(error))
            return
        for spec in proposals:
            try:
                # At least one endpoint must be new. Unrelated old-old links
                # are not silently inserted by speculative discovery.
                if not ({spec.get("source"), spec.get("target")} & set(new_ids)):
                    raise ValueError("virtual edge must involve a newly admitted skill")
                edge, created = self._insert_edge(self.graph, spec)
                if created:
                    self._emit(events, "virtual_edge_created", edge_id=edge.id,
                               source=edge.source, target=edge.target)
                else:
                    self._emit(events, "virtual_edge_duplicate", edge_id=edge.id)
            except Exception as error:
                self._emit(events, "virtual_edge_rejected", reason=str(error),
                           proposal=spec)

    def _observed_groups(
        self, proposal: dict, trajectory: list[StepRecord], edge: Edge
    ) -> tuple[list[StepRecord], list[StepRecord]]:
        source = self.graph.skills.get(edge.source)
        target = self.graph.skills.get(edge.target)
        if source is None or target is None or not source.active or not target.active:
            raise ValueError("observed connection must involve active existing skills")
        position = {step.id: i for i, step in enumerate(trajectory)}

        def group(field: str, skill: Skill) -> list[StepRecord]:
            ids = _strings(proposal.get(field), field)
            if not ids or len(set(ids)) != len(ids) or any(step_id not in position for step_id in ids):
                raise ValueError(f"{field} must be a nonempty set of actual unique steps")
            positions = [position[step_id] for step_id in ids]
            if positions != sorted(positions):
                raise ValueError(f"{field} must follow observed chronology")
            steps = [trajectory[i] for i in positions]
            if not {step.tool for step in steps}.issubset(set(skill.tools) & self.allowed_tools):
                raise ValueError(f"{field} contains tools outside the existing capability")
            if not any(step.ok for step in steps):
                raise ValueError(f"{field} contains no successful tool observation")
            return steps

        source_steps = group("source_step_ids", source)
        target_steps = group("target_step_ids", target)
        if position[source_steps[-1].id] >= position[target_steps[0].id]:
            raise ValueError("predecessor work must complete before the successor begins")

        source_outputs = _values(proposal.get("source_outputs"), "source_outputs")
        target_bindings = _values(proposal.get("target_bindings"), "target_bindings")
        target_outputs = _values(proposal.get("target_outputs"), "target_outputs")
        transition_state = _values(proposal.get("transition_state"), "transition_state")
        if set(source_outputs) != set(source.outputs):
            raise ValueError("source_outputs must bind exactly the source output roles")
        if set(target_bindings) != set(target.inputs):
            raise ValueError("target_bindings must bind exactly the successor input roles")
        if set(target_outputs) != set(target.outputs):
            raise ValueError("target_outputs must bind exactly the successor output roles")
        for role, reference in edge.mapping.items():
            kind, _, slot = reference.partition(".")
            values = source_outputs if kind == "output" else transition_state
            if (
                kind not in {"output", "state"} or not slot
                or role not in target_bindings or slot not in values
                or json.dumps(values[slot], sort_keys=True) != json.dumps(target_bindings[role], sort_keys=True)
            ):
                raise ValueError("observed edge mapping does not match the actual role values")
        return source_steps, target_steps

    def _observe_connections(
        self, goal: str, trajectory: list[StepRecord], context: dict, events: list[dict]
    ) -> None:
        """Discover demonstrated relationships independently of virtual expansion.

        The model proposes two factual blocks attributable to existing
        capabilities, and a separate model review checks applicability,
        bindings and local outcomes. Unlike virtual discovery, success here
        provides evidence of an observed transition, not a skill invocation.
        """
        if len(trajectory) < 2 or len(self.graph.active_skills()) < 2:
            return
        payload = {
            "goal": goal,
            "graph": _graph_view(self.graph),
            "trajectory": _trajectory_view(trajectory),
            **context,
        }
        try:
            response = self._call("observed_connections", payload)
            proposals = _objects(response.get("connections"), "connections")
        except Exception as error:
            self._emit(events, "observed_connection_proposal_failed", reason=str(error))
            return
        for index, proposal in enumerate(proposals):
            try:
                edge = self._edge(self.graph, proposal)
                source_steps, target_steps = self._observed_groups(proposal, trajectory, edge)
                # A repeated online learning boundary can cover the same
                # observed pair. Do not count the same run/step groups twice.
                existing = next(
                    (e for e in self.graph.edges.values() if self._signature(e) == self._signature(edge)),
                    None,
                )
                if existing is not None:
                    if existing.status in {"retired", "suspended"}:
                        raise ValueError("observed discovery cannot reactivate an unavailable edge")
                    if any(
                        record.get("source") == "observed_trajectory"
                        and record.get("run_id") == self._run_id
                        and record.get("source_step_ids") == proposal["source_step_ids"]
                        and record.get("target_step_ids") == proposal["target_step_ids"]
                        for record in existing.evidence
                    ):
                        self._emit(events, "observed_connection_duplicate", edge_id=existing.id)
                        continue

                review = self._call(
                    "validate_observed_connection",
                    {**payload, "graph": _graph_view(self.graph), "proposal": proposal,
                     "source_steps": _trajectory_view(source_steps),
                     "target_steps": _trajectory_view(target_steps)},
                )
                checks = review.get("checks")
                if (
                    review.get("supported") is not True or not isinstance(checks, dict)
                    or set(checks) != {"preconditions", "bindings", "outcome"}
                    or not all(value is True for value in checks.values())
                ):
                    raise ValueError("observed connection lacks independent support")
                evidence = verify_quotes(review.get("evidence"), trajectory)
                cited = {citation["step_id"] for citation in evidence}
                if not (
                    any(step.ok and step.id in cited for step in source_steps)
                    and any(step.ok and step.id in cited for step in target_steps)
                ):
                    raise ValueError("review must cite successful observations from both work blocks")

                trial = self.graph.clone()
                inserted, created = self._insert_edge(trial, proposal)
                if inserted.status not in {"virtual", "validated"}:
                    raise ValueError("observed discovery cannot revive a retired/suspended edge")
                trial.record_edge(inserted.id, "supported", {
                    "checks": checks,
                    "evidence": evidence,
                    "reason": _string(review.get("reason"), "review reason"),
                    "run_id": self._run_id,
                    "source": "observed_trajectory",
                    "source_step_ids": proposal["source_step_ids"],
                    "target_step_ids": proposal["target_step_ids"],
                    "source_outputs": proposal["source_outputs"],
                    "target_bindings": proposal["target_bindings"],
                    "transition_state": proposal["transition_state"],
                    "target_outputs": proposal["target_outputs"],
                })
                self._commit(trial)
                self._emit(events, "observed_connection_supported", edge_id=inserted.id,
                           created=created, evidence=evidence,
                           source_steps=_trajectory_view(source_steps),
                           target_steps=_trajectory_view(target_steps))
            except Exception as error:
                self._emit(events, "observed_connection_rejected", index=index, reason=str(error))

    def learn(
        self, goal: str, trajectory: list[StepRecord],
        initial_state: dict | None = None, public_state: dict | None = None,
        run_id: str | None = None,
    ) -> list[dict]:
        """Extract, validate, admit, and expand capabilities from this trajectory."""
        self._run_id = run_id or uuid4().hex
        events: list[dict] = []
        if not trajectory:
            return events
        if len({step.id for step in trajectory}) != len(trajectory):
            self._emit(events, "extraction_failed", reason="duplicate source step IDs")
            return events
        full_trajectory = _trajectory_view(trajectory)
        context = {
            "initial_state": initial_state or {},
            "public_state": public_state or {},
            "run_id": self._run_id,
        }
        try:
            extraction = self._call(
                "extract",
                {"goal": goal, "trajectory": full_trajectory,
                 "allowed_tools": sorted(self.allowed_tools), **context},
            )
            candidates = _objects(extraction.get("candidates"), "candidates")
        except Exception as error:
            self._emit(events, "extraction_failed", reason=str(error))
            candidates = []

        for index, spec in enumerate(candidates):
            try:
                skill, candidate, selected = self._candidate(spec, trajectory)
                validation = self._call(
                    "validate_source",
                    {"goal": goal, "candidate": candidate,
                     "trajectory": _trajectory_view(selected),
                     "full_trajectory": full_trajectory,
                     "allowed_tools": sorted(self.allowed_tools), **context},
                )
                if validation.get("supported") is not True:
                    self._emit(events, "source_rejected", index=index,
                               reason=validation.get("reason", "unsupported source"))
                    continue
                evidence = verify_quotes(validation.get("evidence"), selected)
                cited = {citation["step_id"] for citation in evidence}
                if not any(step.ok and step.id in cited for step in selected):
                    raise ValueError("source completion requires at least one successful observation quote")
                self._emit(events, "source_validated", index=index,
                           candidate=candidate, evidence=evidence,
                           source_steps=_trajectory_view(selected))

                active_ids = {node.id for node in self.graph.active_skills()}
                decision = self._call(
                    "admission",
                    {"goal": goal, "candidate": candidate,
                     "graph": _graph_view(self.graph), "trajectory": full_trajectory,
                     "source_evidence": evidence, **context},
                )
                action = decision.get("action")
                if action == "defer":
                    self._emit(events, "admission_deferred", index=index,
                               reason=decision.get("reason", "uncertain equivalence"))
                    continue
                checked = _strings(decision.get("checked_node_ids"), "checked_node_ids")
                if set(checked) != active_ids or len(checked) != len(active_ids):
                    raise ValueError("admission must check the entire active graph")
                ids = _strings(decision.get("node_ids"), "node_ids")
                if not set(ids).issubset(active_ids):
                    raise ValueError("admission names an unavailable skill")
                reason = _string(decision.get("reason"), "admission reason")
                new_ids: list[str] = []
                if action == "reuse_node" and len(ids) == 1:
                    self._emit(events, "skill_associated", skill_id=ids[0],
                               evidence=evidence, candidate=candidate, reason=reason)
                elif action == "reuse_path" and len(ids) >= 2:
                    branches = self._path_edges(self.graph, ids, require_validated=True)
                    self._emit(events, "path_associated", path=ids,
                               edge_options=[[edge.id for edge in edges] for edges in branches],
                               evidence=evidence, candidate=candidate, reason=reason)
                    # Source association records additional provenance only. It
                    # does not count as executing a skill or validating a branch.
                elif action == "fission" and len(ids) == 1:
                    if not self.enable_fission:
                        self._emit(events, "admission_deferred", index=index,
                                   reason="fission disabled")
                        continue
                    new_ids = self._fission(goal, candidate, ids[0], events, evidence)
                elif action == "new" and not ids:
                    self.graph.add_skill(skill)
                    new_ids = [skill.id]
                    self._emit(events, "skill_created", skill_id=skill.id,
                               evidence=evidence, candidate=candidate, reason=reason)
                else:
                    raise ValueError(f"invalid admission action/target combination: {action}")
                self._virtual_edges(goal, new_ids, events)
            except Exception as error:
                self._emit(events, "candidate_rejected", index=index, reason=str(error))
        self._observe_connections(goal, trajectory, context, events)
        return events
