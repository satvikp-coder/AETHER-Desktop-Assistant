from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from aether.core.config import Settings
from aether.core.hardware import HardwareInfo
from aether.core.model_manager import (
    DownloadProgress,
    ModelManager,
    ModelResponse,
    ToolCall,
    _content_text,
    _normalize_response,
    _parse_tool_call,
)


def test_normalize_response_parses_content_tool_calls_finish_and_usage() -> None:
    response = {
        "choices": [
            {
                "message": {
                    "content": "Working",
                    "tool_calls": [
                        {
                            "id": "abc",
                            "type": "function",
                            "function": {
                                "name": " cleanup_files ",
                                "arguments": '{"paths":["C:/tmp/a"],"permanent":false}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "total_tokens": 14,
            "ignored": 99,
        },
    }

    normalized = _normalize_response(response)

    assert isinstance(normalized, ModelResponse)
    assert normalized.content == "Working"
    assert normalized.finish_reason == "tool_calls"
    assert normalized.usage == {
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "total_tokens": 14,
    }
    assert len(normalized.tool_calls) == 1
    call = normalized.tool_calls[0]
    assert call.id == "abc"
    assert call.name == "cleanup_files"
    assert call.arguments == {"paths": ["C:/tmp/a"], "permanent": False}
    assert call.parse_error is None
    assert call.as_dict()["function"]["arguments"] == response["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]


def test_normalize_response_accepts_object_based_llama_results() -> None:
    function = SimpleNamespace(name="list_applications", arguments={})
    raw_call = SimpleNamespace(id=None, type=None, function=function)
    message = SimpleNamespace(content=None, tool_calls=[raw_call])
    choice = SimpleNamespace(message=message, finish_reason=None)
    response = SimpleNamespace(
        choices=[choice],
        usage=SimpleNamespace(prompt_tokens=True, completion_tokens=3, total_tokens=None),
    )

    normalized = _normalize_response(response)

    assert normalized.content == ""
    assert normalized.tool_calls[0].id == "call_0"
    assert normalized.tool_calls[0].type == "function"
    assert normalized.tool_calls[0].arguments == {}
    assert normalized.usage == {"completion_tokens": 3}


def test_content_text_combines_string_mapping_and_object_parts() -> None:
    parts = [
        "plain",
        {"text": " mapping"},
        SimpleNamespace(text=" object"),
        {"type": "image", "ignored": True},
    ]

    assert _content_text(parts) == "plain mapping object"
    assert _content_text(None) == ""
    assert _content_text(42) == "42"


def test_normalize_response_supports_completion_style_text_choice() -> None:
    normalized = _normalize_response({"choices": [{"text": "Hello", "finish_reason": "stop"}]})

    assert normalized.content == "Hello"
    assert normalized.tool_calls == []
    assert normalized.finish_reason == "stop"


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({}, "without any choices"),
        ({"choices": []}, "without any choices"),
        ({"choices": [{}]}, "without a message"),
        ({"choices": [{"message": {"tool_calls": "bad"}}]}, "invalid tool_calls"),
    ],
)
def test_normalize_response_rejects_malformed_shapes(
    response: object, message: str
) -> None:
    with pytest.raises(RuntimeError, match=message):
        _normalize_response(response)


@pytest.mark.parametrize(
    ("raw", "expected", "raw_text"),
    [
        ({"path": "/tmp/a"}, {"path": "/tmp/a"}, '{"path": "/tmp/a"}'),
        (None, {}, "{}"),
        ("", {}, "{}"),
        (' {"value": 2} ', {"value": 2}, ' {"value": 2} '),
    ],
)
def test_parse_tool_call_accepts_valid_argument_representations(
    raw: object, expected: dict[str, object], raw_text: str
) -> None:
    call = _parse_tool_call(
        {"id": "id", "function": {"name": "example", "arguments": raw}}, 0
    )

    assert call.arguments == expected
    assert call.raw_arguments == raw_text
    assert call.parse_error is None


@pytest.mark.parametrize("raw", ["{broken", "[]", '"text"', "null"])
def test_parse_tool_call_preserves_malformed_or_non_object_json(raw: str) -> None:
    call = _parse_tool_call(
        {"id": "bad", "function": {"name": "example", "arguments": raw}}, 0
    )

    assert call.arguments == {}
    assert call.raw_arguments == raw
    assert call.parse_error
    assert call.as_dict()["function"]["arguments"] == raw


def test_parse_tool_call_requires_a_function_name() -> None:
    with pytest.raises(ValueError, match="without a function name"):
        _parse_tool_call({"id": "unnamed", "function": {"arguments": {}}}, 0)


def test_tool_call_as_dict_uses_compact_json_when_no_raw_arguments_exist() -> None:
    call = ToolCall("one", "example", {"unicode": "雪"})

    payload = call.as_dict()

    assert payload["type"] == "function"
    assert json.loads(payload["function"]["arguments"]) == {"unicode": "雪"}


@pytest.mark.parametrize(
    ("downloaded", "total", "expected"),
    [(0, 100, 0.0), (25, 100, 0.25), (200, 100, 1.0), (-5, 100, 0.0), (1, 0, None), (1, None, None)],
)
def test_download_progress_fraction_is_bounded(
    downloaded: int, total: int | None, expected: float | None
) -> None:
    progress = DownloadProgress("downloading", "model.gguf", downloaded, total)

    assert progress.fraction == expected


def test_generate_tool_call_uses_and_validates_json_schema() -> None:
    manager = ModelManager(
        Settings(),
        hardware=HardwareInfo(8, 6, 4),
    )
    captured = {}

    class FakeLlama:
        def create_chat_completion(self, **kwargs):
            captured.update(kwargs)
            return {"choices": [{"message": {"content": '{"name":"open_folder","arguments":{"path":"Desktop"}}'}}]}

    manager._llama = FakeLlama()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "open_folder",
                "description": "Open a folder",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        }
    ]

    call = manager.generate_tool_call([{"role": "user", "content": "Open Desktop"}], tools)

    assert call.name == "open_folder"
    assert call.arguments == {"path": "Desktop"}
    response_format = captured["response_format"]
    assert response_format["type"] == "json_object"
    assert response_format["schema"]["properties"]["name"]["enum"] == ["open_folder"]
    assert response_format["schema"]["additionalProperties"] is False


def test_progress_bar_survives_windowed_none_standard_streams() -> None:
    manager = ModelManager(Settings(), on_progress=lambda update: None, hardware=HardwareInfo(8, 6, 4))
    progress_type = manager._progress_tqdm_class("model.gguf")
    assert progress_type is not None
    import sys

    stdout, stderr = sys.stdout, sys.stderr
    try:
        sys.stdout = None
        sys.stderr = None
        progress = progress_type(total=10, file=None)
        progress.update(5)
        progress.close()
    finally:
        sys.stdout, sys.stderr = stdout, stderr

    assert progress.n == 5


def test_invalid_primary_gguf_cache_is_quarantined_and_redownloaded(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AETHER_DATA_DIR", str(tmp_path))
    manager = ModelManager(Settings(), hardware=HardwareInfo(8, 6, 4))
    target = manager._model_directory / manager.selection.filename
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    hub = ModuleType("huggingface_hub")

    def fake_download(*, local_dir, filename: str, **kwargs):
        path = local_dir / filename
        path.write_bytes(b"GGUF-valid-download")
        return str(path)

    hub.hf_hub_download = fake_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)

    assert manager.ensure_model() == target
    assert target.read_bytes().startswith(b"GGUF")
    assert target.with_name(f"{target.name}.corrupt").read_bytes() == b"x"


def test_pro_model_downloads_all_gguf_shards_and_returns_first(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AETHER_DATA_DIR", str(tmp_path))
    downloaded: list[str] = []
    hub = ModuleType("huggingface_hub")

    def fake_download(*, repo_id: str, filename: str, local_dir, **kwargs):
        assert repo_id == "Qwen/Qwen2.5-7B-Instruct-GGUF"
        downloaded.append(filename)
        target = local_dir / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"GGUF" + filename.encode("ascii"))
        return str(target)

    hub.hf_hub_download = fake_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    hardware = HardwareInfo(16, 12, 8, "CUDA GPU", 8, "cuda")
    manager = ModelManager(Settings(), hardware=hardware)

    first = manager.ensure_model()

    assert downloaded == [
        "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
        "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
    ]
    assert first.name.endswith("00001-of-00002.gguf")
    assert first.is_file()
    assert (first.parent / downloaded[1]).is_file()
    # A second preparation uses both cached shards without another Hub request.
    assert manager.ensure_model() == first
    assert len(downloaded) == 2
