"""Tests for structural graph invariants and evidence lifecycle."""
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from graphskill.graph import Edge, Graph, Skill, StepRecord


def skill(identifier, *, inputs=None, outputs=None):
    return Skill(
        id=identifier, name=identifier, description="An abstract capability",
        prerequisites=[], inputs=inputs or {}, steps=["perform named work"],
        outputs=outputs or {}, completion=["named work observable"], tools=["example"],
    )


def edge(identifier="link", *, mapping=None):
    return Edge(identifier, "a", "b", ["matching artifact type"],
                mapping if mapping is not None else {"document": "output.artifact"}, "reuse artifact")


def review(verdict, *, condition_key="documents"):
    return {
        "checks": {"preconditions": True, "bindings": True, "outcome": verdict == "supported"},
        "evidence": [{"step_id": "s1", "quote": "observed result"}],
        "condition_key": condition_key,
    }


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.graph = Graph()
        self.graph.add_skill(skill("a", outputs={"artifact": "an artifact"}))
        self.graph.add_skill(skill("b", inputs={"document": "an artifact", "style": "presentation style"}))
        self.graph.add_edge(edge())

    def test_step_record_is_serializable_and_input_copied(self):
        observation = {"content": "text"}
        argument = {"id": "test"}
        record = StepRecord("s1", "read_example", argument, observation, True)
        argument["id"] = "changed"
        observation["content"] = "changed"
        self.assertEqual(asdict(record)["observation"]["content"], "text")
        self.assertEqual(record.arguments["id"], "test")

    def test_outgoing_partial_mapping_and_distinct_hypotheses(self):
        self.graph.add_edge(edge("alternate", mapping={"style": "state.requested_style"}))
        self.assertEqual([e.id for e in self.graph.outgoing("a")], ["link", "alternate"])
        self.assertEqual(self.graph.outgoing("b"), [])

    def test_bad_mapping_or_endpoint_rejected(self):
        for binding in [{"unknown": "output.artifact"}, {"document": "output.unknown"},
                        {"document": "historic-123"}, {"style": "state."}]:
            with self.subTest(binding=binding), self.assertRaises(ValueError):
                self.graph.add_edge(edge("invalid", mapping=binding))
        with self.assertRaises(ValueError):
            self.graph.add_edge(Edge("nope", "a", "missing", [], {}, "test"))
        self.assertEqual(set(self.graph.edges), {"link"})

    def test_support_requires_complete_checks_and_real_excerpt_shape(self):
        with self.assertRaises(ValueError):
            self.graph.record_edge("link", "supported", {"checks": {"outcome": True}})
        with self.assertRaises(ValueError):
            self.graph.record_edge("link", "supported", {
                "checks": {"preconditions": True, "bindings": True, "outcome": True},
                "evidence": [{"step_id": "s1", "quote": ""}],
            })
        with self.assertRaises(ValueError):
            self.graph.record_edge("link", "failed", review("supported"))
        self.assertEqual(self.graph.edges["link"].status, "virtual")
        self.assertEqual(self.graph.edges["link"].evidence, [])
        updated = self.graph.record_edge("link", "supported", review("supported"))
        self.assertEqual(updated.status, "validated")
        self.assertEqual(updated.evidence[0]["verdict"], "supported")

    def test_unknown_cannot_validate(self):
        self.graph.record_edge("link", "unknown", {"checks": {"outcome": None}})
        self.assertEqual(self.graph.edges["link"].status, "virtual")
        self.assertEqual(self.graph.edges["link"].evidence[0]["verdict"], "unknown")

    def test_suspend_and_explicit_review(self):
        for key in ["A", "A", "B", "B"]:
            result = self.graph.record_edge("link", "failed", review("failed", condition_key=key))
            self.assertEqual(result.status, "virtual")
        result = self.graph.record_edge("link", "failed", review("failed", condition_key="B"))
        self.assertEqual(result.status, "suspended")
        self.assertEqual(self.graph.outgoing("a"), [])
        self.graph.record_edge("link", "unknown", {})
        self.assertEqual(self.graph.edges["link"].status, "suspended")
        self.graph.record_edge("link", "supported", review("supported"))
        self.assertEqual(self.graph.edges["link"].status, "validated")
        self.assertEqual(len(self.graph.outgoing("a")), 1)

    def test_retirement_keeps_history_and_blocks_active_references(self):
        self.graph.record_edge("link", "supported", review("supported"))
        self.graph.retire_skill("b", "fission")
        self.assertFalse(self.graph.skills["b"].active)
        self.assertEqual(self.graph.edges["link"].status, "retired")
        self.assertEqual(len(self.graph.edges["link"].evidence), 1)
        self.assertEqual([s.id for s in self.graph.active_skills()], ["a"])
        self.assertEqual(self.graph.outgoing("a"), [])
        with self.assertRaises(ValueError):
            self.graph.add_edge(edge("new"))
        with self.assertRaises(ValueError):
            self.graph.record_edge("link", "supported", review("supported"))
        self.graph.validate()

    def test_duplicates_and_forged_status_without_support(self):
        with self.assertRaises(ValueError):
            self.graph.add_skill(skill("a"))
        with self.assertRaises(ValueError):
            self.graph.add_edge(edge())
        with self.assertRaises(ValueError):
            Edge("x", "a", "b", [], {}, "reuse", status="validated")
        with self.assertRaises(ValueError):
            Edge("x", "a", "b", [], {}, "reuse", status="invalid")

    def test_json_roundtrip_and_atomic_save(self):
        self.graph.record_edge("link", "supported", review("supported"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.graph.save(path)
            loaded = Graph.load(path)
            self.assertEqual(self.graph.to_dict(), loaded.to_dict())
            loaded.retire_skill("b")
            loaded.save(path)
            self.assertEqual(Graph.load(path).to_dict(), loaded.to_dict())
            self.assertEqual([p.name for p in path.parent.iterdir()], ["state.json"])

    def test_clone_independent_and_bad_checkpoint_rejected(self):
        clone = self.graph.clone()
        clone.retire_skill("b")
        self.assertTrue(self.graph.skills["b"].active)
        serialized = self.graph.to_dict()
        serialized["edges"]["link"]["target"] = "missing"
        with self.assertRaises(ValueError):
            Graph.from_dict(serialized)


if __name__ == "__main__":
    unittest.main()
