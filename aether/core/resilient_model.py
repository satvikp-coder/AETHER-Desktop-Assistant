"""Local-first model wrapper with explicit, consent-gated NVIDIA fallback."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from aether.core.config import Settings
from aether.core.contracts import EventHandler
from aether.core.credentials import get_nvidia_api_key
from aether.core.model_manager import ModelResponse
from aether.core.nim import NimModel

LOCAL_MODEL_REMEDIATION = (
    "For local inference, check the GGUF download, available RAM/VRAM, and the "
    "llama-cpp-python installation and GPU backend."
)


class CompletionModel(Protocol):
    """The completion interface shared by local, cloud, and resilient models."""

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse: ...


NimFactory = Callable[[], CompletionModel]


def _cloud_credential(settings: Settings) -> tuple[str | None, str | None]:
    """Resolve a key only after enablement and consent, or return the blocker."""
    settings.validate()
    if not settings.nim_enabled:
        return None, "NVIDIA NIM fallback is disabled in Settings."
    if not settings.nim_cloud_consent:
        return None, "explicit NVIDIA cloud consent has not been granted."
    api_key = get_nvidia_api_key()
    if not api_key:
        return None, (
            "no NVIDIA API key is available; set NVIDIA_API_KEY or NVIDIA_NIM_API_KEY "
            "or save a key in the OS keyring."
        )
    return api_key, None


class ResilientModel:
    """Try local inference first and fall back only after a local RuntimeError."""

    def __init__(
        self,
        primary: CompletionModel,
        settings: Settings,
        nim_factory: NimFactory | None = None,
        event_handler: EventHandler | None = None,
    ) -> None:
        self.primary = primary
        self.settings = settings
        self._nim_factory = nim_factory
        self._event_handler = event_handler or (lambda event, message: None)
        self._backup: CompletionModel | None = None

    @staticmethod
    def create_nim_primary(settings: Settings, *, api_key: str | None = None) -> NimModel:
        """Build a cloud primary after local preparation fails, with the same gates.

        This method performs no request itself. The returned object implements
        ``complete()`` directly, so a UI adapter can return it from preparation.
        """
        settings.validate()
        if not settings.nim_enabled:
            raise RuntimeError("NVIDIA NIM cannot be used while it is disabled in Settings.")
        if not settings.nim_cloud_consent:
            raise RuntimeError("NVIDIA NIM cannot be used without explicit cloud consent.")
        resolved_key = api_key.strip() if isinstance(api_key, str) else get_nvidia_api_key()
        if not resolved_key:
            raise RuntimeError(
                "NVIDIA NIM cannot be used without an API key; set NVIDIA_API_KEY or "
                "NVIDIA_NIM_API_KEY or save a key in the OS keyring."
            )
        return NimModel(settings, api_key=resolved_key)

    def _emit(self, event: str, message: str) -> None:
        try:
            self._event_handler(event, message)
        except Exception:
            return

    def _get_backup(self, api_key: str) -> CompletionModel:
        if self._backup is None:
            self._backup = (
                self._nim_factory()
                if self._nim_factory is not None
                else NimModel(self.settings, api_key=api_key)
            )
        return self._backup

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        try:
            return self.primary.complete(messages, tools)
        except RuntimeError as local_error:
            api_key, blocker = _cloud_credential(self.settings)
            if blocker is not None:
                raise RuntimeError(
                    f"Local model completion failed: {local_error} {LOCAL_MODEL_REMEDIATION} "
                    f"NVIDIA cloud fallback was not used because {blocker}"
                ) from local_error

            self._emit(
                "warning",
                "Local model inference failed; using NVIDIA NIM cloud fallback with your explicit consent.",
            )
            try:
                if api_key is None:
                    raise RuntimeError("NVIDIA NIM credential validation failed unexpectedly.")
                return self._get_backup(api_key).complete(messages, tools)
            except Exception as cloud_error:
                raise RuntimeError(
                    f"Local model completion failed: {local_error} "
                    f"NVIDIA NIM fallback also failed: {cloud_error}. {LOCAL_MODEL_REMEDIATION}"
                ) from cloud_error


__all__ = [
    "LOCAL_MODEL_REMEDIATION",
    "CompletionModel",
    "NimFactory",
    "ResilientModel",
]
