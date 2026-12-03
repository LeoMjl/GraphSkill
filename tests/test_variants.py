import unittest
from graphskill import Graph, ToolRegistry, ScriptedModel, make_engine, VARIANTS

class VariantTests(unittest.TestCase):
    def test_modes_and_independent_graphs(self):
        model, tools = ScriptedModel({}), ToolRegistry()
        arms = {mode: make_engine(mode, model, tools) for mode in VARIANTS}
        self.assertEqual(len({id(engine.graph) for engine in arms.values()}), 5)
        self.assertFalse(arms["R"].config.enable_graph)
        self.assertIsNone(arms["R"].learner)
        for mode in {"E", "EF", "EV", "EFV"}:
            engine = arms[mode]
            self.assertTrue(engine.config.enable_graph)
            self.assertEqual(engine.learner.enable_fission, "F" in mode)
            self.assertEqual(engine.learner.enable_virtual, "V" in mode)
    def test_invalid_variant(self):
        with self.assertRaises(ValueError):
            make_engine("invalid", ScriptedModel({}), ToolRegistry())

if __name__ == "__main__":
    unittest.main()
