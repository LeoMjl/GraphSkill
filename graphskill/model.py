"""Model abstraction and versionable prompt loading, independent of any SDK."""
from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy
from importlib.resources import files
from typing import Any, Callable, Protocol
import json

PROMPT_NAMES = frozenset({
    "extract", "validate_source", "admission", "fission", "validate_fission",
    "virtual_edges", "validate_edge", "entry", "successor", "skill_action",
    "validate_skill", "react", "observed_connections", "validate_observed_connection",
})

class Model(Protocol):
    def decide(self, prompt_name: str, payload: dict) -> dict: ...

def load_prompt(name: str) -> str:
    if name not in PROMPT_NAMES:
        raise ValueError(f"Unknown prompt: {name}")
    return files("graphskill").joinpath("prompts", name + ".md").read_text(encoding="utf-8-sig")

def parse_json_object(raw: str | dict) -> dict:
    if isinstance(raw, dict):
        raw = json.dumps(raw, ensure_ascii=False, allow_nan=False)
    if not isinstance(raw, str):
        raise ValueError("Model must return text or an object")
    def reject_duplicate_pairs(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"Duplicate JSON key: {key}")
            obj[key] = value
        return obj
    def reject_constant(value):
        raise ValueError(f"Non-JSON constant: {value}")
    result = json.loads(raw, object_pairs_hook=reject_duplicate_pairs, parse_constant=reject_constant)
    if not isinstance(result, dict):
        raise ValueError("Expected a single JSON object")
    json.dumps(result, ensure_ascii=False, allow_nan=False)
    return result

class PromptModel:
    """Pass messages to a user-supplied completion function; no implicit network call.

    The completion callable receives [{"role": "system", "content": ...},
    {"role": "user", "content": ...}] and returns a single JSON object or its text.
    """
    def __init__(self, completion: Callable[[list[dict]], str | dict]):
        self.completion = completion
        self.calls: list[str] = []

    def decide(self, prompt_name: str, payload: dict) -> dict:
        prompt = load_prompt(prompt_name)
        user_content = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2)
        self.calls.append(prompt_name)
        raw = self.completion([
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_content},
        ])
        return parse_json_object(raw)

class ScriptedModel:
    """Deterministic fixture model: intended for offline contract tests only."""
    def __init__(self, responses: dict[str, list[dict | Callable[[dict], dict]]]):
        self.responses = defaultdict(deque, {k: deque(v) for k, v in responses.items()})
        self.calls: list[tuple[str, dict]] = []

    def decide(self, prompt_name: str, payload: dict) -> dict:
        if prompt_name not in PROMPT_NAMES:
            raise ValueError(f"Unknown prompt: {prompt_name}")
        self.calls.append((prompt_name, deepcopy(payload)))
        if not self.responses[prompt_name]:
            raise ValueError(f"No scripted response for {prompt_name}")
        item = self.responses[prompt_name].popleft()
        return parse_json_object(item(deepcopy(payload)) if callable(item) else item)
