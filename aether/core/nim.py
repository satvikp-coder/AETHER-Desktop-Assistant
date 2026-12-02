"""Consent-gated NVIDIA NIM chat completions using only the standard library."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from aether.core.config import SUPPORTED_NIM_MODELS, Settings
from aether.core.credentials import get_nvidia_api_key
from aether.core.model_manager import ModelResponse, _normalize_response

NIM_CHAT_COMPLETIONS_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
DEFAULT_MAX_TOKENS = 4096
DEFAULT_MAX_RETRIES = 2
MAX_RETRY_DELAY_SECONDS = 2.0
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_ERROR_DETAIL_CHARS = 512
_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})
_LIGHTNING_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
_MAX_TOKENS_BY_MODEL = {
    _LIGHTNING_MODEL: 16_384,
    "nvidia/nemotron-3.5-super-vl-120b-a12b": 131_072,
    "nvidia/nemotron-3-ultra-550b-a55b": 32_768,
}
_SUPER_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
_ULTRA_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"


class NimModel:
    """OpenAI-compatible hosted inference with bounded output and safe retries.

    Construction performs no network or keyring access. Every completion checks
    that NIM is enabled and the user has explicitly consented to cloud inference.
    """

    def __init__(
        self,
        settings: Settings,
        api_key: str | None = None,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        settings.validate()
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
            raise ValueError("max_tokens must be an integer.")
        maximum_tokens = _MAX_TOKENS_BY_MODEL[settings.nim_model]
        if not 1 <= max_tokens <= maximum_tokens:
            raise ValueError(f"max_tokens must be between 1 and {maximum_tokens} for {settings.nim_model}.")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not 0 <= max_retries <= 3:
            raise ValueError("max_retries must be an integer between 0 and 3.")
        if api_key is not None and not isinstance(api_key, str):
            raise ValueError("api_key must be a string or null.")

        self.settings = settings
        self.model = settings.nim_model
        self.timeout_seconds = settings.nim_timeout_seconds
        self.max_tokens = max_tokens
        self.max_retries = max_retries
        self._api_key = api_key.strip() if api_key is not None else None
        self._sleep = sleep or time.sleep

    def _credential(self) -> str:
        if not self.settings.nim_enabled:
            raise RuntimeError("NVIDIA NIM is disabled in Settings; no cloud request was made.")
        if not self.settings.nim_cloud_consent:
            raise RuntimeError(
                "NVIDIA cloud inference requires explicit consent in Settings; no cloud request was made."
            )
        api_key = self._api_key or get_nvidia_api_key()
        if not api_key:
            raise RuntimeError(
                "No NVIDIA API key is available. Set NVIDIA_API_KEY or NVIDIA_NIM_API_KEY, "
                "or save a key in the OS keyring."
            )
        return api_key

    def _payload(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "max_tokens": self.max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        # These controls are model-specific; do not send unsupported fields.
        if self.model == _LIGHTNING_MODEL:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        elif self.model in {_SUPER_MODEL, _ULTRA_MODEL}:
            payload["reasoning_effort"] = "none"
        return payload

    def _redact(self, text: str) -> str:
        api_key = self._api_key
        if api_key:
            text = text.replace(api_key, "[redacted]")
        return " ".join(text.split())[:_MAX_ERROR_DETAIL_CHARS]

    @staticmethod
    def _error_detail(body: bytes) -> str:
        text = body.decode("utf-8", errors="replace").strip()
        if not text:
            return ""
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                return error["message"]
            if isinstance(error, str):
                return error
            for key in ("message", "detail"):
                if isinstance(payload.get(key), str):
                    return payload[key]
        return text

    def _send_once(self, request: Request) -> tuple[int, bytes, str | None]:
        """Return status/body/retry header for both normal and HTTPError responses."""
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
                status = response.getcode() or 200
                headers = getattr(response, "headers", None)
                retry_after = headers.get("Retry-After") if headers is not None else None
                return int(status), body, retry_after
        except HTTPError as exc:
            try:
                body = exc.read(_MAX_RESPONSE_BYTES + 1)
                retry_after = exc.headers.get("Retry-After") if exc.headers is not None else None
                return exc.code, body, retry_after
            finally:
                exc.close()

    def _retry_delay(self, attempt: int, retry_after: str | None) -> float:
        delay = min(MAX_RETRY_DELAY_SECONDS, 0.25 * (2**attempt))
        if retry_after is None:
            return delay
        try:
            requested = float(retry_after.strip())
        except (AttributeError, ValueError):
            return delay
        if requested < 0:
            return 0.0
        return min(MAX_RETRY_DELAY_SECONDS, requested)

    def _status_error(self, status: int, detail: str) -> RuntimeError:
        safe_detail = self._redact(detail)
        suffix = f" Service response: {safe_detail}" if safe_detail else ""
        if status in {401, 403}:
            message = "NVIDIA NIM authentication failed. Check the NVIDIA API key and its access."
        elif status == 404:
            message = f"NVIDIA NIM model {self.model!r} was not found or is not enabled for this account."
        elif status == 429:
            message = "NVIDIA NIM rate limit persisted after bounded retries. Try again later."
        elif status in _TRANSIENT_STATUSES:
            message = "NVIDIA NIM remained temporarily unavailable after bounded retries."
        else:
            message = "NVIDIA NIM rejected the chat completion request."
        return RuntimeError(f"{message} (HTTP {status}).{suffix}")

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        """Run one consented cloud completion; only transient HTTP statuses retry."""
        if not messages or not all(isinstance(message, dict) for message in messages):
            raise ValueError("messages must be a non-empty list of dictionaries.")
        if tools is not None and not all(isinstance(tool, dict) for tool in tools):
            raise ValueError("tools must contain only OpenAI-style tool dictionaries.")
        api_key = self._credential()
        # Retain only in memory so even a malicious echoed key is redacted from
        # HTTP errors; it is never serialized into settings or log messages.
        self._api_key = api_key
        body = json.dumps(self._payload(messages, tools), ensure_ascii=False).encode("utf-8")
        request = Request(
            NIM_CHAT_COMPLETIONS_URL,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            for attempt in range(self.max_retries + 1):
                status, response_body, retry_after = self._send_once(request)
                if status == 200:
                    break
                detail = self._error_detail(response_body)
                if status in _TRANSIENT_STATUSES and attempt < self.max_retries:
                    self._sleep(self._retry_delay(attempt, retry_after))
                    continue
                raise self._status_error(status, detail)
            else:  # The loop always breaks or raises; this guards future edits.
                raise RuntimeError("NVIDIA NIM did not produce a response.")
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            # Timeouts and connection failures are not status-safe automatic
            # retries: the server may already have accepted the completion.
            detail = self._redact(str(exc))
            raise RuntimeError(f"Could not reach NVIDIA NIM: {detail or type(exc).__name__}") from exc

        if len(response_body) > _MAX_RESPONSE_BYTES:
            raise RuntimeError("NVIDIA NIM returned a response larger than the 8 MiB safety limit.")
        try:
            text = response_body.decode("utf-8")
            payload = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("NVIDIA NIM returned invalid UTF-8 or JSON.") from exc
        if not isinstance(payload, Mapping):
            raise RuntimeError("NVIDIA NIM returned a JSON response that was not an object.")
        try:
            response = _normalize_response(payload)
        except (RuntimeError, TypeError, ValueError) as exc:
            raise RuntimeError(f"NVIDIA NIM returned an invalid chat completion: {exc}") from exc
        if not response.content.strip() and not response.tool_calls:
            raise RuntimeError("NVIDIA NIM returned neither content nor tool calls.")
        return response


__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_MAX_TOKENS",
    "NIM_CHAT_COMPLETIONS_URL",
    "SUPPORTED_NIM_MODELS",
    "NimModel",
]
