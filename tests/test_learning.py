"""Deterministic unit tests with scripted model replies; no model service."""

import unittest
from copy import deepcopy

from graphskill.graph import Edge, Graph, Skill, StepRecord
from graphskill.learning import Learner, verify_quotes


def spec(name="summarize", *, tools=None, inputs=None, outputs=None):
    return {
        "name": name,
        "description": f"Perform {name} as reusable work",
        "prerequisites": [],
        "inputs": inputs if inputs is not None else {"document": "material to summarize"},
        "steps": [f"Perform {name}"],
        "outputs": outputs if outputs is not None else {"summary": "summary text"},
        "completion": [f"Observed {name} result"],
        "tools": tools if tools is not None else ["summarize"],
    }


def skill(skill_id, **kwargs):
    return Skill(id=skill_id, **spec(skill_id, **kwargs))


def candidate(**kwargs):
    return {**spec(**kwargs), "source_step_ids": ["step1"]}


TRAJECTORY = [StepRecord("step1", "summarize", {"document": "Sample"}, "Summary ready", True)]
EVIDENCE = [{"step_id": "step1", "quote": "Summary ready"}]


def validation(evidence=EVIDENCE):
    return {"supported": True, "reason": "Source observed", "evidence": evidence}


def admission(action, ids, checked):
    return {
        "action": action,
        "node_ids": ids,
        "checked_node_ids": checked,
        "reason": "Scripted semantic review",
    }


def model_for(candidates, validate, decide, **other):
    return ScriptedModel({
        "extract": [{"candidates": candidates}],
        "validate_source": [validate],
        "admission": [decide],
        **other,
    })


class ScriptedModel:
    def __init__(self, replies):
        self.replies = deepcopy(replies)
        self.calls = []

    def decide(self, prompt_name, payload):
        self.calls.append((prompt_name, deepcopy(payload)))
        if not self.replies.get(prompt_name):
            raise AssertionError(f"unexpected call: {prompt_name}")
        return self.replies[prompt_name].pop(0)


def event_types(events):
    return [event["type"] for event in events]


