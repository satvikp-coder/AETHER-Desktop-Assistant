"""Strict JSON-schema tool registry."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import jsonschema

from aether.core.contracts import RiskLevel, ToolContext, ToolResult

ToolHandler = Callable[..., ToolResult]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    risk: RiskLevel
    targets: tuple[str, ...] = ()

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
                "strict": True,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: ToolHandler,
        risk: RiskLevel = RiskLevel.READ_ONLY,
        targets: Iterable[str] = (),
    ) -> None:
        if not name or not name.replace("_", "").isalnum() or name != name.lower():
            raise ValueError(f"Invalid tool name: {name!r}")
        if name in self._tools:
            raise ValueError(f"Tool already registered: {name}")
        schema = dict(parameters)
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        schema.setdefault("additionalProperties", False)
        jsonschema.Draft202012Validator.check_schema(schema)
        spec = ToolSpec(name, description, schema, handler, risk, tuple(targets))
        self._tools[name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise KeyError(f"Unknown tool: {name}") from exc

    def schemas(self) -> list[dict[str, Any]]:
        return [tool.openai_schema() for tool in self._tools.values()]

    def invoke(self, name: str, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        spec = self.get(name)
        jsonschema.validate(instance=arguments, schema=spec.parameters)
        signature = inspect.signature(spec.handler)
        if "context" not in signature.parameters:
            raise TypeError(f"Tool {name} must accept a context keyword argument")
        return spec.handler(context=context, **arguments)

    def __len__(self) -> int:
        return len(self._tools)

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self._tools.values())


def object_schema(
    properties: dict[str, Any] | None = None,
    required: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }
