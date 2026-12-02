from __future__ import annotations

from typing import Any, Optional

import jsonschema
import pytest

from aether.core.agent import Agent
from aether.core.config import Settings
from aether.core.contracts import RiskLevel, ToolContext, ToolResult
from aether.core.model_manager import ModelResponse, ToolCall
from aether.core.registry import ToolRegistry as CoreToolRegistry
from aether.core.registry import object_schema as core_object_schema
from aether.tools.registry import (
    ToolMetadata,
    ToolRegistry,
    object_schema,
    register_decorated_tools,
    register_tool,
)


def make_context() -> ToolContext:
    return ToolContext(Settings(), lambda request: False)


def test_core_registry_and_schema_helper_are_reexported() -> None:
    assert ToolRegistry is CoreToolRegistry
    assert object_schema is core_object_schema


def test_decorator_attaches_metadata_and_generates_all_supported_schemas() -> None:
    @register_tool(
        name="collect_values",
        risk_level=RiskLevel.READ_ONLY,
        targets=("text",),
    )
    def collect(
        text: str,
        count: int,
        ratio: float = 1.5,
        enabled: bool = True,
        tags: list[str] = ["general"],  # noqa: B006 - exercise mutable JSON default copying
        nickname: Optional[str] = None,  # noqa: UP045 - explicitly test typing.Optional
        *,
        context: ToolContext,
    ) -> ToolResult:
        """Collect typed values without changing anything.

        Args:
            text: Text to retain.
            count: Number of times to retain it.
            ratio: Floating point multiplier.
            enabled: Whether collection is enabled.
            tags: Labels attached to the value.
            nickname: Optional display name.
        """
        del context
        return ToolResult(True, "collected", {"text": text, "count": count})

    metadata = collect.tool_metadata
    assert isinstance(metadata, ToolMetadata)
    assert collect.__aether_tool__ is metadata
    assert collect.__tool_metadata__ is metadata
    assert metadata.name == "collect_values"
    assert metadata.description == "Collect typed values without changing anything."
    assert metadata.risk_level is RiskLevel.READ_ONLY
    assert metadata.risk is RiskLevel.READ_ONLY
    assert metadata.targets == ("text",)
    assert metadata.schema is metadata.parameters
    assert metadata.parameters == {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Text to retain."},
            "count": {"type": "integer", "description": "Number of times to retain it."},
            "ratio": {"type": "number", "description": "Floating point multiplier.", "default": 1.5},
            "enabled": {"type": "boolean", "description": "Whether collection is enabled.", "default": True},
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Labels attached to the value.",
                "default": ["general"],
            },
            "nickname": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "description": "Optional display name.",
                "default": None,
            },
        },
        "required": ["text", "count"],
        "additionalProperties": False,
    }
    jsonschema.Draft202012Validator.check_schema(metadata.parameters)

    registry = ToolRegistry()
    register_decorated_tools(registry, collect)
    spec = registry.get("collect_values")
    assert spec.handler is collect
    assert spec.risk is RiskLevel.READ_ONLY
    assert spec.targets == ("text",)
    result = registry.invoke("collect_values", {"text": "hello", "count": 2}, make_context())
    assert result.success
    assert result.data == {"text": "hello", "count": 2}
    with pytest.raises(jsonschema.ValidationError):
        registry.invoke("collect_values", {"text": "hello", "count": 2, "unknown": 1}, make_context())


def test_optional_without_default_is_nullable_but_still_required() -> None:
    @register_tool(risk_level=RiskLevel.READ_ONLY)
    def nullable(value: str | None, *, context: ToolContext) -> ToolResult:
        """:param value: A required value which may be null."""
        del context
        return ToolResult(True, "ok", {"value": value})

    schema = nullable.tool_metadata.parameters
    assert schema["required"] == ["value"]
    assert schema["properties"]["value"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "description": "A required value which may be null.",
    }
    registry = ToolRegistry()
    register_decorated_tools(registry, nullable)
    assert registry.invoke("nullable", {"value": None}, make_context()).data == {"value": None}
    with pytest.raises(jsonschema.ValidationError):
        registry.invoke("nullable", {}, make_context())


def test_register_decorated_tools_supports_functions_instances_and_multiple_objects() -> None:
    @register_tool(risk_level=RiskLevel.READ_ONLY)
    def ping(*, context: ToolContext) -> ToolResult:
        del context
        return ToolResult(True, "pong")

    class Tools:
        def __init__(self) -> None:
            self.received: list[int] = []

        @register_tool(risk_level=RiskLevel.STATE_CHANGE, description="Record a number.")
        def record(self, value: int, *, context: ToolContext) -> ToolResult:
            del context
            self.received.append(value)
            return ToolResult(True, "recorded")

        @staticmethod
        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def static_status(*, context: ToolContext) -> ToolResult:
            del context
            return ToolResult(True, "static")

        @classmethod
        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def class_status(cls, *, context: ToolContext) -> ToolResult:
            del context
            return ToolResult(True, cls.__name__)

        def ordinary_method(self) -> None:
            return None

    tools = Tools()
    registry = ToolRegistry()
    register_decorated_tools(registry, ping, tools)

    assert {spec.name for spec in registry} == {"ping", "record", "static_status", "class_status"}
    assert registry.get("record").description == "Record a number."
    assert registry.get("ping").description == "Ping."
    assert registry.invoke("record", {"value": 9}, make_context()).success
    assert tools.received == [9]
    assert registry.invoke("static_status", {}, make_context()).message == "static"
    assert registry.invoke("class_status", {}, make_context()).message == "Tools"


def test_google_docstring_continuations_and_sphinx_parameters_are_supported() -> None:
    @register_tool(risk_level=RiskLevel.READ_ONLY)
    def documented(first: str, second: int, *, context: ToolContext) -> ToolResult:
        """Read documented values.

        Args:
            first: A description which continues
                onto an indented second line.

        :param second: A Sphinx-style description.
        """
        del context
        return ToolResult(True, first, {"second": second})

    properties = documented.tool_metadata.parameters["properties"]
    assert properties["first"]["description"] == "A description which continues onto an indented second line."
    assert properties["second"]["description"] == "A Sphinx-style description."


def test_unsupported_annotations_and_unions_fail_at_decoration() -> None:
    with pytest.raises(TypeError, match="supported types"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def bad_list(values: list[int], *, context: ToolContext) -> ToolResult:
            return ToolResult(True, str(values))

    with pytest.raises(TypeError, match="supported types"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def bad_mapping(value: dict[str, str], *, context: ToolContext) -> ToolResult:
            return ToolResult(True, str(value))

    with pytest.raises(TypeError, match="only Optional"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def bad_union(value: str | int | None, *, context: ToolContext) -> ToolResult:
            return ToolResult(True, str(value))


def test_invalid_handler_signatures_are_rejected_clearly() -> None:
    with pytest.raises(TypeError, match="exactly one context"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def missing_context(value: str) -> ToolResult:
            return ToolResult(True, value)

    with pytest.raises(TypeError, match="annotated as ToolContext"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def wrong_context(*, context: str) -> ToolResult:
            return ToolResult(True, context)

    with pytest.raises(TypeError, match="supported type annotation"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def missing_hint(value, *, context: ToolContext) -> ToolResult:
            return ToolResult(True, str(value))

    with pytest.raises(TypeError, match="keyword arguments"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def positional_only(value: str, /, *, context: ToolContext) -> ToolResult:
            return ToolResult(True, value)

    with pytest.raises(TypeError, match=r"\*args or \*\*kwargs"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def variable_keywords(*, context: ToolContext, **extra: Any) -> ToolResult:
            return ToolResult(True, str(extra))


def test_invalid_defaults_metadata_and_class_registration_are_rejected() -> None:
    with pytest.raises(TypeError, match="does not match"):

        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def invalid_default(value: int = "three", *, context: ToolContext) -> ToolResult:  # type: ignore[assignment]
            return ToolResult(True, str(value))

    def valid_handler(*, context: ToolContext) -> ToolResult:
        del context
        return ToolResult(True, "x")

    with pytest.raises(ValueError, match="Invalid tool name"):
        register_tool(name="Not-Valid", risk_level=RiskLevel.READ_ONLY)(valid_handler)
    with pytest.raises(ValueError, match="Unsupported tool risk_level"):
        register_tool(risk_level="unsafe")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="not a single string"):
        register_tool(risk_level=RiskLevel.READ_ONLY, targets="path")

    class InstanceTools:
        @register_tool(risk_level=RiskLevel.READ_ONLY)
        def read(self, *, context: ToolContext) -> ToolResult:
            return ToolResult(True, "read")

    with pytest.raises(TypeError, match="needs an instance"):
        register_decorated_tools(ToolRegistry(), InstanceTools)
    with pytest.raises(TypeError, match="instance of ToolRegistry"):
        register_decorated_tools(object(), InstanceTools())  # type: ignore[arg-type]


def test_decorated_registration_executes_through_agent() -> None:
    received: list[str] = []

    @register_tool(risk_level=RiskLevel.READ_ONLY, description="Store text in test memory.")
    def remember(text: str, *, context: ToolContext) -> ToolResult:
        del context
        received.append(text)
        return ToolResult(True, "remembered", {"text": text})

    class Model:
        def __init__(self) -> None:
            self.responses = [
                ModelResponse("", [ToolCall("call-1", "remember", {"text": "agent value"})]),
                ModelResponse("finished"),
            ]
            self.tools: list[dict[str, Any]] | None = None

        def complete(
            self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
        ) -> ModelResponse:
            del messages
            self.tools = tools
            return self.responses.pop(0)

    registry = ToolRegistry()
    register_decorated_tools(registry, remember)
    model = Model()
    answer = Agent(model, registry, Settings()).run("remember this")

    assert answer == "finished"
    assert received == ["agent value"]
    assert model.tools is not None
    assert model.tools[0]["function"]["name"] == "remember"
    assert model.tools[0]["function"]["strict"] is True
