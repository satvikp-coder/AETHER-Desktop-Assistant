"""Thread-safe local GGUF model management and chat completion."""

from __future__ import annotations

import inspect
import io
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import jsonschema

from aether.core.config import Settings, app_data_dir
from aether.core.hardware import (
    HardwareInfo,
    ModelSelection,
    detect_hardware,
    select_model,
)


@dataclass(frozen=True, slots=True)
class DownloadProgress:
    """Progress emitted while Hugging Face retrieves a model artifact."""

    event: Literal["started", "downloading", "complete"]
    filename: str
    downloaded_bytes: int = 0
    total_bytes: int | None = None

    @property
    def fraction(self) -> float | None:
        if self.total_bytes is None or self.total_bytes <= 0:
            return None
        return min(1.0, max(0.0, self.downloaded_bytes / self.total_bytes))


ProgressCallback = Callable[[DownloadProgress], None]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A parsed OpenAI-compatible function call."""

    id: str
    name: str
    arguments: dict[str, Any]
    type: str = "function"
    raw_arguments: str = ""
    parse_error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "function": {
                "name": self.name,
                "arguments": self.raw_arguments or json.dumps(self.arguments),
            },
        }


@dataclass(slots=True)
class ModelResponse:
    """Normalized response consumed by the agent loop."""

    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, int] = field(default_factory=dict)


_DOWNLOAD_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_DOWNLOAD_LOCKS_GUARD = threading.Lock()


def _download_lock(repo_id: str, filename: str) -> threading.Lock:
    key = (repo_id, filename)
    with _DOWNLOAD_LOCKS_GUARD:
        return _DOWNLOAD_LOCKS.setdefault(key, threading.Lock())


def _member(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
                continue
            text = _member(item, "text")
            if text is not None:
                parts.append(str(text))
        return "".join(parts)
    return str(content)


def _parse_tool_call(value: Any, index: int) -> ToolCall:
    call_id = str(_member(value, "id") or f"call_{index}")
    call_type = str(_member(value, "type") or "function")
    function = _member(value, "function")
    if function is None:
        function = value
    name = str(_member(function, "name") or "").strip()
    if not name:
        raise ValueError(f"The model returned tool call {call_id!r} without a function name.")

    raw = _member(function, "arguments", {})
    if isinstance(raw, dict):
        arguments = raw
        raw_arguments = json.dumps(raw, ensure_ascii=False)
        return ToolCall(call_id, name, arguments, call_type, raw_arguments)
    if raw is None:
        return ToolCall(call_id, name, {}, call_type, "{}")
    if not isinstance(raw, str):
        raw = str(raw)

    try:
        parsed = json.loads(raw or "{}")
        if not isinstance(parsed, dict):
            raise ValueError("tool arguments must be a JSON object")
        return ToolCall(call_id, name, parsed, call_type, raw or "{}")
    except (json.JSONDecodeError, ValueError) as exc:
        # Preserve the model output for diagnostics while giving the agent a
        # consistently typed arguments mapping and an explicit parse failure.
        return ToolCall(call_id, name, {}, call_type, raw, str(exc))


def _normalize_response(response: Any) -> ModelResponse:
    choices = _member(response, "choices")
    if not isinstance(choices, Sequence) or isinstance(choices, (str, bytes)) or not choices:
        raise RuntimeError("llama.cpp returned a chat completion without any choices.")
    choice = choices[0]
    message = _member(choice, "message")
    if message is None:
        # Some llama.cpp builds return a text choice even for completion-style
        # calls.  Supporting it costs nothing and yields a useful response.
        text = _member(choice, "text")
        if text is None:
            raise RuntimeError("llama.cpp returned a choice without a message.")
        message = {"content": text}

    raw_calls = _member(message, "tool_calls") or []
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
        raise RuntimeError("llama.cpp returned an invalid tool_calls value.")
    calls = [_parse_tool_call(call, index) for index, call in enumerate(raw_calls)]

    finish = _member(choice, "finish_reason")
    raw_usage = _member(response, "usage") or {}
    usage: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = _member(raw_usage, key)
        if isinstance(value, int) and not isinstance(value, bool):
            usage[key] = value

    return ModelResponse(
        content=_content_text(_member(message, "content")),
        tool_calls=calls,
        finish_reason=str(finish) if finish is not None else None,
        usage=usage,
    )


class ModelManager:
    """Lazily download and run one local llama.cpp chat model.

    Loading and inference are serialized because a llama_cpp.Llama context is
    not safe for concurrent completion calls.  Hugging Face downloads also have
    a process-wide per-artifact lock, so multiple manager instances cannot
    redundantly retrieve the same file.
    """

    def __init__(
        self,
        settings: Settings,
        on_progress: ProgressCallback | None = None,
        *,
        hardware: HardwareInfo | None = None,
    ) -> None:
        self.settings = settings
        self._on_progress = on_progress
        self._hardware = hardware or detect_hardware()
        self._selection = select_model(settings, self._hardware)
        self._model_directory = app_data_dir() / "models" / "llm"
        self._cache_directory = app_data_dir() / "models" / "huggingface"
        self._llama: Any | None = None
        self._load_lock = threading.RLock()
        self._inference_lock = threading.Lock()

    @property
    def hardware(self) -> HardwareInfo:
        return self._hardware

    @property
    def hardware_info(self) -> HardwareInfo:
        return self._hardware

    @property
    def selection(self) -> ModelSelection:
        return self._selection

    @property
    def model_info(self) -> ModelSelection:
        return self._selection

    @property
    def is_loaded(self) -> bool:
        return self._llama is not None

    def _progress(
        self,
        event: Literal["started", "downloading", "complete"],
        downloaded: int = 0,
        total: int | None = None,
        filename: str | None = None,
    ) -> None:
        if self._on_progress is None:
            return
        try:
            self._on_progress(
                DownloadProgress(event, filename or self._selection.filename, downloaded, total)
            )
        except Exception:
            # UI/logging callbacks must not corrupt an otherwise valid download.
            return

    def _progress_tqdm_class(self, filename: str) -> type[Any] | None:
        if self._on_progress is None:
            return None
        try:
            from tqdm.auto import tqdm
        except ImportError:
            return None

        manager = self

        class ProgressTqdm(tqdm):  # type: ignore[misc, valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                # PyInstaller's windowed bootloader sets stdout/stderr to None.
                # tqdm otherwise crashes in print_status with NoneType.write.
                if kwargs.get("file") is None:
                    kwargs["file"] = io.StringIO()
                super().__init__(*args, **kwargs)

            def update(self, n: float = 1) -> bool | None:
                result = super().update(n)
                manager._progress(
                    "downloading",
                    int(self.n),
                    int(self.total) if self.total is not None else None,
                    filename,
                )
                return result

        return ProgressTqdm

    def _valid_cached_artifact(self, path: Path, filename: str) -> bool:
        """Reject empty/truncated cache files and invalid primary GGUF headers."""
        try:
            if not path.is_file() or path.stat().st_size < 8:
                return False
            if filename == self._selection.filename:
                with path.open("rb") as stream:
                    return stream.read(4) == b"GGUF"
            return True
        except OSError:
            return False

    def _ensure_artifact(self, filename: str) -> Path:
        """Download one GGUF shard, or return its validated cached copy."""
        target = self._model_directory / filename
        if self._valid_cached_artifact(target, filename):
            size = target.stat().st_size
            self._progress("complete", size, size, filename)
            return target
        if target.exists():
            quarantine = target.with_name(f"{target.name}.corrupt")
            quarantine.unlink(missing_ok=True)
            target.replace(quarantine)

        with _download_lock(self._selection.repo_id, filename):
            if self._valid_cached_artifact(target, filename):
                size = target.stat().st_size
                self._progress("complete", size, size, filename)
                return target
            try:
                from huggingface_hub import hf_hub_download
            except ImportError as exc:
                raise RuntimeError(
                    "Model downloads require the optional 'huggingface-hub' package."
                ) from exc

            target.parent.mkdir(parents=True, exist_ok=True)
            self._cache_directory.mkdir(parents=True, exist_ok=True)
            self._progress("started", filename=filename)
            kwargs: dict[str, Any] = {
                "repo_id": self._selection.repo_id,
                "filename": filename,
                "cache_dir": self._cache_directory,
                "local_dir": self._model_directory,
                "force_download": target.exists(),
            }
            if "tqdm_class" in inspect.signature(hf_hub_download).parameters:
                progress_class = self._progress_tqdm_class(filename)
                if progress_class is not None:
                    kwargs["tqdm_class"] = progress_class
            try:
                downloaded = hf_hub_download(**kwargs)
            except Exception as exc:
                raise RuntimeError(
                    f"Could not download {filename!r} from "
                    f"{self._selection.repo_id!r}: {exc}"
                ) from exc
            path = Path(downloaded).resolve()
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError(f"Hugging Face returned an invalid model file: {path}")
            size = path.stat().st_size
            self._progress("complete", size, size, filename)
            return path

    def ensure_model(self) -> Path:
        """Cache every required GGUF shard and return the first-shard load path."""
        first: Path | None = None
        for filename in self._selection.filenames:
            path = self._ensure_artifact(filename)
            if first is None:
                first = path
        if first is None:  # ModelSelection always has a primary filename.
            raise RuntimeError("The selected model has no downloadable artifacts.")
        return first

    @property
    def model_path(self) -> Path:
        return self.ensure_model()

    def _get_llama(self) -> Any:
        with self._load_lock:
            if self._llama is not None:
                return self._llama
            path = self.ensure_model()
            try:
                from llama_cpp import Llama
            except (ImportError, OSError) as exc:
                raise RuntimeError(
                    "Local inference requires the optional 'llama-cpp-python' package "
                    "with a backend matching this machine."
                ) from exc
            try:
                self._llama = Llama(
                    model_path=str(path),
                    n_ctx=self.settings.model_context,
                    n_threads=self.settings.model_threads,
                    n_gpu_layers=self._selection.gpu_layers,
                    verbose=False,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Could not load local model {path}: {exc}. Check the GGUF file, "
                    "available memory, and llama-cpp-python GPU backend."
                ) from exc
            return self._llama

    def load(self) -> None:
        """Eagerly initialize the model without performing inference."""
        self._get_llama()

    @staticmethod
    def _constrained_tool_schema(tools_schema: list[dict[str, Any]]) -> dict[str, Any]:
        """Build a disjoint tool/argument union for llama.cpp JSON grammars."""
        if not isinstance(tools_schema, list) or not tools_schema:
            raise ValueError("tools_schema must be a non-empty list of OpenAI-style tools.")

        alternatives: list[dict[str, Any]] = []
        names: set[str] = set()
        for index, tool in enumerate(tools_schema):
            if not isinstance(tool, dict) or tool.get("type") != "function":
                raise ValueError(f"Tool schema {index} must be an OpenAI function tool.")
            function = tool.get("function")
            if not isinstance(function, dict):
                raise ValueError(f"Tool schema {index} is missing its function object.")
            name = function.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"Tool schema {index} has no valid function name.")
            name = name.strip()
            if name in names:
                raise ValueError(f"Tool schema contains duplicate function name {name!r}.")
            names.add(name)
            parameters = function.get("parameters")
            if not isinstance(parameters, dict):
                raise ValueError(f"Parameters for tool {name!r} must be a JSON schema object.")
            description = function.get("description")
            if description is not None and not isinstance(description, str):
                raise ValueError(f"Description for tool {name!r} must be a string.")

            alternative: dict[str, Any] = {
                "type": "object",
                "properties": {
                    "name": {"const": name},
                    "arguments": parameters,
                },
                "required": ["name", "arguments"],
                "additionalProperties": False,
            }
            if description:
                alternative["description"] = description
            alternatives.append(alternative)

        schema: dict[str, Any] = {
            "type": "object",
            "anyOf": alternatives,
        }
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.SchemaError as exc:
            raise ValueError(f"Tool schemas cannot form a valid constrained JSON schema: {exc.message}") from exc
        return schema

    def _grammar_envelope_schema(self, tools_schema: list[dict[str, Any]]) -> dict[str, Any]:
        """Keep native grammar shallow; full argument validation happens afterward."""
        full_schema = self._constrained_tool_schema(tools_schema)
        names = [
            alternative["properties"]["name"]["const"]
            for alternative in full_schema["anyOf"]
        ]
        return {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": names},
                "arguments": {"type": "object"},
            },
            "required": ["name", "arguments"],
            "additionalProperties": False,
        }

    def generate_tool_call(
        self,
        messages: list[dict[str, Any]],
        tools_schema: list[dict[str, Any]],
    ) -> ToolCall:
        """Generate exactly one schema-valid local tool call, without cloud inference."""
        if not messages or not all(isinstance(message, dict) for message in messages):
            raise ValueError("messages must be a non-empty list of dictionaries.")
        schema = self._constrained_tool_schema(tools_schema)
        grammar_schema = self._grammar_envelope_schema(tools_schema)
        llama = self._get_llama()
        try:
            with self._inference_lock:
                response = llama.create_chat_completion(
                    messages=messages,
                    response_format={"type": "json_object", "schema": grammar_schema},
                )
        except Exception as exc:
            raise RuntimeError(f"Constrained local tool-call generation failed: {exc}") from exc

        content = _normalize_response(response).content.strip()
        if not content:
            raise RuntimeError("The local model returned an empty constrained tool call.")
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"The local model returned invalid JSON for a constrained tool call: {exc.msg}."
            ) from exc
        try:
            jsonschema.Draft202012Validator(schema).validate(parsed)
        except jsonschema.ValidationError as exc:
            location = "$" + "".join(
                f"[{part}]" if isinstance(part, int) else f".{part}"
                for part in exc.absolute_path
            )
            raise RuntimeError(
                f"The local model's tool call failed JSON schema validation at {location}: "
                f"{exc.message}"
            ) from exc

        # Validation above proves the envelope and selected function name.
        name = parsed["name"]
        arguments = parsed["arguments"]
        if not isinstance(arguments, dict):
            raise RuntimeError("The local model's tool arguments are not a JSON object.")
        return ToolCall(
            id="call_0",
            name=name,
            arguments=arguments,
            raw_arguments=json.dumps(arguments, ensure_ascii=False),
        )

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        """Run an agent chat completion with optional OpenAI-style tools."""
        if not messages or not all(isinstance(message, dict) for message in messages):
            raise ValueError("messages must be a non-empty list of dictionaries.")
        if tools is not None and not all(isinstance(tool, dict) for tool in tools):
            raise ValueError("tools must contain only OpenAI-style tool dictionaries.")

        llama = self._get_llama()
        kwargs: dict[str, Any] = {"messages": messages}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        try:
            with self._inference_lock:
                response = llama.create_chat_completion(**kwargs)
        except Exception as exc:
            raise RuntimeError(f"Local model completion failed: {exc}") from exc
        return _normalize_response(response)

    def unload(self) -> None:
        """Release the inference context; the downloaded GGUF remains cached."""
        with self._inference_lock, self._load_lock:
            self._llama = None
