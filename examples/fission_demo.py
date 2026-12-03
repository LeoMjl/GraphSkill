"""Offline, candidate-driven fission of a composite skill."""
import json
from graphskill import Graph, Learner, ScriptedModel, Skill, StepRecord, ToolRegistry

def main():
    graph = Graph()
    graph.add_skill(Skill(
        id="short_title_workflow", name="Short title workflow",
        description="Extract three words and title-case them",
        prerequisites=["Text is supplied"], inputs={"text":"Current text"},
        steps=["Use extract_words", "Use format_title with the extracted words"],
        outputs={"title":"Title-cased first three words"},
        completion=["A short title is observed"], tools=["extract_words", "format_title"],
    ))
    tools = ToolRegistry()
    tools.register("extract_words", "Extract first three words",
                   {"type":"object","properties":{"text":{"type":"string"}},"required":["text"]},
                   lambda text: {"summary":" ".join(text.split()[:3])})
    tools.register("format_title", "Format title",
                   {"type":"object","properties":{"summary":{"type":"string"}},"required":["summary"]},
                   lambda summary: {"title":summary.title()})
    # Execute a real local tool interaction for a new task needing only part
    # of the existing composite skill.
    result = tools.call("extract_words", {"text":"learning reusable atomic abilities"})
    trajectory = [StepRecord("step-0001","extract_words",
                             {"text":"learning reusable atomic abilities"},
                             result.observation, result.ok)]
    shared = {
        "name":"Extract first three words","description":"Extract a reusable short summary",
        "prerequisites":["Text is supplied"],"inputs":{"text":"Current text"},
        "steps":["Call extract_words"],"outputs":{"summary":"First three words"},
        "completion":["Extracted summary is observed"],"tools":["extract_words"],
    }
    remaining = {
        "name":"Format extracted title","description":"Title-case current summary",
        "prerequisites":["Summary is supplied"],"inputs":{"summary":"Current summary"},
        "steps":["Call format_title"],"outputs":{"title":"Title-cased summary"},
        "completion":["Formatted title is observed"],"tools":["format_title"],
    }
    model = ScriptedModel({
        "extract":[{"candidates":[{**shared,"source_step_ids":["step-0001"]}]}],
        "validate_source":[{"supported":True,"reason":"Observed extraction",
                            "evidence":[{"step_id":"step-0001","quote":"learning reusable atomic"}]}],
        "admission":[{"action":"fission","node_ids":["short_title_workflow"],
                      "checked_node_ids":["short_title_workflow"],
                      "reason":"The operation is contained inside the old composite skill."}],
        "fission":[{
            "fragments":[{"id":"extract_fragment",**shared},{"id":"format_fragment",**remaining}],
            "shared_id":"extract_fragment","path":["extract_fragment","format_fragment"],
            "edges":[{"source":"extract_fragment","target":"format_fragment",
                      "conditions":["Summary available and title requested"],
                      "mapping":{"summary":"output.summary"},"purpose":"Preserve original title workflow"}],
            "reason":"Separate extraction from formatting.",
        }],
        "validate_fission":[{"supported":True,"reason":"The path reconstructs the original work."}],
    })
    events = Learner(graph, model, tools.names(), enable_virtual=False).learn(
        "Extract a short summary", trajectory)
    assert not graph.skills["short_title_workflow"].active
    assert {s.id for s in graph.active_skills()} == {"extract_fragment","format_fragment"}
    assert list(graph.edges.values())[0].status == "virtual"
    print(json.dumps({
        "notice":"Offline scripted fixture; no live model benchmark",
        "retired_skill":"short_title_workflow",
        "active_fragments":[s.id for s in graph.active_skills()],
        "reconstruction_edges":[{"source":e.source,"target":e.target,"status":e.status}
                                for e in graph.edges.values()],
        "learning_events":[e["type"] for e in events],
    }, indent=2))

if __name__ == "__main__":
    main()
