"""Decorator-based tool registration backed by AETHER's strict core registry."""

from __future__ import annotations

import inspect
import json
import re
import types
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, TypeVar, Union, get_args, get_origin, get_type_hints

import jsonschema

from aether.core.contracts import RiskLevel, ToolContext, ToolResult
from aether.core.registry import ToolRegistry, object_schema

__all__ = [
    "ToolMetadata",
    "ToolRegistry",
    "object_schema",
    "register_decorated_tools",
    "register_tool",
]

_METADATA_ATTRIBUTE = "__aether_tool__"
_DOC_PARAMETER = re.compile(r"^\s+([A-Za-z_]\w*)(?:\s*\([^)]*\))?\s*:\s*(.*)$")
_SPHINX_PARAMETER = re.compile(r"^\s*:param(?:\s+[^:]+)?\s+([A-Za-z_]\w*)\s*:\s*(.*)$")
_DOC_SECTIONS = {"args", "arguments", "parameters", "params"}
_Handler = TypeVar("_Handler", bound=Callable[..., ToolResult])


@dataclass(frozen=True)
class ToolMetadata:
    """Registration and generated-schema information attached to a tool handler."""

    name: str
    description: str
    risk_level: RiskLevel
    targets: tuple[str, ...]
    parameters: dict[str, Any]

    @property
    def risk(self) -> RiskLevel:
        """Compatibility alias for the core ToolSpec field name."""
        return self.risk_level

    @property
    def schema(self) -> dict[str, Any]:
        """Compatibility alias for the generated parameter schema."""
        return self.parameters


def _docstring_details(handler: Callable[..., Any]) -> tuple[str, dict[str, str]]:
    documentation = inspect.getdoc(handler) or ""
    lines = documentation.splitlines()
    summary_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.rstrip(":").lower() in _DOC_SECTIONS or stripped.startswith(":param"):
            if stripped or summary_lines:
                break
            continue
        summary_lines.append(stripped)

    descriptions: dict[str, str] = {}
    active_name: str | None = None
    in_parameters = False
    parameter_indent = 0
    for line in lines:
        stripped = line.strip()
        if stripped.rstrip(":").lower() in _DOC_SECTIONS and stripped.endswith(":"):
            in_parameters = True
            active_name = None
            parameter_indent = 0
            continue
        sphinx = _SPHINX_PARAMETER.match(line)
        if sphinx:
            name, text = sphinx.groups()
            descriptions[name] = text.strip()
            active_name = name
            in_parameters = False
            continue
        if in_parameters:
            if not stripped:
                active_name = None
                continue
            match = _DOC_PARAMETER.match(line)
            if match:
                name, text = match.groups()
                descriptions[name] = text.strip()
                active_name = name
                parameter_indent = len(line) - len(line.lstrip())
                continue
            indent = len(line) - len(line.lstrip())
            if active_name is not None and indent > parameter_indent:
                continuation = stripped
                descriptions[active_name] = f"{descriptions[active_name]} {continuation}".strip()
                continue
            if line and not line[0].isspace():
                in_parameters = False
                active_name = None
    return " ".join(summary_lines).strip(), descriptions


def _annotation_schema(annotation: Any, *, tool_name: str, parameter: str) -> dict[str, Any]:
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        arguments = get_args(annotation)
        non_none = tuple(item for item in arguments if item is not type(None))
        if len(non_none) != 1 or len(non_none) + 1 != len(arguments):
            raise TypeError(
                f"Tool {tool_name!r} parameter {parameter!r} has unsupported union annotation {annotation!r}; "
                "only Optional[T] is supported."
            )
        value_schema = _annotation_schema(non_none[0], tool_name=tool_name, parameter=parameter)
        return {"anyOf": [value_schema, {"type": "null"}]}
    simple_types = {str: "string", int: "integer", float: "number", bool: "boolean"}
    if annotation in simple_types:
        return {"type": simple_types[annotation]}
    if origin is list and get_args(annotation) == (str,):
        return {"type": "array", "items": {"type": "string"}}
    raise TypeError(
        f"Tool {tool_name!r} parameter {parameter!r} has unsupported annotation {annotation!r}; "
        "supported types are str, int, float, bool, list[str], and Optional of those types."
    )


def _generated_schema(handler: Callable[..., Any], tool_name: str) -> dict[str, Any]:
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"Tool {tool_name!r} must have an inspectable Python signature.") from exc
    try:
        hints = get_type_hints(handler)
    except (NameError, TypeError, ValueError) as exc:
        raise TypeError(f"Tool {tool_name!r} type hints could not be resolved: {exc}") from exc

    _, parameter_docs = _docstring_details(handler)
    parameters = list(signature.parameters.values())
    if parameters and parameters[0].name in {"self", "cls"}:
        parameters = parameters[1:]
    context_parameters = [parameter for parameter in parameters if parameter.name == "context"]
    if len(context_parameters) != 1:
        raise TypeError(f"Tool {tool_name!r} must accept exactly one context: ToolContext parameter.")
    context_parameter = context_parameters[0]
    if context_parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
        raise TypeError(f"Tool {tool_name!r} context parameter must accept a context keyword argument.")
    if hints.get("context") is not ToolContext:
        raise TypeError(f"Tool {tool_name!r} context parameter must be annotated as ToolContext.")

    properties: dict[str, Any] = {}
    required: list[str] = []
    for parameter in parameters:
        name = parameter.name
        if name == "context":
            continue
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise TypeError(f"Tool {tool_name!r} must not use *args or **kwargs; declare every tool argument explicitly.")
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise TypeError(f"Tool {tool_name!r} parameter {name!r} must accept keyword arguments.")
        if name not in hints:
            raise TypeError(f"Tool {tool_name!r} parameter {name!r} must have a supported type annotation.")
        schema = _annotation_schema(hints[name], tool_name=tool_name, parameter=name)
        description = parameter_docs.get(name, "").strip()
        if description:
            schema["description"] = description
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
        else:
            default = parameter.default
            try:
                jsonschema.validate(default, schema)
                # Round-tripping both verifies JSON compatibility and detaches mutable defaults.
                schema["default"] = json.loads(json.dumps(default, ensure_ascii=False))
            except (jsonschema.ValidationError, TypeError, ValueError) as exc:
                raise TypeError(
                    f"Tool {tool_name!r} parameter {name!r} default {default!r} does not match its annotation."
                ) from exc
        properties[name] = schema
    return object_schema(properties, required)


