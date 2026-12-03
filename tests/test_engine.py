"""Offline execution contract tests; no external models or tool services."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from graphskill.engine import Engine, RunConfig
from graphskill.graph import Edge, Graph, Skill
from graphskill.tools import ToolRegistry, ToolResult


class QueueModel:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def decide(self, prompt_name, payload):
        self.calls.append((prompt_name, payload))
        if not self.script:
            raise AssertionError(f"unexpected prompt {prompt_name}")
        expected, decision = self.script.pop(0)
        if prompt_name != expected:
            raise AssertionError(f"expected {expected}; got {prompt_name}")
        return decision(payload) if callable(decision) else decision


def excerpt(number, quote):
    return {"step_id": f"step-{number:04d}", "quote": quote}


def complete(outputs, number, quote):
    return {"action": "complete", "outputs": outputs, "evidence": [excerpt(number, quote)], "reason": "observed"}


def confirm(number, quote):
    return {"supported": True, "reason": "observed", "evidence": [excerpt(number, quote)]}


def fixture(*, fail_detail=False):
    graph = Graph()
    graph.add_skill(Skill("lookup", "Lookup", "Find entry by topic", [], {"topic": "Topic"},
                          ["Find an available identifier"], {"item": "Identifier"},
                          ["An identifier is available"], ["search"]))
    graph.add_skill(Skill("review", "Review", "Read item details", [], {"item": "Identifier"},
                          ["Read the details"], {"summary": "Summary"},
                          ["Details returned"], ["detail"]))
    graph.add_edge(Edge("e1", "lookup", "review", ["Identifier can be read"], {"item": "output.item"}, "Read details"))
    tools = ToolRegistry()
    tools.register("search", "Find an item", {"type": "object", "properties": {"topic": {"type": "string"}},
                                            "required": ["topic"]}, lambda topic: {"item": "a"})
    tools.register("detail", "Read item", {"type": "object", "properties": {"item": {"type": "string"}},
                                         "required": ["item"]}, lambda item: ToolResult({"error": "missing"}, False)
                                         if fail_detail else {"summary": "alpha"})
    return graph, tools


def first_skill():
    return [
        ("entry", {"skill_id": "lookup", "bindings": {"topic": "a"}, "reason": "known topic"}),
        ("skill_action", {"action": "tool", "tool": "search", "arguments": {"topic": "a"}}),
        ("skill_action", complete({"item": "a"}, 1, '"item": "a"')),
        ("validate_skill", confirm(1, '"item": "a"')),
    ]


def second_skill():
    return [
        ("successor", {"edge_id": "e1", "bindings": {"item": "a"}}),
        ("skill_action", {"action": "tool", "tool": "detail", "arguments": {"item": "a"}}),
        ("skill_action", complete({"summary": "alpha"}, 2, '"summary": "alpha"')),
        ("validate_skill", confirm(2, '"summary": "alpha"')),
    ]


class EngineTests(unittest.TestCase):
    def test_virtual_edge_only_validated_by_actual_source_and_target(self):
        graph, tools = fixture()
        reviews = {"verdict": "supported", "checks": {"preconditions": True, "bindings": True, "outcome": True},
                   "evidence": [excerpt(1, '"item": "a"'), excerpt(2, '"summary": "alpha"')], "reason": "matching result"}
        script = first_skill() + second_skill() + [("validate_edge", reviews), ("react", {"action": "finish", "answer": "alpha"})]
        model = QueueModel(script)
        with TemporaryDirectory() as temporary:
            checkpoint = Path(temporary) / "graph.json"
            engine = Engine(graph, model, tools, checkpoint=checkpoint,
                            run_logs_dir=Path(temporary) / "runs",
                            evaluator=lambda goal, answer, state, trajectory: answer == "alpha")
            result = engine.run("Read details for topic a", {"topic": "a"})
            self.assertEqual(result.status, "verified")
            self.assertEqual(result.answer, "alpha")
            self.assertEqual(graph.edges["e1"].status, "validated")
            self.assertEqual(Graph.load(checkpoint).edges["e1"].status, "validated")
            self.assertEqual(graph.edges["e1"].evidence[-1]["run_id"], result.run_id)
            trace = json.loads((Path(temporary) / "runs" / f"{result.run_id}.json").read_text(encoding="utf-8"))
            self.assertEqual(trace["run_id"], result.run_id)
            self.assertEqual(trace["trajectory"][1]["observation"], {"summary": "alpha"})
        self.assertEqual(result.model_calls, 10)
        self.assertEqual(result.tool_calls, 2)
        self.assertTrue(all(invocation.completed for invocation in result.skill_invocations))
        self.assertEqual(result.state["summary"], "alpha")
        self.assertFalse(model.script)
        edge_payload = next(payload for name, payload in model.calls if name == "validate_edge")
        self.assertEqual(edge_payload["trajectory"][0]["observation_text"], '{"item": "a"}')
        self.assertEqual(edge_payload["source_step_ids"], ["step-0001"])

    def test_no_jump_or_wrong_binding_and_no_reentry_without_state_progress(self):
        graph, tools = fixture()
        model = QueueModel(first_skill() + [
            ("successor", {"edge_id": "e1", "bindings": {"item": "wrong"}}),
            ("react", {"action": "tool", "tool": "search", "arguments": {"topic": "a"}}),
            ("react", {"action": "finish", "answer": "not verified"}),
        ])
        result = Engine(graph, model, tools).run("Read details", {"topic": "a"})
        self.assertEqual(result.status, "unverified")
        self.assertEqual([record.tool for record in result.trajectory], ["search", "search"])
        self.assertEqual(graph.edges["e1"].status, "virtual")
        self.assertEqual(len(result.skill_invocations), 1)
        self.assertTrue(any(event["event"] == "successor_rejected" for event in result.events))
        self.assertEqual(sum(name == "entry" for name, _ in model.calls), 1)
        self.assertFalse(model.script)

    def test_nonexistent_edge_cannot_be_invented(self):
        graph, tools = fixture()
        model = QueueModel(first_skill() + [
            ("successor", {"edge_id": "fabricated-edge", "bindings": {"item": "a"}}),
            ("react", {"action": "finish", "answer": "partial"}),
        ])
        result = Engine(graph, model, tools).run("Read details")
        self.assertEqual(len(result.trajectory), 1)
        self.assertEqual(set(graph.edges), {"e1"})

    def test_completion_without_observation_is_not_skill_success(self):
        graph, tools = fixture()
        model = QueueModel([
            ("entry", {"skill_id": "lookup", "bindings": {"topic": "a"}}),
            ("skill_action", complete({"item": "a"}, 1, '"item": "a"')),
            ("react", {"action": "finish", "answer": "unsupported"}),
        ])
        result = Engine(graph, model, tools).run("Lookup")
        self.assertFalse(result.skill_invocations[0].completed)
        self.assertEqual(result.tool_calls, 0)
        self.assertEqual(result.status, "unverified")
        self.assertTrue(any(event["event"] == "finish_after_graph_failure" for event in result.events))

    def test_fabricated_edge_quote_does_not_promote_virtual_edge(self):
        graph, tools = fixture()
        model = QueueModel(first_skill() + second_skill() + [
            ("validate_edge", {"verdict": "supported", "checks": {"preconditions": True, "bindings": True, "outcome": True},
                               "evidence": [excerpt(1, '"item": "a"'), excerpt(2, "fabricated")]}),
            ("react", {"action": "finish", "answer": "alpha"}),
        ])
        result = Engine(graph, model, tools).run("Read details")
        self.assertEqual(result.status, "unverified")
        self.assertEqual(graph.edges["e1"].status, "virtual")
        self.assertEqual(graph.edges["e1"].evidence[-1]["verdict"], "unknown")
        self.assertTrue(all(value is None for value in graph.edges["e1"].evidence[-1]["checks"].values()))

    def test_actual_skill_failure_records_counterexample_and_requires_conventional_reentry(self):
        graph, tools = fixture(fail_detail=True)
        model = QueueModel(first_skill() + [
            ("successor", {"edge_id": "e1", "bindings": {"item": "a"}}),
            ("skill_action", {"action": "tool", "tool": "detail", "arguments": {"item": "a"}}),
            ("skill_action", {"action": "fail", "reason": "item missing"}),
            ("validate_edge", {"verdict": "failed", "checks": {"preconditions": True, "bindings": True, "outcome": False},
                               "evidence": [excerpt(2, '"error": "missing"')]}),
            ("react", {"action": "tool", "tool": "search", "arguments": {"topic": "a"}}),
            ("entry", {"skill_id": None, "bindings": {}}),
            ("react", {"action": "fail", "reason": "cannot recover"}),
        ])
        result = Engine(graph, model, tools).run("Read details")
        self.assertEqual(result.status, "failed")
        self.assertEqual(graph.edges["e1"].evidence[-1]["verdict"], "failed")
        self.assertFalse(result.skill_invocations[-1].completed)
        self.assertEqual([record.tool for record in result.trajectory], ["search", "detail", "search"])
        self.assertFalse(model.script)

    def test_malformed_skill_action_cannot_execute_unregistered_tool(self):
        graph, tools = fixture()
        model = QueueModel([
            ("entry", {"skill_id": "lookup", "bindings": {"topic": "a"}}),
            ("skill_action", {"action": "tool", "tool": "detail", "arguments": {"item": "a"}}),
            ("react", {"action": "fail", "reason": "cannot recover"}),
        ])
        result = Engine(graph, model, tools).run("Lookup")
        self.assertEqual(result.tool_calls, 0)
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.skill_invocations[0].completed)

    def test_model_budget_includes_learning_even_if_learner_catches_exception(self):
        graph = Graph()
        _, tools = fixture()
        model = QueueModel([
            ("react", {"action": "tool", "tool": "search", "arguments": {"topic": "a"}}),
            ("react", {"action": "finish", "answer": "a"}),
        ])

        class Learning:
            def __init__(self):
                self.model, self.graph = model, graph

            def learn(self, goal, trajectory, **context):
                try:
                    self.model.decide("extract", {})
                except Exception:
                    pass
                return []

        learner = Learning()
        result = Engine(graph, model, tools, learner=learner, config=RunConfig(max_model_calls=2)).run("Lookup")
        self.assertIs(learner.model, model)
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(result.model_calls, 2)
        self.assertTrue(any(event["event"] == "learning_budget_exhausted" for event in result.events))

    def test_in_task_learning_after_conventional_action_before_entry_not_duplicated(self):
        graph = Graph()
        initial_graph, tools = fixture()
        model = QueueModel([
            ("react", {"action": "tool", "tool": "search", "arguments": {"topic": "a"}}),
            ("extract", {"candidates": []}),
            ("entry", {"skill_id": "review", "bindings": {"item": "a"}}),
            ("skill_action", {"action": "tool", "tool": "detail", "arguments": {"item": "a"}}),
            ("skill_action", complete({"summary": "alpha"}, 2, '"summary": "alpha"')),
            ("validate_skill", confirm(2, '"summary": "alpha"')),
            ("react", {"action": "finish", "answer": "alpha"}),
            ("extract", {"candidates": []}),
        ])

        class Learning:
            def __init__(self):
                self.model, self.graph = model, graph
                self.contexts = []

            def learn(self, goal, trajectory, **context):
                self.contexts.append((len(trajectory), context))
                self.model.decide("extract", {})
                if "review" not in self.graph.skills:
                    self.graph.add_skill(initial_graph.skills["review"])
                return []

        learner = Learning()
        config = RunConfig(learn_during_task=True, learning_interval=1)
        # No new public state value emerges from the search, yet the new graph
        # topology justifies one explicit re-entry after the actual tool action.
        initial_state = {"initial": "fact", "last_observation": {"item": "a"}}
        result = Engine(graph, model, tools, learner=learner, config=config).run("Review item", initial_state)
        self.assertEqual([count for count, _ in learner.contexts], [1, 2])
        self.assertTrue(all(context["run_id"] == result.run_id for _, context in learner.contexts))
        self.assertTrue(all(context["initial_state"] == initial_state for _, context in learner.contexts))
        self.assertTrue(result.skill_invocations[0].completed)
        self.assertEqual(result.status, "unverified")
        self.assertEqual(result.model_calls, 8)
        self.assertFalse(model.script)

    def test_baseline_disables_graph_and_learning_even_with_nonempty_graph(self):
        graph, tools = fixture()
        model = QueueModel([("react", {"action": "finish", "answer": "x"})])
        result = Engine(graph, model, tools, config=RunConfig(enable_graph=False)).run("Simple question")
        self.assertEqual([name for name, _ in model.calls], ["react"])
        self.assertEqual(result.status, "unverified")


if __name__ == "__main__":
    unittest.main()
