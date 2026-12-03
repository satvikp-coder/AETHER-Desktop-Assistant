"""Bounded local-LLM agent with strict schema-validated tool dispatch."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from typing import Any, Protocol

import jsonschema

from aether.core.config import Settings
from aether.core.contracts import (
    ConfirmationHandler,
    EventHandler,
    RiskLevel,
    ToolContext,
    ToolResult,
)
from aether.core.model_manager import ModelResponse, ToolCall
from aether.core.registry import ToolRegistry
from aether.core.safety import SafetyPolicy, classify_call

_SYSTEM_PROMPT = """You are AETHER (Autonomous Execution, Task-Handling & Environment Runtime), a local Windows personal assistant.
Use the supplied tools for real actions instead of claiming you performed an action yourself. Ask a concise clarifying question when required arguments are missing.
Plan multi-step requests, inspect read-only results before choosing destructive targets, and stop when the request is complete. Never invent tool results, files, profiles, email addresses, or paths.
Every destructive action is separately shown to the user by the runtime. Do not say approval was given and do not retry a denied action. Sending email is allowed only through email_send_reply after the user has clearly requested it; email_draft never sends.
Report failures honestly, especially when an external UI leaves success unconfirmed. Keep final responses concise and include useful paths or outcomes.
If native tool calling is unavailable, return exactly one JSON object with keys "name" and "arguments"; otherwise respond in natural language. Never use markdown around that JSON object.
"""

_TOOL_TAGS = re.compile(r"<tool_call>\s*(\{.*?\}|\[.*?\])\s*</tool_call>", re.DOTALL)
_CODE_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)
_MAX_TOOL_RESULT_CHARS = 24_000


class AgentCancelled(RuntimeError):
    """Cooperative cancellation requested by the active UI worker."""


class ConversationalModel(Protocol):
    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse: ...


def _fallback_calls(content: str) -> list[ToolCall]:
    """Parse only explicit JSON tool-call output, never arbitrary natural text."""
    text = content.strip()
    tagged = _TOOL_TAGS.fullmatch(text)
    if tagged:
        text = tagged.group(1)
    else:
        fenced = _CODE_FENCE.fullmatch(text)
        if fenced:
            text = fenced.group(1).strip()
    if not text.startswith(("{", "[")):
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # Qwen occasionally emits one extra pair of braces around its JSON
        # envelope (for example {{"name": ...}}). Repair only that exact,
        # unambiguous wrapper; all names and arguments still pass strict schema
        # validation before any tool can run.
        if not (text.startswith("{{") and text.endswith("}}")):
            return []
        try:
            payload = json.loads(text[1:-1])
        except json.JSONDecodeError:
            return []
    items = payload if isinstance(payload, list) else [payload]
    calls: list[ToolCall] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            return []
        name = item.get("name", item.get("tool"))
        arguments = item.get("arguments", item.get("args", {}))
        if not isinstance(name, str) or not name.strip() or not isinstance(arguments, dict):
            return []
        raw = json.dumps(arguments, ensure_ascii=False)
        calls.append(ToolCall(str(item.get("id") or f"fallback_{uuid.uuid4().hex}_{index}"), name.strip(), arguments, raw_arguments=raw))
    return calls


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _bounded_result(result: ToolResult) -> str:
    text = _json_text(result.as_dict())
    if len(text) <= _MAX_TOOL_RESULT_CHARS:
        return text
    return _json_text(
        {
            "success": result.success,
            "message": result.message,
            "error": result.error,
            "truncated": True,
            "note": "The tool result exceeded the context safety limit. Request a narrower read if needed.",
        }
    )


class Agent:
    """Execute a bounded reasoning/action loop with mandatory safety mediation."""

    def __init__(
        self,
        model: ConversationalModel,
        registry: ToolRegistry,
        settings: Settings,
        confirmation_handler: ConfirmationHandler | None = None,
        event_handler: EventHandler | None = None,
    ) -> None:
        self.model = model
        self.registry = registry
        self.settings = settings
        self._confirmation = confirmation_handler
        self._event_handler = event_handler or (lambda event, message: None)
        self._history: list[dict[str, Any]] = []

    def configure(
        self,
        settings: Settings,
        confirmation_handler: ConfirmationHandler | None,
        event_handler: EventHandler | None,
    ) -> None:
        """Update per-run callbacks while retaining the last ten conversation turns."""
        self.settings = settings
        self._confirmation = confirmation_handler
        self._event_handler = event_handler or (lambda event, message: None)

    def _emit(self, event: str, message: str) -> None:
        try:
            self._event_handler(event, message)
        except Exception:
            # Observability must not change whether an action is authorized.
            return

    def _invoke(self, call: ToolCall) -> ToolResult:
        if call.parse_error:
            return ToolResult.failure(
                f"Malformed JSON arguments for {call.name}: {call.parse_error}",
                error="invalid_tool_json",
            )
        try:
            spec = self.registry.get(call.name)
        except KeyError:
            return ToolResult.failure(f"Unknown tool: {call.name}", error="unknown_tool")
        try:
            # Validate before approval so users never review a call that cannot run.
            jsonschema.validate(call.arguments, spec.parameters)
        except jsonschema.ValidationError as exc:
            path = ".".join(str(part) for part in exc.absolute_path) or "arguments"
            return ToolResult.failure(
                f"Invalid arguments for {call.name} at {path}: {exc.message}",
                error="schema_validation_failed",
            )
        risk = classify_call(spec, call.arguments)
        self._emit("tool", f"{call.name} [{risk.value}] {_json_text(call.arguments)}")
        self._emit("tool_start", call.name)
        needs_approval = risk is RiskLevel.DESTRUCTIVE or (
            risk is RiskLevel.STATE_CHANGE
            and self.settings.confirm_state_changes
            and not self.settings.auto_approve_state_changes
        )
        if needs_approval:
            self._emit("approval_needed", f"{call.name} requires explicit approval")
        context = ToolContext(self.settings, self._confirmation or (lambda request: False), self._emit)
        denial = SafetyPolicy(self.settings, self._confirmation).authorize(spec, call.arguments)
        if denial is not None:
            self._emit("denied", denial.message)
            self._emit("tool_done", _json_text({"tool": call.name, "success": False}))
            return denial
        try:
            result = self.registry.invoke(call.name, call.arguments, context)
        except jsonschema.ValidationError as exc:
            result = ToolResult.failure(f"Tool schema rejected the call: {exc.message}", error="schema_validation_failed")
        except Exception as exc:
            # A failing tool is data for the model, not a process crash. No retry is
            # automatic: the model must explicitly choose a different next call.
            result = ToolResult.failure(
                f"{call.name} failed with {type(exc).__name__}: {exc}",
                error="tool_exception",
            )
        self._emit("success" if result.success else "error", result.message)
        self._emit("tool_done", _json_text({"tool": call.name, "success": result.success}))
        return result

    def run(self, text: str, cancellation: Callable[[], bool] | None = None) -> str:
        def check_cancelled() -> None:
            if cancellation is not None and cancellation():
                raise AgentCancelled("The active command was cancelled.")

        prompt = text.strip()
        if not prompt:
            raise ValueError("Enter a command or question first.")
        messages: list[dict[str, Any]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
        messages.extend(self._history[-20:])
        messages.append({"role": "user", "content": prompt})
        self._emit("status", "AETHER is thinking locally…")
        self._emit("thinking", "Local reasoning started")

        check_cancelled()
        for _step in range(self.settings.max_agent_steps):
            check_cancelled()
            response = self.model.complete(messages, self.registry.schemas())
            check_cancelled()
            calls = list(response.tool_calls) or _fallback_calls(response.content)
            if not calls:
                answer = response.content.strip()
                if not answer:
                    answer = "The local model returned an empty response. Please try again."
                    self._emit("final_response", answer)
                    return answer
                self._history.extend(
                    [{"role": "user", "content": prompt}, {"role": "assistant", "content": answer}]
                )
                self._history = self._history[-20:]
                self._emit("final_response", answer)
                return answer

            assistant: dict[str, Any] = {
                "role": "assistant",
                "content": response.content or None,
                "tool_calls": [call.as_dict() for call in calls],
            }
            messages.append(assistant)
            for call in calls:
                check_cancelled()
                result = self._invoke(call)
                check_cancelled()
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": _bounded_result(result),
                    }
                )
            self._emit("status", "Reviewing the tool result locally…")

        self._emit("error", "The agent reached its step limit; no further tools were run.")
        answer = (
            f"I stopped after {self.settings.max_agent_steps} reasoning steps to avoid an unbounded action loop. "
            "Review the execution log and give me a narrower next step."
        )
        self._emit("final_response", answer)
        return answer


def create_default_agent(
    model: ConversationalModel,
    settings: Settings,
    confirmation_handler: ConfirmationHandler | None = None,
    event_handler: EventHandler | None = None,
) -> Agent:
    from aether.tools import register_all_tools

    registry = ToolRegistry()
    register_all_tools(registry)
    return Agent(model, registry, settings, confirmation_handler, event_handler)