def _normalized_targets(targets: Iterable[str] | None) -> tuple[str, ...]:
    if targets is None:
        return ()
    if isinstance(targets, str):
        raise TypeError("Tool targets must be an iterable of target field names, not a single string.")
    normalized = tuple(targets)
    if any(not isinstance(target, str) or not target.strip() for target in normalized):
        raise ValueError("Tool targets must be non-empty strings.")
    return normalized


def register_tool(
    *,
    risk_level: RiskLevel,
    name: str | None = None,
    description: str | None = None,
    targets: Iterable[str] | None = None,
) -> Callable[[_Handler], _Handler]:
    """Decorate a typed ToolResult handler with strict registration metadata.

    The first docstring paragraph supplies the default tool description. Google-style
    ``Args:`` entries and Sphinx ``:param name:`` entries supply argument descriptions.
    """
    try:
        risk = RiskLevel(risk_level)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported tool risk_level: {risk_level!r}") from exc
    normalized_targets = _normalized_targets(targets)
    if description is not None and not description.strip():
        raise ValueError("A tool description override must not be blank.")

    def decorator(handler: _Handler) -> _Handler:
        if not callable(handler):
            raise TypeError("register_tool can decorate only callable handlers.")
        if hasattr(handler, _METADATA_ATTRIBUTE):
            raise ValueError(f"Tool handler {handler!r} is already decorated.")
        tool_name = name or getattr(handler, "__name__", "")
        if not tool_name or not tool_name.replace("_", "").isalnum() or tool_name != tool_name.lower():
            raise ValueError(f"Invalid tool name: {tool_name!r}")
        summary, _ = _docstring_details(handler)
        tool_description = description.strip() if description is not None else summary
        if not tool_description:
            tool_description = tool_name.replace("_", " ").capitalize() + "."
        metadata = ToolMetadata(
            name=tool_name,
            description=tool_description,
            risk_level=risk,
            targets=normalized_targets,
            parameters=_generated_schema(handler, tool_name),
        )
        setattr(handler, _METADATA_ATTRIBUTE, metadata)
        # Public aliases make the attached metadata straightforward to inspect.
        handler.tool_metadata = metadata  # type: ignore[attr-defined]
        handler.__tool_metadata__ = metadata  # type: ignore[attr-defined]
        return handler

    return decorator


def _handlers_from_object(obj: Any) -> Iterator[Callable[..., ToolResult]]:
    direct_metadata = getattr(obj, _METADATA_ATTRIBUTE, None)
    if isinstance(direct_metadata, ToolMetadata):
        yield obj
        return

    is_class = isinstance(obj, type)
    members: list[tuple[str, Any]] = []
    if is_class or inspect.ismodule(obj):
        members.extend(vars(obj).items())
    else:
        members.extend(getattr(obj, "__dict__", {}).items())
        seen = {name for name, _ in members}
        for cls in type(obj).__mro__:
            for name, raw in vars(cls).items():
                if name not in seen:
                    members.append((name, raw))
                    seen.add(name)

    emitted: set[int] = set()
    for name, raw in members:
        raw_metadata = getattr(raw, _METADATA_ATTRIBUTE, None)
        raw_function = raw.__func__ if isinstance(raw, (classmethod, staticmethod)) else raw
        if not isinstance(getattr(raw_function, _METADATA_ATTRIBUTE, None), ToolMetadata):
            continue
        if is_class and not isinstance(raw, (classmethod, staticmethod)):
            raise TypeError(
                f"Decorated method {name!r} needs an instance; pass an object to register_decorated_tools, not its class."
            )
        handler = getattr(obj, name)
        if not isinstance(getattr(handler, _METADATA_ATTRIBUTE, raw_metadata), ToolMetadata):
            continue
        identity = id(handler)
        if identity not in emitted:
            emitted.add(identity)
            yield handler


def register_decorated_tools(registry: ToolRegistry, *objects: Any) -> None:
    """Register decorated functions and decorated methods found on the supplied objects."""
    if not isinstance(registry, ToolRegistry):
        raise TypeError("registry must be an instance of ToolRegistry.")
    for obj in objects:
        for handler in _handlers_from_object(obj):
            metadata = getattr(handler, _METADATA_ATTRIBUTE)
            registry.register(
                metadata.name,
                metadata.description,
                metadata.parameters,
                handler,
                metadata.risk_level,
                metadata.targets,
            )
