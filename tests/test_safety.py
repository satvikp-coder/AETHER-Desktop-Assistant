from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from aether.core.config import Settings
from aether.core.contracts import ApprovalRequest, RiskLevel, ToolResult
from aether.core.registry import ToolSpec
from aether.core.safety import ApprovalGate, SafetyPolicy, approval_targets, classify_call


def spec(risk: RiskLevel, name: str = "example") -> ToolSpec:
    return ToolSpec(name, "In-memory test tool.", {}, lambda **kwargs: ToolResult(True, "ok"), risk)


def test_read_only_call_never_requests_confirmation() -> None:
    confirmations: list[ApprovalRequest] = []
    policy = SafetyPolicy(
        Settings(confirm_state_changes=True), confirmations.append
    )

    denial = policy.authorize(spec(RiskLevel.READ_ONLY), {"path": "anything"})

    assert denial is None
    assert confirmations == []


def test_state_change_is_allowed_by_default_without_confirmation() -> None:
    policy = SafetyPolicy(Settings(), lambda request: False)

    assert policy.authorize(spec(RiskLevel.STATE_CHANGE), {"name": "app"}) is None


def test_state_change_confirmation_can_be_approved_with_exact_request() -> None:
    requests: list[ApprovalRequest] = []
    arguments = {"path": "C:/work/file.txt", "enabled": True}

    def approve(request: ApprovalRequest) -> bool:
        requests.append(request)
        return True

    policy = SafetyPolicy(Settings(confirm_state_changes=True), approve)

    assert policy.authorize(spec(RiskLevel.STATE_CHANGE, "change_state"), arguments) is None
    assert len(requests) == 1
    request = requests[0]
    assert request.tool_name == "change_state"
    assert request.risk is RiskLevel.STATE_CHANGE
    assert request.arguments == arguments
    assert request.arguments is not arguments
    assert request.targets == ("path: C:/work/file.txt", "enabled: True")
    assert request.request_id
    assert "exactly the arguments shown" in request.description


def test_approved_edits_replace_the_actual_invocation_arguments() -> None:
    arguments = {"to": "old@example.com", "body": "old"}

    def edit_and_approve(request: ApprovalRequest) -> bool:
        request.arguments["to"] = "new@example.com"
        request.arguments["body"] = "reviewed"
        return True

    assert SafetyPolicy(Settings(), edit_and_approve).authorize(
        spec(RiskLevel.DESTRUCTIVE, "email_send_reply"), arguments
    ) is None
    assert arguments == {"to": "new@example.com", "body": "reviewed"}


def test_auto_approve_bypasses_only_state_change_confirmation() -> None:
    settings = Settings(confirm_state_changes=True, auto_approve_state_changes=True)
    requests: list[ApprovalRequest] = []

    assert SafetyPolicy(settings, requests.append).authorize(
        spec(RiskLevel.STATE_CHANGE), {}
    ) is None
    assert requests == []

    assert SafetyPolicy(settings, lambda request: True).authorize(
        spec(RiskLevel.DESTRUCTIVE), {}
    ) is None


def test_destructive_call_always_requires_approval_even_when_state_changes_auto_approve() -> None:
    settings = Settings(auto_approve_state_changes=True, confirm_state_changes=False)
    requests: list[ApprovalRequest] = []

    denial = SafetyPolicy(settings, lambda request: requests.append(request) or False).authorize(
        spec(RiskLevel.DESTRUCTIVE, "delete_item"), {"paths": ["a", "b"]}
    )

    assert denial is not None
    assert not denial.success
    assert denial.error == "approval_denied"
    assert denial.data["risk"] == "DESTRUCTIVE"
    assert len(requests) == 1
    assert requests[0].targets == ("paths: a", "paths: b")


