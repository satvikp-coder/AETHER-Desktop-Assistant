from __future__ import annotations

from aether.core.self_test import run_self_test


def test_offline_self_test_covers_runtime_safety_and_schemas() -> None:
    result = run_self_test(require_voice=False, require_dependencies=False)

    assert result["status"] == "ok", result
    assert result["network_used"] is False
    assert result["models_loaded"] is False
    assert result["audio_device_opened"] is False
    names = {item["name"] for item in result["checks"]}
    assert {
        "hardware_detection",
        "tool_registry",
        "config_roundtrip",
        "schema_tool_call",
        "destructive_denial",
        "import:llama_cpp",
    } <= names
    assert all(item["passed"] for item in result["checks"])