class LearningTests(unittest.TestCase):
    def test_create_from_actual_noncontiguous_steps_and_virtual_edges(self):
        graph = Graph()
        graph.add_skill(skill("report"))
        trace = [
            *TRAJECTORY,
            StepRecord("step2", "summarize", {}, "Irrelevant interim action", False),
            StepRecord("step3", "summarize", {}, {"result": "ready"}, True),
        ]
        cand = {**candidate(), "source_step_ids": ["step1", "step3"]}
        edge = {
            "source": "skill_000002",
            "target": "report",
            "conditions": ["summary available"],
            "mapping": {"document": "output.summary"},
            "purpose": "prepare source material",
        }
        bad = {**edge, "mapping": {"document": "historical id"}}
        model = model_for(
            [cand], validation(), admission("new", [], ["report"]),
            virtual_edges=[{"edges": [edge, edge, bad]}],
            observed_connections=[{"connections": []}],
        )
        events = Learner(graph, model, {"summarize"}).learn("report task", trace)
        self.assertIn("skill_created", event_types(events))
        self.assertIn("virtual_edge_created", event_types(events))
        self.assertIn("virtual_edge_duplicate", event_types(events))
        self.assertIn("virtual_edge_rejected", event_types(events))
        self.assertEqual(len(graph.skills), 2)
        self.assertEqual(len(graph.edges), 1)
        self.assertEqual(next(iter(graph.edges.values())).status, "virtual")
        source_call = model.calls[1][1]
        self.assertEqual([step["id"] for step in source_call["trajectory"]], ["step1", "step3"])
        self.assertEqual(len(source_call["full_trajectory"]), 3)
        self.assertEqual(source_call["trajectory"][1]["observation_text"], '{"result": "ready"}')
        graph.validate()

    def test_fabricated_quote_rejected_before_admission(self):
        graph = Graph()
        model = model_for(
            [candidate()], validation([{"step_id": "step1", "quote": "not observed"}]),
            admission("new", [], []),
        )
        events = Learner(graph, model, {"summarize"}).learn("task", TRAJECTORY)
        self.assertEqual(event_types(events), ["candidate_rejected"])
        self.assertNotIn("admission", [name for name, _ in model.calls])
        self.assertEqual(graph.skills, {})

    def test_source_rejects_nonexistent_step_and_unobserved_tool(self):
        graph = Graph()
        model = ScriptedModel({"extract": [{"candidates": [
            {**candidate(), "source_step_ids": ["invented"]},
            candidate(tools=["report"]),
        ]}]})
        events = Learner(graph, model, {"summarize", "report"}).learn("task", TRAJECTORY)
        self.assertEqual(event_types(events), ["candidate_rejected", "candidate_rejected"])
        self.assertFalse(graph.skills)

    def test_failed_observation_cannot_prove_local_completion(self):
        graph = Graph()
        model = model_for([candidate()], validation(), admission("new", [], []))
        failed_trace = [StepRecord("step1", "summarize", {}, "Summary ready", False)]
        events = Learner(graph, model, {"summarize"}).learn("task", failed_trace)
        self.assertIn("candidate_rejected", event_types(events))
        self.assertFalse(graph.skills)

    def test_incomplete_graph_check_cannot_create_skill(self):
        graph = Graph()
        graph.add_skill(skill("existing"))
        model = model_for([candidate()], validation(), admission("new", [], []))
        events = Learner(graph, model, {"summarize"}).learn("task", TRAJECTORY)
        self.assertIn("candidate_rejected", event_types(events))
        self.assertEqual(list(graph.skills), ["existing"])
        self.assertEqual(set(model.calls[-1][1]["graph"]["skills"]), {"existing"})

    def test_reuse_node_is_association_only(self):
        graph = Graph()
        graph.add_skill(skill("existing"))
        model = model_for([candidate()], validation(), admission("reuse_node", ["existing"], ["existing"]))
        events = Learner(graph, model, {"summarize"}).learn("task", TRAJECTORY)
        self.assertIn("skill_associated", event_types(events))
        self.assertEqual(len(graph.skills), 1)
        self.assertFalse(graph.edges)
        self.assertEqual(len(model.calls), 3)

    def test_reuse_path_requires_validated_connections(self):
        graph = Graph()
        graph.add_skill(skill("a"))
        graph.add_skill(skill("b"))
        graph.add_edge(Edge("ab", "a", "b", [], {"document": "output.summary"}, "provide text"))
        replies = lambda: model_for(
            [candidate()], validation(), admission("reuse_path", ["a", "b"], ["a", "b"])
        )
        rejected = Learner(graph, replies(), {"summarize"}).learn("task", TRAJECTORY)
        self.assertIn("candidate_rejected", event_types(rejected))
        self.assertEqual(graph.edges["ab"].status, "virtual")
        graph.record_edge("ab", "supported", {
            "checks": {"preconditions": True, "bindings": True, "outcome": True},
            "evidence": EVIDENCE,
        })
        associated = Learner(graph, replies(), {"summarize"}).learn("task", TRAJECTORY)
        self.assertIn("path_associated", event_types(associated))
        self.assertEqual(len(graph.edges["ab"].evidence), 1)

    @staticmethod
    def fission_graph():
        graph = Graph()
        graph.add_skill(skill("before"))
        graph.add_skill(skill("old"))
        graph.add_skill(skill("after"))
        graph.add_edge(Edge("before_old", "before", "old", ["input ready"],
                            {"document": "output.summary"}, "prepare document"))
        graph.add_edge(Edge("old_after", "old", "after", ["summary ready"],
                            {"document": "output.summary"}, "use summary"))
        return graph

    @staticmethod
    def fission_proposal():
        return {
            "fragments": [
                {"id": "shared", **spec("shared fragment")},
                {"id": "remaining", **spec("remaining fragment")},
            ],
            "path": ["shared", "remaining"],
            "shared_id": "shared",
            "edges": [
                {
                    "source": "shared", "target": "remaining",
                    "conditions": ["summary ready"], "mapping": {"document": "output.summary"},
                    "purpose": "continue the reconstructed flow",
                },
                {
                    "source": "before", "target": "shared",
                    "conditions": ["input ready"], "mapping": {"document": "output.summary"},
                    "purpose": "enter reconstructed flow", "replaces_edge_ids": ["before_old"],
                },
                {
                    "source": "remaining", "target": "after",
                    "conditions": ["summary ready"], "mapping": {"document": "output.summary"},
                    "purpose": "continue to original successor", "replaces_edge_ids": ["old_after"],
                },
            ],
            "reason": "Expose an internal capability",
        }

    def fission_model(self, proposal, supported=True):
        return model_for(
            [candidate()], validation(), admission("fission", ["old"], ["before", "old", "after"]),
            fission=[proposal], validate_fission=[{"supported": supported, "reason": "Review"}],
        )

    def test_fission_atomic_replacement_and_no_inherited_evidence(self):
        graph = self.fission_graph()
        graph.record_edge("before_old", "supported", {
            "checks": {"preconditions": True, "bindings": True, "outcome": True},
            "evidence": EVIDENCE,
        })
        model = self.fission_model(self.fission_proposal())
        learner = Learner(graph, model, {"summarize"}, enable_virtual=False)
        events = learner.learn("task", TRAJECTORY)
        self.assertIs(learner.graph, graph)
        self.assertIn("skill_fission", event_types(events))
        self.assertFalse(graph.skills["old"].active)
        self.assertEqual(graph.edges["before_old"].status, "retired")
        self.assertEqual(graph.edges["old_after"].status, "retired")
        self.assertEqual(len(graph.edges["before_old"].evidence), 1)
        fresh = [e for e in graph.edges.values() if e.status != "retired"]
        self.assertEqual(len(fresh), 3)
        self.assertTrue(all(e.status == "virtual" and not e.evidence for e in fresh))
        self.assertNotIn("virtual_edges", [name for name, _ in model.calls])
        graph.validate()

    def test_fission_cannot_lose_incident_path(self):
        graph = self.fission_graph()
        proposal = self.fission_proposal()
        proposal["edges"].pop()
        model = self.fission_model(proposal)
        events = Learner(graph, model, {"summarize"}, enable_virtual=False).learn("task", TRAJECTORY)
        self.assertIn("candidate_rejected", event_types(events))
        self.assertTrue(graph.skills["old"].active)
        self.assertNotIn("shared", graph.skills)
        self.assertEqual(len(graph.edges), 2)
        self.assertNotIn("validate_fission", [name for name, _ in model.calls])

    def test_fission_review_failure_rolls_back(self):
        graph = self.fission_graph()
        original_skills = dict(graph.skills)
        original_edges = dict(graph.edges)
        events = Learner(
            graph, self.fission_model(self.fission_proposal(), supported=False),
            {"summarize"}, enable_virtual=False,
        ).learn("task", TRAJECTORY)
        self.assertIn("candidate_rejected", event_types(events))
        self.assertEqual(graph.skills, original_skills)
        self.assertEqual(graph.edges, original_edges)

    def test_fission_disabled_does_not_add_duplicate(self):
        graph = self.fission_graph()
        model = self.fission_model(self.fission_proposal())
        events = Learner(graph, model, {"summarize"}, enable_fission=False).learn("task", TRAJECTORY)
        self.assertIn("admission_deferred", event_types(events))
        self.assertEqual(len(graph.skills), 3)
        self.assertEqual(len(model.calls), 3)

    def test_verify_quotes_structured_observation(self):
        trace = [StepRecord("s", "summarize", {}, {"result": ["first", "second"]}, True)]
        accepted = verify_quotes([{"step_id": "s", "quote": '"result": ["first", "second"]'}], trace)
        self.assertEqual(accepted[0]["step_id"], "s")
        with self.assertRaises(ValueError):
            verify_quotes([{"step_id": "unrelated", "quote": "first"}], trace)

    @staticmethod
    def observed_graph():
        graph = Graph()
        graph.add_skill(skill("summary", tools=["summarize"]))
        graph.add_skill(skill("report", tools=["report"],
                              inputs={"material": "supporting material"},
                              outputs={"report_text": "report body"}))
        return graph

    @staticmethod
    def observed_trace():
        return [
            StepRecord("s1", "summarize", {"document": "Sample"}, {"summary": "facts"}, True),
            StepRecord("s2", "report", {"material": "facts"}, {"report_text": "Report: facts"}, True),
        ]

    @staticmethod
    def connection_proposal():
        return {
            "source": "summary", "target": "report",
            "conditions": ["summary available"], "mapping": {"material": "output.summary"},
            "purpose": "use summary in report",
            "source_step_ids": ["s1"], "target_step_ids": ["s2"],
            "source_outputs": {"summary": "facts"},
            "target_bindings": {"material": "facts"},
            "transition_state": {},
            "target_outputs": {"report_text": "Report: facts"},
        }

    @staticmethod
    def observed_review():
        return {
            "supported": True,
            "checks": {"preconditions": True, "bindings": True, "outcome": True},
            "evidence": [
                {"step_id": "s1", "quote": '"summary": "facts"'},
                {"step_id": "s2", "quote": '"report_text": "Report: facts"'},
            ],
            "reason": "Both local outputs and matching material observed",
        }

    def observed_model(self, proposal=None, review=None):
        return ScriptedModel({
            "extract": [{"candidates": []}],
            "observed_connections": [{"connections": [
                self.connection_proposal() if proposal is None else proposal
            ]}],
            "validate_observed_connection": [
                self.observed_review() if review is None else review
            ],
        })

    def test_actual_connections_in_extraction_only_mode(self):
        graph = self.observed_graph()
        model = self.observed_model()
        learner = Learner(graph, model, {"summarize", "report"},
                          enable_fission=False, enable_virtual=False)
        events = learner.learn("task", self.observed_trace(), run_id="observed-run")
        self.assertEqual(event_types(events), ["observed_connection_supported"])
        edge = next(iter(graph.edges.values()))
        self.assertEqual(edge.status, "validated")
        self.assertEqual(edge.evidence[0]["run_id"], "observed-run")
        self.assertEqual(edge.evidence[0]["source"], "observed_trajectory")
        self.assertEqual(len(graph.skills), 2)
        self.assertEqual(len(graph.edges), 1)
        self.assertNotIn("virtual_edges", [name for name, _ in model.calls])
        graph.validate()

    def test_observed_connection_updates_existing_virtual_and_deduplicates_run(self):
        graph = self.observed_graph()
        proposal = self.connection_proposal()
        graph.add_edge(Edge("prior", proposal["source"], proposal["target"],
                            proposal["conditions"], proposal["mapping"], proposal["purpose"]))
        learner = Learner(graph, self.observed_model(), {"summarize", "report"})
        learner.learn("task", self.observed_trace(), run_id="same-run")
        self.assertEqual(graph.edges["prior"].status, "validated")
        self.assertEqual(len(graph.edges), 1)
        learner.model = self.observed_model()
        events = learner.learn("task", self.observed_trace(), run_id="same-run")
        self.assertEqual(event_types(events), ["observed_connection_duplicate"])
        self.assertEqual(len(graph.edges["prior"].evidence), 1)
        self.assertNotIn("validate_observed_connection", [name for name, _ in learner.model.calls])

    def test_observed_connection_rejects_bad_chronology_or_binding(self):
        graph = self.observed_graph()
        wrong_order = {**self.connection_proposal(), "source_step_ids": ["s2"]}
        wrong_value = {**self.connection_proposal(), "target_bindings": {"material": "other"}}
        for proposal in (wrong_order, wrong_value):
            with self.subTest(proposal=proposal):
                model = self.observed_model(proposal=proposal)
                events = Learner(graph, model, {"summarize", "report"}).learn("task", self.observed_trace())
                self.assertEqual(event_types(events), ["observed_connection_rejected"])
                self.assertNotIn("validate_observed_connection", [name for name, _ in model.calls])
                self.assertFalse(graph.edges)

    def test_observed_connection_requires_evidence_from_both_blocks(self):
        graph = self.observed_graph()
        review = self.observed_review()
        review["evidence"] = review["evidence"][:1]
        events = Learner(graph, self.observed_model(review=review), {"summarize", "report"}).learn(
            "task", self.observed_trace()
        )
        self.assertEqual(event_types(events), ["observed_connection_rejected"])
        self.assertFalse(graph.edges)

    def test_observed_connection_false_check_never_promotes(self):
        graph = self.observed_graph()
        proposal = self.connection_proposal()
        graph.add_edge(Edge("prior", proposal["source"], proposal["target"],
                            proposal["conditions"], proposal["mapping"], proposal["purpose"]))
        review = self.observed_review()
        review["checks"]["outcome"] = False
        events = Learner(graph, self.observed_model(review=review), {"summarize", "report"}).learn(
            "task", self.observed_trace()
        )
        self.assertEqual(event_types(events), ["observed_connection_rejected"])
        self.assertEqual(graph.edges["prior"].status, "virtual")
        self.assertFalse(graph.edges["prior"].evidence)


if __name__ == "__main__":
    unittest.main()
