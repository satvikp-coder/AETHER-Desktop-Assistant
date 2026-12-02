from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import aether.core.resilient_model as resilient_module
from aether.core.config import DEFAULT_NIM_MODEL, SUPPORTED_NIM_MODELS, Settings
from aether.core.model_manager import ModelResponse
from aether.core.nim import NimModel
from aether.core.resilient_model import ResilientModel


class FailingPrimary:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        self.calls += 1
        raise self.error


class SuccessfulPrimary:
    def __init__(self) -> None:
        self.calls = 0

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        self.calls += 1
        return ModelResponse("Local answer")


class RecordingBackup:
    def __init__(self, response: ModelResponse | None = None, error: Exception | None = None) -> None:
        self.response = response or ModelResponse("Cloud answer")
        self.error = error
        self.calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]] | None]] = []

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        self.calls.append((messages, tools))
        if self.error is not None:
            raise self.error
        return self.response


def cloud_settings(**overrides: Any) -> Settings:
    return Settings(nim_cloud_consent=True, **overrides)


def allow_key(monkeypatch: pytest.MonkeyPatch, key: str | None = "nvapi-secret") -> None:
    monkeypatch.setattr(resilient_module, "get_nvidia_api_key", lambda: key)


def test_voice_and_nim_defaults_are_backwards_compatible() -> None:
    settings = Settings()

    assert settings.voice_enabled is True
    assert settings.wake_word_enabled is True
    assert settings.nim_enabled is True
    assert settings.nim_model == DEFAULT_NIM_MODEL
    assert settings.nim_timeout_seconds == 30
    assert settings.nim_cloud_consent is False
    assert set(SUPPORTED_NIM_MODELS) == {
        "nvidia/nemotron-3.5-lightning-30b-a3b",
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "nvidia/nemotron-3-ultra-550b-a55b",
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"voice_enabled": 1},
        {"wake_word_enabled": "yes"},
        {"nim_enabled": 1},
        {"nim_cloud_consent": "yes"},
        {"nim_model": "unsupported/model"},
        {"nim_model": ""},
        {"nim_timeout_seconds": True},
        {"nim_timeout_seconds": 0},
        {"nim_timeout_seconds": 301},
    ],
)
def test_new_settings_are_validated(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Settings(**overrides).validate()  # type: ignore[arg-type]


def test_successful_local_completion_never_checks_or_uses_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = SuccessfulPrimary()
    backup = RecordingBackup()
    monkeypatch.setattr(
        resilient_module,
        "get_nvidia_api_key",
        lambda: pytest.fail("credential lookup is unnecessary for local success"),
    )
    model = ResilientModel(primary, cloud_settings(), nim_factory=lambda: backup)

    assert model.complete([{"role": "user", "content": "Hi"}]).content == "Local answer"
    assert primary.calls == 1
    assert backup.calls == []


def test_local_runtime_error_uses_consented_backup_and_emits_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allow_key(monkeypatch)
    primary = FailingPrimary(RuntimeError("GGUF could not load"))
    backup = RecordingBackup(ModelResponse("Backup answer"))
    events: list[tuple[str, str]] = []
    factory_calls = 0

    def factory() -> RecordingBackup:
        nonlocal factory_calls
        factory_calls += 1
        return backup

    model = ResilientModel(
        primary,
        cloud_settings(),
        nim_factory=factory,
        event_handler=lambda event, message: events.append((event, message)),
    )
    messages = [{"role": "user", "content": "Hi"}]
    tools = [{"type": "function", "function": {"name": "example"}}]

    assert model.complete(messages, tools).content == "Backup answer"
    assert backup.calls == [(messages, tools)]
    assert factory_calls == 1
    assert len(events) == 1
    assert events[0][0] == "warning"
    assert "explicit consent" in events[0][1]


@pytest.mark.parametrize(
    ("settings", "reason"),
    [
        (Settings(), "consent"),
        (Settings(nim_cloud_consent=True, nim_enabled=False), "disabled"),
    ],
)
def test_local_error_rethrows_with_remediation_when_cloud_is_not_allowed(
    settings: Settings,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_error = RuntimeError("local backend missing")
    backup = RecordingBackup()
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        resilient_module,
        "get_nvidia_api_key",
        lambda: pytest.fail("keyring must not be read before enablement and consent checks"),
    )
    model = ResilientModel(
        FailingPrimary(local_error),
        settings,
        nim_factory=lambda: backup,
        event_handler=lambda event, message: events.append((event, message)),
    )

    with pytest.raises(RuntimeError, match=reason) as caught:
        model.complete([{"role": "user", "content": "Hi"}])

    assert caught.value.__cause__ is local_error
    assert "GGUF download" in str(caught.value)
    assert "llama-cpp-python" in str(caught.value)
    assert backup.calls == []
    assert events == []


def test_local_error_without_key_does_not_use_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_key(monkeypatch, None)
    backup = RecordingBackup()
    model = ResilientModel(
        FailingPrimary(RuntimeError("out of memory")),
        cloud_settings(),
        nim_factory=lambda: backup,
    )

    with pytest.raises(RuntimeError, match="no NVIDIA API key") as caught:
        model.complete([{"role": "user", "content": "Hi"}])
    assert "available RAM/VRAM" in str(caught.value)
    assert backup.calls == []


def test_non_runtime_local_error_is_never_redirected(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_key(monkeypatch)
    error = ValueError("bad messages")
    backup = RecordingBackup()
    model = ResilientModel(FailingPrimary(error), cloud_settings(), nim_factory=lambda: backup)

    with pytest.raises(ValueError) as caught:
        model.complete([{"role": "user", "content": "Hi"}])
    assert caught.value is error
    assert backup.calls == []


def test_cloud_failure_preserves_local_context_and_remediation(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_key(monkeypatch)
    local_error = RuntimeError("local load failed")
    cloud_error = RuntimeError("cloud unavailable")
    backup = RecordingBackup(error=cloud_error)
    model = ResilientModel(
        FailingPrimary(local_error), cloud_settings(), nim_factory=lambda: backup, event_handler=lambda event, msg: None
    )

    with pytest.raises(RuntimeError, match="fallback also failed") as caught:
        model.complete([{"role": "user", "content": "Hi"}])
    assert "local load failed" in str(caught.value)
    assert "GGUF download" in str(caught.value)
    assert caught.value.__cause__ is cloud_error


def test_default_fallback_receives_already_resolved_key(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_key(monkeypatch, "resolved-secret")
    created: list[tuple[Settings, str]] = []
    backup = RecordingBackup()

    def factory(settings: Settings, *, api_key: str) -> RecordingBackup:
        created.append((settings, api_key))
        return backup

    monkeypatch.setattr(resilient_module, "NimModel", factory)
    settings = cloud_settings()
    model = ResilientModel(FailingPrimary(RuntimeError("local")), settings)

    assert model.complete([{"role": "user", "content": "Hi"}]).content == "Cloud answer"
    assert created == [(settings, "resolved-secret")]


def test_nim_can_be_returned_as_primary_after_preparation_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_key(monkeypatch)
    model = ResilientModel.create_nim_primary(cloud_settings())

    assert isinstance(model, NimModel)
    assert model.model == DEFAULT_NIM_MODEL


def test_nim_primary_helper_enforces_consent_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="consent"):
        ResilientModel.create_nim_primary(Settings())

    allow_key(monkeypatch, None)
    with pytest.raises(RuntimeError, match="API key"):
        ResilientModel.create_nim_primary(cloud_settings())


def test_settings_save_does_not_persist_secret(tmp_path: Path) -> None:
    secret = "nvapi-never-write-this"
    path = tmp_path / "config.json"
    ResilientModel.create_nim_primary(cloud_settings(), api_key=secret)
    cloud_settings().save(path)

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert secret not in path.read_text(encoding="utf-8")
    assert all("key" not in name.lower() for name in payload if name != "hotkey")
