from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest

from aether.core.agent import Agent, AgentCancelled, _fallback_calls
from aether.core.config import Settings
from aether.core.contracts import ApprovalRequest, RiskLevel, ToolContext, ToolResult
from aether.core.model_manager import ModelResponse, ToolCall
from aether.core.registry import ToolRegistry, object_schema


class ScriptedModel:
    """Return predetermined responses and snapshot every model request."""

    def __init__(self, responses: list[ModelResponse]) -> None:
        self.responses = responses
        self.requests: list[tuple[list[dict[str, Any]], list[dict[str, Any]] | None]] = []

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        self.requests.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        if not self.responses:
            raise AssertionError("The agent requested more model responses than scripted.")
        return self.responses.pop(0)


def native_call(
    name: str,
    arguments: dict[str, Any],
    *,
    call_id: str = "call-1",
    raw_arguments: str | None = None,
    parse_error: str | None = None,
) -> ModelResponse:
    return ModelResponse(
        content="",
        tool_calls=[
            ToolCall(
                call_id,
                name,
                arguments,
                raw_arguments=raw_arguments if raw_arguments is not None else json.dumps(arguments),
                parse_error=parse_error,
            )
        ],
    )


def registry_with_recorder(
    calls: list[tuple[str, dict[str, Any]]],
    *,
    result_factory: Callable[[dict[str, Any]], ToolResult] | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()

    def record(*, context: ToolContext, value: int) -> ToolResult:
        arguments = {"value": value}
        calls.append(("record", arguments))
        return result_factory(arguments) if result_factory else ToolResult(True, f"recorded {value}", {"value": value})

    def destroy(*, context: ToolContext, path: str) -> ToolResult:
        arguments = {"path": path}
        calls.append(("destroy", arguments))
        return ToolResult(True, f"approved in-memory action: {path}")

    registry.register(
        "record",
        "Record an integer in test memory.",
        object_schema({"value": {"type": "integer"}}, ("value",)),
        record,
        RiskLevel.READ_ONLY,
    )
    registry.register(
        "destroy",
        "Simulate an exact destructive target without touching the filesystem.",
        object_schema({"path": {"type": "string", "minLength": 1}}, ("path",)),
        destroy,
        RiskLevel.DESTRUCTIVE,
    )
    return registry


def test_native_tool_call_executes_and_result_is_returned_to_model() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    registry = registry_with_recorder(calls)
    model = ScriptedModel([
        native_call("record", {"value": 7}),
        ModelResponse("Recorded seven."),
    ])
    agent = Agent(model, registry, Settings())

    answer = agent.run("  please record seven  ")

    assert answer == "Recorded seven."
    assert calls == [("record", {"value": 7})]
    assert len(model.requests) == 2
    first_messages, first_tools = model.requests[0]
    assert first_messages[0]["role"] == "system"
    assert first_messages[-1] == {"role": "user", "content": "please record seven"}
    assert first_tools is not None
    assert {item["function"]["name"] for item in first_tools} == {"record", "destroy"}
    assert all(item["function"]["strict"] for item in first_tools)
    second_messages = model.requests[1][0]
    tool_message = second_messages[-1]
    assert tool_message["role"] == "tool"
    assert tool_message["tool_call_id"] == "call-1"
    assert json.loads(tool_message["content"]) == {
        "success": True,
        "message": "recorded 7",
        "data": {"value": 7},
        "error": None,
    }


def test_native_tool_calls_take_precedence_over_fallback_json_content() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    response = native_call("record", {"value": 1})
    response.content = '{"name":"record","arguments":{"value":999}}'
    model = ScriptedModel([response, ModelResponse("done")])

    assert Agent(model, registry_with_recorder(calls), Settings()).run("go") == "done"
    assert calls == [("record", {"value": 1})]


@pytest.mark.parametrize(
    "content",
    [
        '{"name":"record","arguments":{"value":5}}',
        '```json\n{"tool":"record","args":{"value":5}}\n```',
        '<tool_call>{"name":"record","arguments":{"value":5}}</tool_call>',
        '<tool_call>\n{{"name":"record","arguments":{"value":5}}}\n</tool_call>',
        '[{"name":"record","arguments":{"value":5}}]',
    ],
)
def test_fallback_tool_call_formats_execute_through_the_same_registry(content: str) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    model = ScriptedModel([ModelResponse(content), ModelResponse("fallback complete")])

    answer = Agent(model, registry_with_recorder(calls), Settings()).run("go")

    assert answer == "fallback complete"
    assert calls == [("record", {"value": 5})]
    assistant = model.requests[1][0][-2]
    assert assistant["role"] == "assistant"
    assert assistant["tool_calls"][0]["function"]["name"] == "record"


@pytest.mark.parametrize(
    "content",
    [
        "Please run record with value 5.",
        "{bad json",
        '{"name":"record","arguments":[]}',
        '{"name":"","arguments":{}}',
        '[{"name":"record","arguments":{}}, "not an object"]',
        'prefix {"name":"record","arguments":{"value":5}} suffix',
    ],
)
def test_fallback_parser_rejects_ambiguous_or_malformed_output(content: str) -> None:
    assert _fallback_calls(content) == []


def test_fallback_parser_assigns_unique_ids_and_preserves_unicode_arguments() -> None:
    calls = _fallback_calls(
        '[{"name":"record","arguments":{"value":1}},'
        '{"name":"record","arguments":{"value":2}}]'
    )

    assert len(calls) == 2
    assert calls[0].id != calls[1].id
    assert all(call.id.startswith("fallback_") for call in calls)
    assert json.loads(calls[0].raw_arguments) == {"value": 1}


@pytest.mark.parametrize("arguments", [{}, {"value": "not an integer"}, {"value": 1, "extra": True}])
def test_schema_rejection_prevents_execution_and_approval(arguments: dict[str, Any]) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    approvals: list[ApprovalRequest] = []
    model = ScriptedModel([
        native_call("destroy", arguments),
        ModelResponse("finished"),
    ])

    answer = Agent(
        model,
        registry_with_recorder(calls),
        Settings(),
        confirmation_handler=approvals.append,
    ).run("delete")

    assert answer == "finished"
    assert calls == []
    assert approvals == []
    tool_result = json.loads(model.requests[1][0][-1]["content"])
    assert tool_result["success"] is False
    assert tool_result["error"] == "schema_validation_failed"
    assert "Invalid arguments for destroy" in tool_result["message"]


def test_destructive_approval_denial_does_not_execute_handler() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    requests: list[ApprovalRequest] = []
    events: list[tuple[str, str]] = []

    def deny(request: ApprovalRequest) -> bool:
        requests.append(request)
        return False

    model = ScriptedModel([
        native_call("destroy", {"path": "exact-target.txt"}),
        ModelResponse("I did not run the denied action."),
    ])
    agent = Agent(
        model,
        registry_with_recorder(calls),
        Settings(),
        confirmation_handler=deny,
        event_handler=lambda event, message: events.append((event, message)),
    )

    answer = agent.run("delete exact-target.txt")

    assert answer == "I did not run the denied action."
    assert calls == []
    assert len(requests) == 1
    assert requests[0].targets == ("path: exact-target.txt",)
    assert requests[0].risk is RiskLevel.DESTRUCTIVE
    result = json.loads(model.requests[1][0][-1]["content"])
    assert result["error"] == "approval_denied"
    assert any(event == "denied" for event, _ in events)
    assert not any(event == "success" for event, _ in events)


def test_destructive_execution_occurs_only_after_exact_approval() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    requests: list[ApprovalRequest] = []

    def approve(request: ApprovalRequest) -> bool:
        requests.append(request)
        return request.arguments == {"path": "approved.txt"}

    model = ScriptedModel([
        native_call("destroy", {"path": "approved.txt"}),
        ModelResponse("approved action complete"),
    ])

    answer = Agent(
        model,
        registry_with_recorder(calls),
        Settings(),
        confirmation_handler=approve,
    ).run("delete approved.txt")

    assert answer == "approved action complete"
    assert calls == [("destroy", {"path": "approved.txt"})]
    assert len(requests) == 1
    assert requests[0].arguments == {"path": "approved.txt"}
    assert requests[0].targets == ("path: approved.txt",)
    result = json.loads(model.requests[1][0][-1]["content"])
    assert result["success"] is True


@pytest.mark.parametrize(
    ("response", "expected_error", "expected_message"),
    [
        (
            native_call(
                "record",
                {},
                raw_arguments='{"value":',
                parse_error="Expecting value",
            ),
            "invalid_tool_json",
            "Malformed JSON arguments",
        ),
        (
            native_call("not_registered", {}),
            "unknown_tool",
            "Unknown tool: not_registered",
        ),
    ],
)
def test_malformed_and_unknown_tool_calls_become_honest_tool_results(
    response: ModelResponse, expected_error: str, expected_message: str
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    model = ScriptedModel([response, ModelResponse("handled")])

    answer = Agent(model, registry_with_recorder(calls), Settings()).run("go")

    assert answer == "handled"
    assert calls == []
    result = json.loads(model.requests[1][0][-1]["content"])
    assert result["success"] is False
    assert result["error"] == expected_error
    assert expected_message in result["message"]


def test_tool_exception_is_reported_without_crashing_agent() -> None:
    registry = ToolRegistry()

    def broken(*, context: ToolContext) -> ToolResult:
        raise RuntimeError("synthetic failure")

    registry.register("broken", "Raise a test exception.", object_schema(), broken)
    model = ScriptedModel([native_call("broken", {}), ModelResponse("failure handled")])

    assert Agent(model, registry, Settings()).run("go") == "failure handled"
    result = json.loads(model.requests[1][0][-1]["content"])
    assert result["error"] == "tool_exception"
    assert "RuntimeError: synthetic failure" in result["message"]


def test_cancellation_after_inference_prevents_all_pending_tool_calls() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    cancelled = False
    registry = registry_with_recorder(calls)

    class CancellingModel:
        def complete(self, messages, tools=None):
            nonlocal cancelled
            cancelled = True
            return native_call("destroy", {"path": "must-not-run.txt"})

    agent = Agent(CancellingModel(), registry, Settings())

    with pytest.raises(AgentCancelled):
        agent.run("delete", cancellation=lambda: cancelled)

    assert calls == []


def test_step_limit_stops_model_and_tool_execution() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    model = ScriptedModel([
        native_call("record", {"value": 1}, call_id="one"),
        native_call("record", {"value": 2}, call_id="two"),
    ])
    events: list[tuple[str, str]] = []
    agent = Agent(
        model,
        registry_with_recorder(calls),
        Settings(max_agent_steps=2),
        event_handler=lambda event, message: events.append((event, message)),
    )

    answer = agent.run("keep going")

    assert "stopped after 2 reasoning steps" in answer
    assert calls == [("record", {"value": 1}), ("record", {"value": 2})]
    assert len(model.requests) == 2
    assert model.responses == []
    assert events[-2][0] == "error"
    assert "step limit" in events[-2][1]
    assert events[-1] == ("final_response", answer)


def test_reused_agent_retains_context_and_reconfigures_callbacks() -> None:
    registry = registry_with_recorder([])
    model = ScriptedModel([ModelResponse("first answer"), ModelResponse("second answer")])
    agent = Agent(model, registry, Settings())
    events: list[str] = []

    assert agent.run("first prompt") == "first answer"
    agent.configure(Settings(), None, lambda event, message: events.append(event))
    assert agent.run("follow up") == "second answer"

    second_messages = model.requests[1][0]
    assert second_messages[1:3] == [
        {"role": "user", "content": "first prompt"},
        {"role": "assistant", "content": "first answer"},
    ]
    assert second_messages[-1] == {"role": "user", "content": "follow up"}
    assert "final_response" in events


def test_empty_prompt_is_rejected_without_calling_model() -> None:
    model = ScriptedModel([])

    with pytest.raises(ValueError, match="Enter a command"):
        Agent(model, ToolRegistry(), Settings()).run("  \n")

    assert model.requests == []


def test_empty_model_response_has_actionable_fallback_message() -> None:
    model = ScriptedModel([ModelResponse("  ")])

    answer = Agent(model, ToolRegistry(), Settings()).run("hello")

    assert answer == "The local model returned an empty response. Please try again."


def test_oversized_tool_data_is_bounded_before_next_model_call() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    registry = registry_with_recorder(
        calls,
        result_factory=lambda arguments: ToolResult(
            True, "large result", {"payload": "x" * 25_000}
        ),
    )
    model = ScriptedModel([native_call("record", {"value": 1}), ModelResponse("bounded")])

    assert Agent(model, registry, Settings()).run("go") == "bounded"
    content = model.requests[1][0][-1]["content"]
    result = json.loads(content)
    assert len(content) < 1_000
    assert result["truncated"] is True
    assert "data" not in result
