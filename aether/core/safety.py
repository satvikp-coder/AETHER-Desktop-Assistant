"""Central authorization policy for every tool invocation.

No tool can bypass this policy through the agent: classification and approval happen
immediately before registry dispatch, and every destructive call is denied unless
the current user explicitly approves that exact invocation.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from aether.core.contracts import (
    ApprovalRequest,
    ConfirmationHandler,
    RiskLevel,
    Settings,
    ToolResult,
)
from aether.core.registry import ToolSpec

# Some tools expose both read and write operations through one schema. Their
# registry risk is intentionally conservative; this table restores accurate
# per-call classification without ever lowering a destructive operation.
_READ_ONLY_CALLS: dict[str, tuple[tuple[str, Any], ...]] = {
    "clipboard": (("action", "read"),),
}

_TARGET_KEYS = (
    "paths",
    "path",
    "to",
    "subject_contains",
    "profile",
    "url",
    "query",
    "application",
    "command",
    "name",
    "enabled",
)


def classify_call(spec: ToolSpec, arguments: dict[str, Any]) -> RiskLevel:
    """Return the effective risk for one concrete call, not just its tool type."""
    expected = _READ_ONLY_CALLS.get(spec.name)
    if expected and all(arguments.get(key) == value for key, value in expected):
        return RiskLevel.READ_ONLY
    if spec.name == "workspace_setup":
        application = str(arguments.get("application") or "").strip().casefold()
        command = str(arguments.get("command") or "").strip()
        if not command and application in {"", "claude"}:
            return RiskLevel.STATE_CHANGE
    return spec.risk


def _flatten(value: Any) -> Iterable[str]:
    if isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _flatten(item)
    elif value is not None and value != "":
        yield str(value)


def approval_targets(arguments: dict[str, Any]) -> tuple[str, ...]:
    """Extract human-readable exact targets while retaining full JSON separately."""
    targets: list[str] = []
    for key in _TARGET_KEYS:
        if key not in arguments:
            continue
        for value in _flatten(arguments[key]):
            label = f"{key}: {value}"
            if label not in targets:
                targets.append(label)
    return tuple(targets)


@dataclass(frozen=True)
class ApprovalDecision:
    approved: bool
    selected_items: tuple[str, ...] = ()
    reason: str = ""


@dataclass
class _PendingApproval:
    request: ApprovalRequest
    event: threading.Event = field(default_factory=threading.Event)
    decision: ApprovalDecision = field(default_factory=lambda: ApprovalDecision(False, reason="Unresolved approval"))


class ApprovalGate:
    """Thread-safe UI-independent approval transport.

    A UI calls :meth:`resolve` from its signal handler while the agent thread is
    blocked in :meth:`wait`. Selected cleanup paths replace only the live call's
    path list; no global or future approval is stored.
    """

    def __init__(self) -> None:
        self._pending: dict[str, _PendingApproval] = {}
        self._lock = threading.RLock()

    def submit(self, spec: ToolSpec, arguments: dict[str, Any]) -> ApprovalRequest:
        request = ApprovalRequest(
            tool_name=spec.name,
            description=f"Approval required for {spec.name} ({spec.risk.value}).",
            arguments=arguments,
            targets=approval_targets(arguments),
            risk=spec.risk,
        )
        with self._lock:
            self._pending[request.request_id] = _PendingApproval(request)
        return request

    def wait(self, request: ApprovalRequest, timeout: float | None = None) -> ApprovalDecision:
        with self._lock:
            pending = self._pending[request.request_id]
        if not pending.event.wait(timeout):
            self.resolve(request.request_id, False, reason="Approval timed out")
        with self._lock:
            resolved = self._pending.pop(request.request_id)
        if resolved.decision.approved and resolved.decision.selected_items:
            request.arguments["paths"] = list(resolved.decision.selected_items)
        return resolved.decision

    def resolve(
        self,
        request_id: str,
        approved: bool,
        selected_items: Iterable[str] = (),
        reason: str = "",
    ) -> bool:
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.event.is_set():
                return False
            items = tuple(str(item) for item in selected_items)
            pending.decision = ApprovalDecision(approved, items, reason)
            pending.event.set()
            return True


class SafetyPolicy:
    def __init__(
        self,
        settings: Settings,
        confirmation_handler: ConfirmationHandler | None = None,
    ) -> None:
        self.settings = settings
        self._confirm = confirmation_handler

    def authorize(self, spec: ToolSpec, arguments: dict[str, Any]) -> ToolResult | None:
        """Return a denial result, or None when dispatch is authorized."""
        risk = classify_call(spec, arguments)
        requires_confirmation = risk is RiskLevel.DESTRUCTIVE or (
            risk is RiskLevel.STATE_CHANGE
            and self.settings.confirm_state_changes
            and not self.settings.auto_approve_state_changes
        )
        if not requires_confirmation:
            return None
        request = ApprovalRequest(
            tool_name=spec.name,
            description=(
                f"AETHER requests approval to run {spec.name} ({risk.value}). "
                "This approval applies once, to exactly the arguments shown."
            ),
            arguments=dict(arguments),
            targets=approval_targets(arguments),
            risk=risk,
        )
        if self._confirm is None:
            return ToolResult.failure(
                f"Approval denied: {spec.name} is {risk.value} and no confirmation interface is available.",
                error="approval_unavailable",
                risk=risk.value,
            )
        try:
            approved = self._confirm(request)
        except Exception as exc:
            return ToolResult.failure(
                f"Approval denied because the confirmation interface failed: {exc}",
                error="approval_failed",
                risk=risk.value,
            )
        if not approved:
            return ToolResult.failure(
                f"The user denied {spec.name}; no action was executed.",
                error="approval_denied",
                risk=risk.value,
            )
        # Confirmation UIs may narrow selected paths or edit an email draft. The
        # approved mapping becomes the actual invocation; nothing unreviewed is
        # merged back into it.
        arguments.clear()
        arguments.update(request.arguments)
        return None