@pytest.mark.parametrize(
    ("risk", "settings"),
    [
        (RiskLevel.DESTRUCTIVE, Settings()),
        (RiskLevel.STATE_CHANGE, Settings(confirm_state_changes=True)),
    ],
)
def test_required_approval_without_handler_is_unavailable_not_allowed(
    risk: RiskLevel, settings: Settings
) -> None:
    denial = SafetyPolicy(settings).authorize(spec(risk, "needs_approval"), {})

    assert denial is not None
    assert denial.error == "approval_unavailable"
    assert denial.data["risk"] == risk.value
    assert "no confirmation interface" in denial.message


def test_explicit_user_denial_returns_denial_result() -> None:
    denial = SafetyPolicy(Settings(), lambda request: False).authorize(
        spec(RiskLevel.DESTRUCTIVE, "delete_item"), {"path": "exact.txt"}
    )

    assert denial is not None
    assert denial.error == "approval_denied"
    assert "no action was executed" in denial.message


def test_confirmation_exception_fails_closed() -> None:
    def broken(request: ApprovalRequest) -> bool:
        raise RuntimeError("dialog unavailable")

    denial = SafetyPolicy(Settings(), broken).authorize(
        spec(RiskLevel.DESTRUCTIVE), {}
    )

    assert denial is not None
    assert denial.error == "approval_failed"
    assert "dialog unavailable" in denial.message


def test_clipboard_read_is_downgraded_but_write_remains_state_change() -> None:
    clipboard = spec(RiskLevel.STATE_CHANGE, "clipboard")

    assert classify_call(clipboard, {"action": "read"}) is RiskLevel.READ_ONLY
    assert classify_call(clipboard, {"action": "write", "text": "x"}) is RiskLevel.STATE_CHANGE
    assert classify_call(clipboard, {"action": "other"}) is RiskLevel.STATE_CHANGE


def test_read_only_downgrade_does_not_apply_to_other_tools() -> None:
    other = spec(RiskLevel.DESTRUCTIVE, "other")

    assert classify_call(other, {"action": "read"}) is RiskLevel.DESTRUCTIVE


def test_approval_targets_flatten_deduplicate_and_ignore_unrelated_values() -> None:
    arguments: dict[str, Any] = {
        "paths": ["one", ["two", "one"], "", None],
        "path": "three",
        "url": "https://example.com",
        "enabled": False,
        "unrelated": "secret",
        "body": "not a target",
    }

    assert approval_targets(arguments) == (
        "paths: one",
        "paths: two",
        "path: three",
        "url: https://example.com",
        "enabled: False",
    )


def test_empty_arguments_have_no_targets() -> None:
    assert approval_targets({}) == ()


def test_workspace_claude_launch_is_state_change_but_arbitrary_command_is_destructive() -> None:
    workspace = spec(RiskLevel.DESTRUCTIVE, "workspace_setup")

    assert classify_call(workspace, {"path": "Desktop", "application": "claude"}) is RiskLevel.STATE_CHANGE
    assert classify_call(workspace, {"path": "Desktop"}) is RiskLevel.STATE_CHANGE
    assert classify_call(workspace, {"path": "Desktop", "command": "Remove-Item x"}) is RiskLevel.DESTRUCTIVE


def test_approval_gate_blocks_until_selected_items_are_resolved() -> None:
    gate = ApprovalGate()
    arguments = {"paths": ["safe.tmp", "important.docx"]}
    request = gate.submit(spec(RiskLevel.DESTRUCTIVE, "cleanup_files"), arguments)
    decisions = []

    waiter = threading.Thread(target=lambda: decisions.append(gate.wait(request, timeout=2)))
    waiter.start()
    time.sleep(0.05)
    assert waiter.is_alive()
    assert gate.resolve(request.request_id, True, ["safe.tmp"])
    waiter.join(timeout=1)

    assert not waiter.is_alive()
    assert decisions[0].approved
    assert arguments == {"paths": ["safe.tmp"]}
    assert not gate.resolve(request.request_id, True)


def test_approval_gate_timeout_fails_closed() -> None:
    gate = ApprovalGate()
    request = gate.submit(spec(RiskLevel.DESTRUCTIVE), {})

    decision = gate.wait(request, timeout=0.01)

    assert not decision.approved
    assert decision.reason == "Approval timed out"
