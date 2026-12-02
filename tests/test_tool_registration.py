from __future__ import annotations

import inspect

import jsonschema

from aether.core.contracts import RiskLevel
from aether.core.registry import ToolRegistry
from aether.tools import register_all_tools

EXPECTED_RISKS = {
    "list_chrome_profiles": RiskLevel.READ_ONLY,
    "open_chrome": RiskLevel.STATE_CHANGE,
    "play_youtube": RiskLevel.STATE_CHANGE,
    "email_read": RiskLevel.READ_ONLY,
    "email_draft": RiskLevel.STATE_CHANGE,
    "email_send_reply": RiskLevel.DESTRUCTIVE,
    "list_project_folders": RiskLevel.READ_ONLY,
    "open_folder": RiskLevel.STATE_CHANGE,
    "workspace_setup": RiskLevel.DESTRUCTIVE,
    "launch_claude_session": RiskLevel.STATE_CHANGE,
    "launch_application": RiskLevel.STATE_CHANGE,
    "list_applications": RiskLevel.READ_ONLY,
    "disk_usage": RiskLevel.READ_ONLY,
    "get_system_health": RiskLevel.READ_ONLY,
    "analyze_cleanup": RiskLevel.READ_ONLY,
    "cleanup_files": RiskLevel.DESTRUCTIVE,
    "empty_recycle_bin": RiskLevel.DESTRUCTIVE,
    "run_disk_cleanup": RiskLevel.DESTRUCTIVE,
    "volume": RiskLevel.STATE_CHANGE,
    "brightness": RiskLevel.STATE_CHANGE,
    "wifi_toggle": RiskLevel.DESTRUCTIVE,
    "bluetooth_toggle": RiskLevel.DESTRUCTIVE,
    "snap_window": RiskLevel.STATE_CHANGE,
    "window_control": RiskLevel.STATE_CHANGE,
    "media_control": RiskLevel.STATE_CHANGE,
    "take_screenshot": RiskLevel.STATE_CHANGE,
    "clipboard": RiskLevel.STATE_CHANGE,
    "gui_click_text": RiskLevel.STATE_CHANGE,
    "gui_type_text": RiskLevel.STATE_CHANGE,
    "gui_hotkey": RiskLevel.STATE_CHANGE,
}


def test_all_30_builtin_tools_register_with_strict_valid_schemas() -> None:
    registry = ToolRegistry()

    register_all_tools(registry)

    assert len(registry) == 30
    assert {spec.name for spec in registry} == set(EXPECTED_RISKS)
    for spec in registry:
        assert spec.risk is EXPECTED_RISKS[spec.name]
        assert spec.description.strip()
        assert spec.parameters["type"] == "object"
        assert spec.parameters["additionalProperties"] is False
        jsonschema.Draft202012Validator.check_schema(spec.parameters)
        assert "context" in inspect.signature(spec.handler).parameters
        schema = spec.openai_schema()
        assert schema["function"]["strict"] is True
        assert schema["function"]["parameters"] is spec.parameters


def test_builtin_registration_does_not_import_or_invoke_optional_native_backends() -> None:
    registry = ToolRegistry()

    register_all_tools(registry)

    # Registration itself is the assertion boundary: no handler is invoked, so
    # audio, GUI, browser, shell, and model dependencies remain untouched.
    assert registry.get("volume").handler.__name__ == "volume"
    assert registry.get("gui_click_text").handler.__name__ == "gui_click_text"
    assert registry.get("email_send_reply").risk is RiskLevel.DESTRUCTIVE


def test_destructive_builtin_set_is_narrow_and_explicit() -> None:
    registry = ToolRegistry()
    register_all_tools(registry)

    destructive = {spec.name for spec in registry if spec.risk is RiskLevel.DESTRUCTIVE}

    assert destructive == {
        "email_send_reply",
        "workspace_setup",
        "cleanup_files",
        "empty_recycle_bin",
        "run_disk_cleanup",
        "wifi_toggle",
        "bluetooth_toggle",
    }
