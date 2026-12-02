"""Shared, side-effect-free fixtures for the AETHER test suite."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from aether.core.config import Settings
from aether.core.contracts import ToolContext


@pytest.fixture
def settings() -> Settings:
    """Return independent defaults; tests never load the user's real settings."""
    return Settings()


@pytest.fixture
def make_context() -> Callable[..., ToolContext]:
    """Build contexts with inert logging and explicit test-controlled approval."""

    def factory(
        settings: Settings | None = None,
        confirm: Callable[..., bool] | None = None,
        events: list[tuple[str, str]] | None = None,
    ) -> ToolContext:
        event_log = events if events is not None else []
        return ToolContext(
            settings=settings or Settings(),
            confirm=confirm or (lambda request: False),
            emit=lambda event, message: event_log.append((event, message)),
        )

    return factory
