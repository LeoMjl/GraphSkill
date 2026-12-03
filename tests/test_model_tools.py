import unittest
from graphskill.model import PromptModel, ScriptedModel, parse_json_object, PROMPT_NAMES, load_prompt
from graphskill.tools import ToolRegistry, ToolResult

class ModelTests(unittest.TestCase):
    def test_prompt_files(self):
        for name in PROMPT_NAMES:
            self.assertGreater(len(load_prompt(name)), 100, name)
    def test_messages_and_parse(self):
        seen = []
        def complete(messages):
            seen.extend(messages)
            return '{"skill_id": null, "bindings": {}, "reason": "none"}'
        result = PromptModel(complete).decide("entry", {"goal":"summarize"})
        self.assertIsNone(result["skill_id"])
        self.assertEqual(seen[0]["role"], "system")
        self.assertIn("summarize", seen[1]["content"])
    def test_strict_json(self):
        for raw in ('{} {}', '{"x":1,"x":2}', '{"x":NaN}', '{"x":1e999}', '[]', 'oops'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_json_object(raw)
    def test_scripted(self):
        model=ScriptedModel({"entry":[lambda p: {"skill_id":p["id"]}]})
        self.assertEqual(model.decide("entry",{"id":"skill"})["skill_id"],"skill")
        with self.assertRaises(ValueError):
            model.decide("entry",{})

class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tools=ToolRegistry()
        self.tools.register("summarize","Shorten local text",{
            "type":"object","properties":{"text":{"type":"string"}},"required":["text"],
            "additionalProperties":False}, lambda text: {"summary":text[:10]})
    def test_valid(self):
        self.assertEqual(self.tools.call("summarize",{"text":"hello"}),ToolResult({"summary":"hello"}))
    def test_bad_arguments(self):
        for args in ({},{"text":2},{"text":"hi","extra":False}):
            self.assertFalse(self.tools.call("summarize",args).ok)
    def test_unknown(self):
        self.assertFalse(self.tools.call("unknown",{}).ok)
        self.assertFalse(self.tools.call([],{}).ok)
    def test_exception(self):
        def fail():
            raise RuntimeError("local error")
        self.tools.register("fail","Test error",{"type":"object"},fail)
        self.assertFalse(self.tools.call("fail",{}).ok)

if __name__=="__main__":
    unittest.main()
