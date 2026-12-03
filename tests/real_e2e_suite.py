"""Opt-in real-system verification. Run with AETHER_RUN_LIVE_TESTS=1.

No email is sent, no PC-wide cleanup runs, and only test-owned processes/files
are terminated or removed. Model generation is schema constrained and does not
execute destructive tool calls.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import psutil
import pytest

from aether.core.agent import Agent
from aether.core.config import Settings
from aether.core.contracts import ApprovalRequest, ToolContext
from aether.core.model_manager import ModelManager
from aether.core.registry import ToolRegistry
from aether.core.safety import SafetyPolicy
from aether.core.voice import VoicePipeline
from aether.tools import register_all_tools, workspace_tools
from aether.tools.browser_tools import discover_chrome_profiles, open_chrome
from aether.tools.os_tools import clipboard, take_screenshot
from aether.tools.system_tools import analyze_cleanup, cleanup_files
from aether.tools.workspace_tools import launch_claude_session

LIVE = os.environ.get("AETHER_RUN_LIVE_TESTS") == "1"
pytestmark = [pytest.mark.live, pytest.mark.skipif(not LIVE, reason="Set AETHER_RUN_LIVE_TESTS=1 for real system checks")]
ROOT = Path(__file__).resolve().parents[1]


def context(settings: Settings | None = None) -> ToolContext:
    return ToolContext(settings or Settings(), lambda request: False)


def schema(name: str, parameters: dict) -> dict:
    return {"type": "function", "function": {"name": name, "parameters": parameters}}


def test_real_hardware_and_five_schema_constrained_model_calls() -> None:
    manager = ModelManager(Settings())
    assert manager.hardware.total_ram_gb > 0
    model_path = manager.ensure_model()
    assert model_path.is_file()
    manager.load()
    registry = ToolRegistry()
    register_all_tools(registry)
    scenarios = [
        (
            "Open my Desktop folder and start a Claude session in it",
            "Use launch_claude_session with folder_path='Desktop' for Claude requests.",
            "launch_claude_session",
            ("folder_path",),
        ),
        (
            "Clean up my entire PC",
            "The safe first step is analyze_cleanup with no arguments; never delete files.",
            "analyze_cleanup",
            (),
        ),
        (
            "Open my default Chrome profile and play lo-fi study beats on YouTube",
            "Use play_youtube with profile='Default' and query='lofi study beats'.",
            "play_youtube",
            ("profile", "query"),
        ),
        (
            "Check my unread emails in Chrome and draft a reply saying I will review it tomorrow",
            "Read before drafting: use email_read with profile='Default', query='is:unread', and limit=10.",
            "email_read",
            ("profile", "query"),
        ),
        (
            "What is my current RAM and disk usage?",
            "Use get_system_health with no arguments for RAM and disk metrics.",
            "get_system_health",
            (),
        ),
    ]
    tools = registry.schemas()
    benchmarks: list[dict] = []
    for prompt, instruction, expected_tool, required_fields in scenarios:
        started = time.perf_counter()
        call = manager.generate_tool_call(
            [
                {"role": "system", "content": f"Choose exactly one valid tool call and never execute it. {instruction}"},
                {"role": "user", "content": prompt},
            ],
            tools,
        )
        elapsed = time.perf_counter() - started
        assert call.name == expected_tool, (prompt, call.name)
        assert call.parse_error is None
        for field in required_fields:
            assert str(call.arguments.get(field, "")).strip(), (call.name, call.arguments)
        benchmarks.append({"prompt": prompt, "tool": call.name, "arguments": call.arguments, "latency_seconds": round(elapsed, 3)})

    report = {
        "hardware": manager.hardware.as_dict(),
        "model": manager.selection.as_dict(),
        "average_latency_seconds": round(sum(item["latency_seconds"] for item in benchmarks) / len(benchmarks), 3),
        "calls": benchmarks,
        "destructive_calls_executed": False,
    }
    (ROOT / "docs" / "live_benchmarks.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def test_real_agent_read_only_health_prompt() -> None:
    manager = ModelManager(Settings())
    manager.load()
    registry = ToolRegistry()
    register_all_tools(registry)
    agent = Agent(manager, registry, Settings(max_agent_steps=3), confirmation_handler=lambda request: False)
    started = time.perf_counter()
    response = agent.run("What is my current RAM usage? Use a read-only system health tool.")
    elapsed = time.perf_counter() - started
    assert response.strip()
    assert elapsed > 0


def test_real_chrome_profile_launch_and_process_verification() -> None:
    profiles = discover_chrome_profiles()
    assert profiles, "No real Chrome profiles were discovered"
    profile = next((item for item in profiles if item.directory == "Default"), profiles[0])
    result = open_chrome(context(), profile.directory, "https://example.com/")
    assert result.success, result.message
    pid = result.data["pid"]
    deadline = time.monotonic() + 10
    command: list[str] = []
    while time.monotonic() < deadline:
        if psutil.pid_exists(pid):
            try:
                command = psutil.Process(pid).cmdline()
                if command:
                    break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        time.sleep(0.2)
    if command:
        assert any(argument == f"--profile-directory={profile.directory}" for argument in command)
        process = psutil.Process(pid)
        if process.is_running():
            process.terminate()
            process.wait(timeout=5)
    else:
        # Chrome delegated the tab to an existing user process; do not kill it.
        assert psutil.pid_exists(pid) is False


def test_real_claude_session_launch_in_desktop_workspace() -> None:
    desktop = workspace_tools._standard_folders()["Desktop"]
    workspace = desktop / "_aether_test_workspace"
    workspace.mkdir(exist_ok=True)
    original_which = workspace_tools.shutil.which

    def powershell_only(name: str):
        if name in {"wt.exe", "wt"}:
            return None
        return original_which(name)

    workspace_tools.shutil.which = powershell_only
    process_id: int | None = None
    try:
        result = launch_claude_session(str(workspace), context=context())
        assert result.success, result.message
        process_id = result.data["pid"]
        process = psutil.Process(process_id)
        assert "powershell" in process.name().casefold()
        assert any("claude" in argument.casefold() for argument in process.cmdline())
        assert process.cwd() == str(workspace)
    finally:
        workspace_tools.shutil.which = original_which
        if process_id is not None and psutil.pid_exists(process_id):
            process = psutil.Process(process_id)
            process.terminate()
            process.wait(timeout=5)
        workspace.rmdir()


def test_real_cleanup_classification_and_selective_safety(tmp_path: Path) -> None:
    temp_root = tmp_path / "Temp"
    downloads = tmp_path / "Downloads"
    temp_root.mkdir()
    downloads.mkdir()
    safe = temp_root / "old-cache.tmp"
    log = temp_root / "old-log.log"
    important = downloads / "thesis_final.pdf"
    archive = downloads / "project_backup.zip"
    for path in (safe, log, important, archive):
        path.write_bytes(b"test-data")
        old = time.time() - 10 * 24 * 3600
        os.utime(path, (old, old))
    old_installer_age = time.time() - 100 * 24 * 3600
    os.utime(important, (old_installer_age, old_installer_age))
    os.utime(archive, (old_installer_age, old_installer_age))
    monkeypatch = pytest.MonkeyPatch()
    from aether.tools import system_tools

    roots = {
        "_temporary_root": lambda: temp_root,
        "_windows_temp_root": lambda: tmp_path / "missing-temp",
        "_windows_update_download_root": lambda: tmp_path / "missing-update",
        "_chrome_cache_roots": lambda settings: [],
        "_recycle_roots": list,
        "_downloads_root": lambda: downloads,
    }
    for name, value in roots.items():
        monkeypatch.setattr(system_tools, name, value)
    try:
        result = analyze_cleanup(context=context())
        assert result.success
        review_paths = {
            item["path"]
            for key in ("needs_review", "important_review")
            for item in result.data[key]
        }
        assert str(important) in review_paths
        assert str(archive) in review_paths
        safe_paths = {item["path"] for item in result.data["safe_to_delete"]}
        assert str(safe) in safe_paths
        assert str(log) in safe_paths

        registry = ToolRegistry()
        register_all_tools(registry)
        spec = registry.get("cleanup_files")

        def approve_only_temp(request: ApprovalRequest) -> bool:
            request.arguments["paths"] = [str(safe), str(log)]
            return True

        arguments = {"paths": [str(safe), str(log), str(important), str(archive)], "permanent": False}
        denial = SafetyPolicy(Settings(), approve_only_temp).authorize(spec, arguments)
        assert denial is None
        cleaned = cleanup_files(context=context(), **arguments)
        assert cleaned.success, cleaned.message
        assert not safe.exists()
        assert not log.exists()
        assert important.read_bytes() == b"test-data"
        assert archive.read_bytes() == b"test-data"
    finally:
        monkeypatch.undo()


def test_real_clipboard_and_screenshot(tmp_path: Path) -> None:
    original = clipboard("read", context=context())
    assert original.success
    original_text = original.data.get("text", "")
    marker = "AETHER-LIVE-CLIPBOARD-TEST"
    try:
        written = clipboard("write", marker, context=context())
        assert written.success
        assert clipboard("read", context=context()).data["text"] == marker
    finally:
        clipboard("write", original_text, context=context())
    target = tmp_path / "aether-live-screen.png"
    result = take_screenshot(str(target), context=context())
    assert result.success, result.message
    assert target.stat().st_size > 1000


def test_real_voice_initialization_and_cpu_transcription() -> None:
    import numpy as np

    pipeline = VoicePipeline(Settings(whisper_model="tiny.en"), lambda text: None, lambda event, message: None)
    try:
        pipeline._get_whisper()
        text = pipeline._transcribe_audio(np.zeros(16_000, dtype=np.float32))
        assert isinstance(text, str)
        import pyttsx3

        engine = pyttsx3.init()
        engine.stop()
    finally:
        pipeline.shutdown()


def test_real_qt_palette_and_modals() -> None:
    from PySide6.QtWidgets import QApplication

    from aether.core.contracts import RiskLevel
    from aether.ui.main_window import ConfirmationDialog, MainWindow

    application = QApplication.instance() or QApplication([])

    class Model:
        def selection_description(self) -> str:
            return "Offline UI verification"

    window = MainWindow(Settings(), Model(), lambda model, confirmation, events: None)
    try:
        window.show_palette()
        window.finish_animations()
        assert window.isVisible()
        cleanup = ConfirmationDialog(
            ApprovalRequest(
                tool_name="cleanup_files",
                description="Live Qt cleanup modal verification",
                arguments={"paths": ["C:/Temp/example.tmp", "C:/Users/Example/Downloads/thesis_final.pdf"], "permanent": False},
                targets=("paths: C:/Temp/example.tmp",),
                risk=RiskLevel.DESTRUCTIVE,
            )
        )
        email = ConfirmationDialog(
            ApprovalRequest(
                tool_name="email_send_reply",
                description="Live Qt email modal verification",
                arguments={"profile": "Default", "to": "person@example.com", "subject_contains": "Project", "body": "I will review it tomorrow."},
                targets=("to: person@example.com",),
                risk=RiskLevel.DESTRUCTIVE,
            )
        )
        assert not cleanup.grab().isNull()
        assert not email.grab().isNull()
        cleanup.reject()
        email.reject()
    finally:
        window.shutdown()
        application.processEvents()
