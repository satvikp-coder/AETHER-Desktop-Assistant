"""Isolated offscreen smoke tests for AETHER's animated, background-safe UI."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFrame, QToolButton

from aether.core.config import Settings
from aether.core.nim import NimModel
from aether.core.resilient_model import ResilientModel
from aether.ui.app import AetherController, ModelManagerAdapter
from aether.ui.main_window import MainWindow
from aether.ui.settings_dialog import SettingsDialog


@pytest.fixture(scope="module")
def application():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    yield app
    app.processEvents()


class PreviewModel:
    def __init__(self, model: object | None = None) -> None:
        self.model = model or object()

    def prepare(self, progress=None):  # type: ignore[no-untyped-def]
        if progress is not None:
            progress("Local model ready", 100)
        return self.model

    def selection_description(self) -> str:
        return "Test local model • CPU"


@pytest.fixture
def window(application):
    palette = MainWindow(Settings(), PreviewModel(), lambda model, confirm, events: None)
    yield palette
    palette.shutdown()
    palette.deleteLater()
    application.processEvents()


def test_windowed_standard_streams_are_persistent(monkeypatch: pytest.MonkeyPatch) -> None:
    from aether.ui import app as app_module

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    app_module._ensure_standard_streams()
    assert sys.stdout is not None
    assert sys.stderr is not None
    assert sys.stdout in app_module._NULL_STANDARD_STREAMS
    assert sys.stderr in app_module._NULL_STANDARD_STREAMS
    sys.stdout.write("native and print writes are safe")


def test_background_start_and_animated_visibility_do_not_restart_on_logs(window) -> None:
    window.start(start_in_tray=True)
    assert not window.isVisible()
    for _ in range(50):
        if window.input.isEnabled():
            break
        QTest.qWait(20)
    assert window.input.isEnabled()

    window.show_palette()
    assert window.isVisible()
    assert window.centralWidget().graphicsEffect() is None
    palette = window.findChild(QFrame, "palette")
    assert palette is not None and palette.graphicsEffect() is None
    opening = window._visibility_animation
    assert opening is not None
    pulse = window.status_dot._pulse
    for index in range(8):
        window.append_message("tool", f"execution {index}")
    assert window._visibility_animation is opening
    assert window.status_dot._pulse is pulse

    window.waveform.set_active(True)
    assert window.waveform._timer.isActive()
    window.finish_animations()
    assert window.windowOpacity() == 1.0
    window.hide_palette()
    window.finish_animations()
    assert not window.isVisible()
    assert not window._quitting
    assert not window.waveform._timer.isActive()

    window.show_palette()
    window.finish_animations()
    close_event = QCloseEvent()
    window.closeEvent(close_event)
    assert not close_event.isAccepted()
    window.finish_animations()
    assert not window.isVisible()
    assert not window._quitting


def test_minimize_and_voice_setup_controls_remain_available(window) -> None:
    from aether.ui.workers import _pynput_hotkey

    assert _pynput_hotkey("<alt>+space") == "<alt>+<space>"
    assert _pynput_hotkey("<ctrl>+<shift>+enter") == "<ctrl>+<shift>+<enter>"
    assert int(window.windowFlags()) & 0xFF == int(Qt.WindowType.Window)
    assert window.windowFlags() & Qt.WindowType.WindowMinimizeButtonHint
    minimize = window.findChild(QToolButton, "minimizeButton")
    assert minimize is not None
    window.show_palette()
    window.finish_animations()
    minimize.click()
    assert window.isMinimized()
    window.set_voice(None)
    assert window.voice_button.isEnabled()
    window._toggle_voice()
    assert "Enable it in Settings" in window.log.toPlainText()


def test_chrome_profile_picker_shows_real_choices_and_opened_profile(window) -> None:
    choices = [("Default", "Your Chrome (Default)"), ("Profile 1", "Work (Profile 1)")]
    window.set_chrome_profile_choices(choices)
    assert window.chrome_profile_picker.count() == 3
    selected: list[tuple[str, str]] = []
    window.chrome_profile_selected.connect(lambda directory, name: selected.append((directory, name)))

    window.chrome_profile_picker.activated.emit(2)

    assert selected == [("Profile 1", "Work (Profile 1)")]
    window.set_chrome_profile("aether_selected", "Work (Profile 1)", "Profile 1")
    assert window.chrome_profile_picker.currentData() == "Profile 1"
    window.show_opened_chrome_profile("Your Chrome")
    assert window.chrome_profile_picker.currentData() == "Default"


def test_profile_selector_uses_the_current_machines_profiles(
    application, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    friend_profile = SimpleNamespace(
        directory="Profile 42",
        name="Friend",
        user_name="friend@example.test",
        exists=True,
    )
    monkeypatch.setattr(
        "aether.tools.browser_tools.discover_chrome_profiles",
        lambda: [friend_profile],
    )
    controller = AetherController(
        application,
        Settings(voice_enabled=False, wake_word_enabled=False),
        PreviewModel(),
        object,
        object(),
    )
    try:
        controller._refresh_window_chrome_profiles()
        picker = controller.window.chrome_profile_picker
        assert picker.count() == 2
        assert picker.itemData(1) == "Profile 42"
        assert picker.itemText(1).startswith("Friend (Profile 42)")
    finally:
        controller._cleanup()
        controller.deleteLater()
        application.processEvents()


def test_blank_api_key_preserves_and_new_key_only_reaches_credential_store(
    application, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from aether.core import credentials
    from aether.ui import settings_dialog as dialog_module

    monkeypatch.setattr(dialog_module, "apply_startup_setting", lambda enabled: None)
    monkeypatch.setattr("aether.core.config.default_config_path", lambda: tmp_path / "config.json")
    saved: list[str] = []
    monkeypatch.setattr(credentials, "save_nim_api_key", saved.append, raising=False)
    # Enabled-but-unconsented NIM must not block unrelated settings saves; the
    # core model gates every actual cloud request on explicit consent.
    settings = Settings(voice_enabled=False, wake_word_enabled=False)

    dialog = SettingsDialog(settings)
    assert dialog.nim_model.currentData() == settings.nim_model
    assert dialog.nim_timeout_seconds.minimum() == 1
    assert dialog.nim_timeout_seconds.maximum() == 300
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert saved == []

    second = SettingsDialog(settings)
    second.nim_api_key.setText("test-only-secret")
    second.accept()
    assert saved == ["test-only-secret"]
    assert second.nim_api_key.text() == ""
    payload = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert "test-only-secret" not in json.dumps(payload)
    assert not any("api_key" in key for key in payload)
    assert "test-only-secret" not in json.dumps(asdict(settings))
    second.deleteLater()
    application.processEvents()


def test_clear_saved_key_is_explicit(application, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from aether.core import credentials
    from aether.ui import settings_dialog as dialog_module

    cleared: list[bool] = []
    monkeypatch.setattr(dialog_module, "apply_startup_setting", lambda enabled: None)
    monkeypatch.setattr("aether.core.config.default_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(credentials, "delete_nim_api_key", lambda: cleared.append(True), raising=False)
    settings = Settings(nim_enabled=False, voice_enabled=False, wake_word_enabled=False)
    dialog = SettingsDialog(settings)
    dialog.clear_nim_key.click()
    dialog.accept()
    assert cleared == [True]
    dialog.deleteLater()
    application.processEvents()


def test_model_adapter_wraps_local_success_without_cloud_request(
    application, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aether.core.resilient_model.get_nvidia_api_key", lambda: "saved-secret")
    monkeypatch.setattr("aether.core.credentials.get_nvidia_api_key", lambda: "saved-secret")

    class LocalManager:
        def __init__(self, settings: Settings) -> None:
            self.settings = settings
            self.loaded = False

        def ensure_model(self) -> None:
            return None

        def load(self) -> None:
            self.loaded = True

        def complete(self, messages, tools=None):  # type: ignore[no-untyped-def]
            raise AssertionError("No inference is expected in this smoke test")

    settings = Settings(nim_cloud_consent=True)
    adapter = ModelManagerAdapter(LocalManager, settings)
    model = adapter.prepare()
    assert isinstance(model, ResilientModel)
    assert isinstance(model.primary, LocalManager)
    assert model.primary.loaded
    assert adapter.cloud_backup_configured
    assert not adapter.last_preparation_used_cloud


def test_local_preparation_failure_returns_consented_nim_without_inference(
    application, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aether.core.resilient_model.get_nvidia_api_key", lambda: "saved-secret")

    class FailingLocalManager:
        def __init__(self, settings: Settings) -> None:
            self.settings = settings

        def ensure_model(self) -> None:
            raise RuntimeError("test local failure")

    adapter = ModelManagerAdapter(FailingLocalManager, Settings(nim_cloud_consent=True))
    messages: list[str] = []
    model = adapter.prepare(lambda message, percentage: messages.append(message))
    assert isinstance(model, NimModel)
    assert adapter.last_preparation_used_cloud
    assert any("cloud fallback ready" in message for message in messages)


def test_missing_stt_does_not_disable_tts_pipeline(application, monkeypatch: pytest.MonkeyPatch) -> None:
    class LazyVoice:
        def __init__(self, settings, on_text, on_status) -> None:  # type: ignore[no-untyped-def]
            self.settings = settings
            self.on_status = on_status
            self.spoken: list[str] = []

        def start_wake_listener(self) -> None:
            raise ImportError("faster-whisper is intentionally absent")

        def stop_wake_listener(self) -> None:
            return None

        def shutdown(self) -> None:
            return None

        def speak(self, text: str) -> None:
            self.spoken.append(text)

    monkeypatch.setattr("aether.core.voice.VoicePipeline", LazyVoice)
    settings = Settings(voice_enabled=True, wake_word_enabled=True)
    controller = AetherController(application, settings, PreviewModel(), object, object())
    try:
        controller._restart_voice()
        assert isinstance(controller._voice, LazyVoice)
        assert controller.window._voice is controller._voice
        controller._voice.speak("SAPI fallback remains reachable")
        assert controller._voice.spoken == ["SAPI fallback remains reachable"]
        activity = controller.window.log.toPlainText()
        assert "voice ready" in activity
        assert "Spoken replies remain enabled" in activity
    finally:
        controller._cleanup()
        controller.deleteLater()
        application.processEvents()
