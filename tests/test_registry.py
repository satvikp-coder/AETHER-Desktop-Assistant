from __future__ import annotations

from typing import Any

import jsonschema
import pytest

from aether.core.config import Settings
from aether.core.contracts import RiskLevel, ToolContext, ToolResult
from aether.core.registry import ToolRegistry, object_schema


def context() -> ToolContext:
    return ToolContext(Settings(), lambda request: False)


def successful_handler(*, context: ToolContext, value: int = 0) -> ToolResult:
    return ToolResult(True, f"received {value}", {"value": value})


def test_register_adds_strict_defaults_and_openai_schema() -> None:
    registry = ToolRegistry()
    schema = object_schema(
        {"value": {"type": "integer", "default": 0}}, required=("value",)
    )

    registry.register(
        "read_value",
        "Read one value.",
        schema,
        successful_handler,
        RiskLevel.READ_ONLY,
        ("memory",),
    )

    spec = registry.get("read_value")
    assert spec.risk is RiskLevel.READ_ONLY
    assert spec.targets == ("memory",)
    assert spec.parameters["additionalProperties"] is False
    assert spec.openai_schema() == {
        "type": "function",
        "function": {
            "name": "read_value",
            "description": "Read one value.",
            "parameters": schema,
            "strict": True,
        },
    }
    assert registry.schemas() == [spec.openai_schema()]
    assert len(registry) == 1
    assert list(registry) == [spec]


def test_register_supplies_minimal_object_schema_when_fields_are_omitted() -> None:
    registry = ToolRegistry()

    registry.register("ping", "Ping.", {}, successful_handler)

    assert registry.get("ping").parameters == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


@pytest.mark.parametrize("name", ["", "Uppercase", "has-dash", "has space", "dots.name"])
def test_register_rejects_noncanonical_tool_names(name: str) -> None:
    registry = ToolRegistry()

    with pytest.raises(ValueError, match="Invalid tool name"):
        registry.register(name, "Invalid.", {}, successful_handler)

    assert len(registry) == 0


def test_register_rejects_duplicates_without_replacing_original() -> None:
    registry = ToolRegistry()
    registry.register("unique", "Original.", {}, successful_handler)

    with pytest.raises(ValueError, match="already registered"):
        registry.register("unique", "Replacement.", {}, lambda **kwargs: ToolResult(False, "bad"))

    assert registry.get("unique").description == "Original."


def test_register_rejects_an_invalid_json_schema() -> None:
    registry = ToolRegistry()

    with pytest.raises(jsonschema.SchemaError):
        registry.register(
            "broken",
            "Broken schema.",
            {"type": "object", "properties": {"value": {"type": "not-a-type"}}},
            successful_handler,
        )

    assert len(registry) == 0


def test_get_unknown_tool_has_actionable_error() -> None:
    with pytest.raises(KeyError, match="Unknown tool: absent"):
        ToolRegistry().get("absent")


def test_invoke_validates_then_passes_context_and_arguments() -> None:
    registry = ToolRegistry()
    received: list[tuple[ToolContext, int]] = []

    def handler(*, context: ToolContext, value: int) -> ToolResult:
        received.append((context, value))
        return ToolResult(True, "ok", {"value": value})

    registry.register(
        "record",
        "Record in memory.",
        object_schema({"value": {"type": "integer"}}, ("value",)),
        handler,
    )
    tool_context = context()

    result = registry.invoke("record", {"value": 7}, tool_context)

    assert result.success
    assert received == [(tool_context, 7)]


@pytest.mark.parametrize("arguments", [{}, {"value": "7"}, {"value": 1, "extra": True}])
def test_invoke_rejects_schema_violations_before_calling_handler(
    arguments: dict[str, Any],
) -> None:
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []

    def handler(*, context: ToolContext, value: int) -> ToolResult:
        calls.append({"value": value})
        return ToolResult(True, "should not run")

    registry.register(
        "record",
        "Record in memory.",
        object_schema({"value": {"type": "integer"}}, ("value",)),
        handler,
    )

    with pytest.raises(jsonschema.ValidationError):
        registry.invoke("record", arguments, context())

    assert calls == []


def test_invoke_requires_context_keyword_in_handler_signature() -> None:
    registry = ToolRegistry()
    registry.register("invalid_handler", "Missing context.", {}, lambda: ToolResult(True, "bad"))

    with pytest.raises(TypeError, match="must accept a context keyword argument"):
        registry.invoke("invalid_handler", {}, context())


def test_object_schema_copies_required_values_and_disables_extra_properties() -> None:
    required = ["name"]
    properties = {"name": {"type": "string"}}

    schema = object_schema(properties, required)
    required.append("other")

    assert schema == {
        "type": "object",
        "properties": properties,
        "required": ["name"],
        "additionalProperties": False,
    }
    jsonschema.Draft202012Validator.check_schema(schema)
