from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError, URLError

import pytest

import aether.core.nim as nim_module
from aether.core.config import DEFAULT_NIM_MODEL, SUPPORTED_NIM_MODELS, Settings
from aether.core.credentials import (
    KEYRING_ACCOUNT,
    KEYRING_SERVICE,
    delete_nvidia_api_key,
    get_nvidia_api_key,
    save_nvidia_api_key,
)
from aether.core.nim import NIM_CHAT_COMPLETIONS_URL, NimModel


class FakeResponse:
    def __init__(
        self,
        payload: object,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
    ) -> None:
        self._body = raw if raw is not None else json.dumps(payload).encode("utf-8")
        self._status = status
        self.headers = headers or {}

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]

    def getcode(self) -> int:
        return self._status

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def completion_payload(content: str = "Cloud answer") -> dict[str, object]:
    return {
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


def consented_settings(**overrides: Any) -> Settings:
    return Settings(nim_cloud_consent=True, **overrides)


def test_request_body_headers_tools_and_response_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []
    timeouts = []
    tools = [
        {
            "type": "function",
            "function": {"name": "example", "parameters": {"type": "object"}},
        }
    ]
    payload = completion_payload("Working")
    payload["choices"][0]["message"]["tool_calls"] = [  # type: ignore[index]
        {
            "id": "call-1",
            "type": "function",
            "function": {"name": "example", "arguments": '{"value":2}'},
        }
    ]

    def fake_urlopen(request: Any, timeout: int) -> FakeResponse:
        requests.append(request)
        timeouts.append(timeout)
        return FakeResponse(payload)

    monkeypatch.setattr(nim_module, "urlopen", fake_urlopen)
    messages = [{"role": "user", "content": "Hello"}]
    response = NimModel(consented_settings(), api_key="nvapi-secret", max_tokens=123).complete(messages, tools)

    assert len(requests) == 1
    request = requests[0]
    assert request.full_url == NIM_CHAT_COMPLETIONS_URL
    assert request.method == "POST"
    assert request.get_header("Authorization") == "Bearer nvapi-secret"
    assert request.get_header("Content-type") == "application/json"
    assert timeouts == [30]
    body = json.loads(request.data)
    assert body == {
        "model": DEFAULT_NIM_MODEL,
        "messages": messages,
        "stream": False,
        "max_tokens": 123,
        "tools": tools,
        "tool_choice": "auto",
        "reasoning_effort": "none",
    }
    assert response.content == "Working"
    assert response.tool_calls[0].arguments == {"value": 2}
    assert response.usage == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}


