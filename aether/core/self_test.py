"""Offline executable self-verification with structured, non-sensitive results."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from aether import __version__
from aether.core.config import Settings
from aether.core.contracts import RiskLevel, ToolResult
from aether.core.hardware import detect_hardware
from aether.core.model_manager import ModelManager
from aether.core.registry import ToolRegistry, object_schema
from aether.core.safety import SafetyPolicy
from aether.tools import register_all_tools


def run_self_test(*, require_voice: bool = False, require_dependencies: bool = True) -> dict[str, Any]:
    """Run deterministic checks without network, models, audio, or tool execution."""
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    try:
        hardware = detect_hardware()
        check(
            "hardware_detection",
            hardware.total_ram_gb > 0 and hardware.cpu_threads > 0,
            f"{hardware.total_ram_gb:.2f} GiB RAM, {hardware.cpu_threads} threads, {hardware.gpu_backend}",
        )
    except Exception as exc:
        check("hardware_detection", False, f"{type(exc).__name__}: {exc}")

    try:
        registry = ToolRegistry()
        register_all_tools(registry)
        check("tool_registry", len(registry) == 30, f"{len(registry)} strict tools registered")
    except Exception as exc:
        check("tool_registry", False, f"{type(exc).__name__}: {exc}")

    try:
        with tempfile.TemporaryDirectory(prefix="aether-self-test-") as directory:
            path = Path(directory) / "config.json"
            expected = Settings(model_context=2048, voice_enabled=False, wake_word_enabled=False)
            expected.save(path)
            loaded = Settings.load(path)
            check("config_roundtrip", loaded == expected, str(path))
    except Exception as exc:
        check("config_roundtrip", False, f"{type(exc).__name__}: {exc}")

    try:
        manager = ModelManager(Settings())

        class SchemaLlama:
            def create_chat_completion(self, **kwargs: Any) -> dict[str, Any]:
                return {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"name": "get_system_health", "arguments": {}}
                                )
                            }
                        }
                    ]
                }

        manager._llama = SchemaLlama()
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_system_health",
                    "parameters": object_schema(),
                },
            }
        ]
        call = manager.generate_tool_call([{"role": "user", "content": "Health?"}], tools)
        check("schema_tool_call", call.name == "get_system_health" and call.arguments == {}, call.name)
    except Exception as exc:
        check("schema_tool_call", False, f"{type(exc).__name__}: {exc}")

    try:
        executed = False

        def destructive(**kwargs: Any) -> ToolResult:
            nonlocal executed
            executed = True
            return ToolResult(True, "must not execute")

        spec = ToolRegistry()
        spec.register("test_delete", "Test-only destructive action", object_schema(), destructive, RiskLevel.DESTRUCTIVE)
        denial = SafetyPolicy(Settings(), lambda request: False).authorize(spec.get("test_delete"), {})
        check(
            "destructive_denial",
            denial is not None and not executed and denial.error == "approval_denied",
            "Denied destructive call was not executed",
        )
    except Exception as exc:
        check("destructive_denial", False, f"{type(exc).__name__}: {exc}")

    for module_name in ("llama_cpp", "playwright.sync_api", "rapidocr_onnxruntime", "keyring", "PySide6.QtNetwork"):
        try:
            __import__(module_name)
            check(f"import:{module_name}", True, "available")
        except Exception as exc:
            check(f"import:{module_name}", not require_dependencies, f"{type(exc).__name__}: {exc}")

    for module_name in ("faster_whisper", "sounddevice", "pyttsx3"):
        try:
            __import__(module_name)
            check(f"voice:{module_name}", True, "available (device not opened)")
        except Exception as exc:
            check(
                f"voice:{module_name}",
                not require_voice,
                f"{type(exc).__name__}: {exc}; device initialization not attempted",
            )

    return {
        "status": "ok" if all(item["passed"] for item in checks) else "failed",
        "version": __version__,
        "network_used": False,
        "models_loaded": False,
        "audio_device_opened": False,
        "checks": checks,
    }


__all__ = ["run_self_test"]
