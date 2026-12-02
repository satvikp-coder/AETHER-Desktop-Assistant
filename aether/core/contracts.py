"""Shared typed contracts used by the agent, tools, and UI."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from aether.core.config import Settings


class RiskLevel(str, Enum):
    READ_ONLY = "READ_ONLY"
    STATE_CHANGE = "STATE_CHANGE"
    DESTRUCTIVE = "DESTRUCTIVE"


@dataclass(frozen=True)
class ApprovalRequest:
    tool_name: str
    description: str
    arguments: dict[str, Any]
    targets: tuple[str, ...]
    risk: RiskLevel
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class ToolResult:
    success: bool
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @classmethod
    def failure(cls, message: str, *, error: str | None = None, **data: Any) -> ToolResult:
        return cls(success=False, message=message, data=data, error=error or message)

    def as_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "message": self.message,
            "data": self.data,
            "error": self.error,
        }


EventHandler = Callable[[str, str], None]
ConfirmationHandler = Callable[[ApprovalRequest], bool]


@dataclass
class ToolContext:
    settings: Settings
    confirm: ConfirmationHandler
    emit: EventHandler = lambda event, message: None

    def log(self, message: str, event: str = "status") -> None:
        self.emit(event, message)