def test_lightning_uses_its_specific_low_latency_control(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        nim_module,
        "urlopen",
        lambda request, timeout: captured.update(json.loads(request.data)) or FakeResponse(completion_payload()),
    )

    NimModel(
        consented_settings(nim_model="nvidia/nemotron-3.5-lightning-30b-a3b"),
        api_key="key",
    ).complete([{"role": "user", "content": "Hi"}])

    assert captured["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in captured


@pytest.mark.parametrize(
    "model",
    ["nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia/nemotron-3-ultra-550b-a55b"],
)
def test_super_and_ultra_send_only_supported_reasoning_control(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_urlopen(request: Any, timeout: int) -> FakeResponse:
        captured.update(json.loads(request.data))
        return FakeResponse(completion_payload())

    monkeypatch.setattr(nim_module, "urlopen", fake_urlopen)
    NimModel(consented_settings(nim_model=model), api_key="key").complete([{"role": "user", "content": "Hi"}])

    assert captured["reasoning_effort"] == "none"
    assert "chat_template_kwargs" not in captured
    assert "tools" not in captured
    assert "tool_choice" not in captured


@pytest.mark.parametrize(
    "settings",
    [Settings(), Settings(nim_cloud_consent=True, nim_enabled=False)],
)
def test_consent_and_enablement_gate_network(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("network must not be attempted")

    monkeypatch.setattr(nim_module, "urlopen", unexpected_network)
    with pytest.raises(RuntimeError, match="no cloud request was made"):
        NimModel(settings, api_key="key").complete([{"role": "user", "content": "Hi"}])


def test_missing_key_gates_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nim_module, "get_nvidia_api_key", lambda: None)
    monkeypatch.setattr(
        nim_module,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("network must not be attempted"),
    )

    with pytest.raises(RuntimeError, match="No NVIDIA API key"):
        NimModel(consented_settings()).complete([{"role": "user", "content": "Hi"}])


def http_error(status: int, detail: str = "temporary", retry_after: str | None = None) -> HTTPError:
    headers = {"Retry-After": retry_after} if retry_after is not None else None
    return HTTPError(
        NIM_CHAT_COMPLETIONS_URL,
        status,
        "status",
        headers,
        io.BytesIO(json.dumps({"error": {"message": detail}}).encode("utf-8")),
    )


def test_transient_status_retries_with_capped_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0
    sleeps: list[float] = []

    def fake_urlopen(request: Any, timeout: int) -> FakeResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise http_error(503, retry_after="30")
        return FakeResponse(completion_payload())

    monkeypatch.setattr(nim_module, "urlopen", fake_urlopen)
    response = NimModel(consented_settings(), api_key="key", sleep=sleeps.append).complete(
        [{"role": "user", "content": "Hi"}]
    )

    assert response.content == "Cloud answer"
    assert attempts == 2
    assert sleeps == [nim_module.MAX_RETRY_DELAY_SECONDS]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_and_auth_statuses_never_retry(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0
    sleeps: list[float] = []

    def fake_urlopen(request: Any, timeout: int) -> FakeResponse:
        nonlocal attempts
        attempts += 1
        raise http_error(status, "do not echo nvapi-secret")

    monkeypatch.setattr(nim_module, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError) as caught:
        NimModel(consented_settings(), api_key="nvapi-secret", sleep=sleeps.append).complete(
            [{"role": "user", "content": "Hi"}]
        )

    assert attempts == 1
    assert sleeps == []
    assert "nvapi-secret" not in str(caught.value)
    assert "[redacted]" in str(caught.value)


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_transient_status_retry_budget_is_bounded(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def fake_urlopen(request: Any, timeout: int) -> FakeResponse:
        nonlocal attempts
        attempts += 1
        raise http_error(status)

    monkeypatch.setattr(nim_module, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        NimModel(consented_settings(), api_key="key", max_retries=2, sleep=lambda delay: None).complete(
            [{"role": "user", "content": "Hi"}]
        )

    assert attempts == 3


def test_connection_failure_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def fake_urlopen(request: Any, timeout: int) -> FakeResponse:
        nonlocal attempts
        attempts += 1
        raise URLError("offline")

    monkeypatch.setattr(nim_module, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="Could not reach NVIDIA NIM"):
        NimModel(consented_settings(), api_key="key", sleep=lambda delay: None).complete(
            [{"role": "user", "content": "Hi"}]
        )
    assert attempts == 1


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"not-json", "invalid UTF-8 or JSON"),
        (b"[]", "not an object"),
        (b'{"choices":[]}', "invalid chat completion"),
        (b'{"choices":[{"message":{"content":""}}]}', "neither content nor tool calls"),
    ],
)
def test_invalid_response_content_is_reported(
    raw: bytes, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nim_module, "urlopen", lambda request, timeout: FakeResponse({}, raw=raw))
    with pytest.raises(RuntimeError, match=message):
        NimModel(consented_settings(), api_key="key").complete([{"role": "user", "content": "Hi"}])


def test_environment_key_priority_and_keyring_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = SimpleNamespace(get_password=lambda service, account: "keyring-key")
    monkeypatch.setattr("aether.core.credentials._keyring_backend", lambda: backend)
    monkeypatch.setenv("NVIDIA_API_KEY", "first-key")
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "second-key")
    assert get_nvidia_api_key() == "first-key"

    monkeypatch.delenv("NVIDIA_API_KEY")
    assert get_nvidia_api_key() == "second-key"

    monkeypatch.delenv("NVIDIA_NIM_API_KEY")
    assert get_nvidia_api_key() == "keyring-key"


def test_keyring_save_delete_and_idempotent_missing_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []

    class PasswordDeleteError(Exception):
        pass

    backend = SimpleNamespace(
        set_password=lambda *args: calls.append(("save", *args)),
        delete_password=lambda *args: calls.append(("delete", *args)),
        errors=SimpleNamespace(PasswordDeleteError=PasswordDeleteError),
    )
    monkeypatch.setattr("aether.core.credentials._keyring_backend", lambda: backend)

    save_nvidia_api_key("  nvapi-secret  ")
    delete_nvidia_api_key()
    assert calls == [
        ("save", KEYRING_SERVICE, KEYRING_ACCOUNT, "nvapi-secret"),
        ("delete", KEYRING_SERVICE, KEYRING_ACCOUNT),
    ]

    def missing(service: str, account: str) -> None:
        raise PasswordDeleteError("missing")

    backend.delete_password = missing
    delete_nvidia_api_key()


def test_model_and_token_validation() -> None:
    assert DEFAULT_NIM_MODEL in SUPPORTED_NIM_MODELS
    with pytest.raises(ValueError, match="max_tokens"):
        NimModel(consented_settings(), api_key="key", max_tokens=0)
    with pytest.raises(ValueError, match="max_retries"):
        NimModel(consented_settings(), api_key="key", max_retries=4)


def test_settings_json_contains_no_api_key_field(tmp_path: Path) -> None:
    path = Settings(nim_cloud_consent=True).save(tmp_path / "config.json")
    contents = path.read_text(encoding="utf-8")
    assert "api_key" not in contents
    assert "NVIDIA_API_KEY" not in contents
