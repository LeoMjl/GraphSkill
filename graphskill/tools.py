"""Explicit, in-process tool registry; no implicit execution or discovery."""
from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
from typing import Any, Callable
import json

@dataclass(frozen=True)
class ToolResult:
    observation: Any
    ok: bool = True

def _check_schema(schema: dict) -> None:
    if not isinstance(schema, dict):
        raise ValueError("Schema must be an object")
    supported = {"type", "properties", "required", "additionalProperties",
                 "enum", "items", "description", "title", "default"}
    if schema.keys() - supported:
        raise ValueError(f"Unsupported schema keywords: {sorted(schema.keys() - supported)}")
    if schema.get("type") not in {None, "object", "array", "string", "number",
                                  "integer", "boolean", "null"}:
        raise ValueError("Unsupported schema type")
    props = schema.get("properties", {})
    if not isinstance(props, dict):
        raise ValueError("properties must be an object")
    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(key, str) for key in required):
        raise ValueError("required must contain property names")
    if set(required) - props.keys():
        raise ValueError("required includes an undeclared property")
    if type(schema.get("additionalProperties", False)) is not bool:
        raise ValueError("additionalProperties must be boolean")
    if "enum" in schema and not isinstance(schema["enum"], list):
        raise ValueError("enum must be a list")
    for sub_schema in props.values():
        _check_schema(sub_schema)
    if "items" in schema:
        _check_schema(schema["items"])

def _validate(value: Any, schema: dict, path: str = "arguments") -> None:
    expected = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "number": (int, float),
             "integer": int, "boolean": bool, "null": type(None)}
    if expected is not None:
        if expected not in types:
            raise ValueError(f"{path}: unsupported schema type {expected}")
        if not isinstance(value, types[expected]) or (
            expected in ("number", "integer") and isinstance(value, bool)
        ):
            raise ValueError(f"{path}: expected {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path}: value outside enum")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        missing = set(schema.get("required", [])) - value.keys()
        if missing:
            raise ValueError(f"{path}: missing {sorted(missing)}")
        if schema.get("additionalProperties", False) is False:
            extra = value.keys() - props.keys()
            if extra:
                raise ValueError(f"{path}: unknown fields {sorted(extra)}")
        for key, val in value.items():
            if key in props:
                _validate(val, props[key], f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            _validate(item, schema["items"], f"{path}[{i}]")

class ToolRegistry:
    """Only explicitly registered application handlers are callable."""
    def __init__(self):
        self._tools: dict[str, tuple[dict, Callable[..., Any]]] = {}

    def register(self, name: str, description: str, parameters: dict,
                 handler: Callable[..., Any]) -> None:
        if not isinstance(name, str) or not name.strip() or name in self._tools or not callable(handler):
            raise ValueError(f"Invalid or duplicate tool: {name}")
        if not isinstance(description, str) or not description.strip():
            raise ValueError("A tool requires a nonempty description")
        _check_schema(parameters)
        if parameters.get("type") != "object":
            raise ValueError("Tool arguments require an object schema")
        spec = dict(name=name, description=description, parameters=deepcopy(parameters))
        json.dumps(spec, ensure_ascii=False, allow_nan=False)
        self._tools[name] = (spec, handler)

    def specs(self) -> list[dict]:
        return [deepcopy(spec) for spec, _ in self._tools.values()]

    def names(self) -> set[str]:
        return set(self._tools)

    def call(self, name: str, arguments: dict) -> ToolResult:
        if not isinstance(name, str) or name not in self._tools:
            return ToolResult({"error": "Unregistered tool"}, False)
        spec, handler = self._tools[name]
        try:
            if not isinstance(arguments, dict):
                raise ValueError("Arguments must be an object")
            json.dumps(arguments, allow_nan=False)
            _validate(arguments, spec["parameters"])
            result = handler(**deepcopy(arguments))
            if not isinstance(result, ToolResult):
                result = ToolResult(result)
            json.dumps(result.observation, ensure_ascii=False, allow_nan=False)
            if not isinstance(result.ok, bool):
                raise ValueError("ToolResult.ok must be boolean")
            return ToolResult(deepcopy(result.observation), result.ok)
        except Exception as exc:
            return ToolResult({"error": type(exc).__name__, "message": str(exc)}, False)
