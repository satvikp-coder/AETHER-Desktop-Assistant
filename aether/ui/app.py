"""Composition root for AETHER's Qt shell, tray, voice, and local agent."""

from __future__ import annotations

import inspect
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Protocol

from PySide6.QtCore import QLockFile, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from aether.core.config import Settings, app_data_dir, default_config_path
from aether.core.contracts import ConfirmationHandler, EventHandler
from aether.ui.glass import enable_windows_glass
from aether.ui.main_window import MainWindow, ModelManagerView, VoiceView
from aether.ui.onboarding import OnboardingDialog, mark_first_run_complete, should_show_onboarding
from aether.ui.settings_dialog import apply_startup_setting
from aether.ui.workers import AgentRunner, GlobalHotkey

# Windowed PyInstaller starts with stdout/stderr set to None. Keep replacement
# handles alive for the whole process so native libraries and print/tqdm writes
# always have a valid text stream, including writes outside model downloads.
_NULL_STANDARD_STREAMS: list[Any] = []


def _ensure_standard_streams() -> None:
    for stream_name in ("stdout", "stderr"):
        if getattr(sys, stream_name) is not None:
            continue
        stream = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - process-lifetime handle
        _NULL_STANDARD_STREAMS.append(stream)
        setattr(sys, stream_name, stream)


class VoiceSignals(QObject):
    """Marshal voice callbacks from their worker threads onto the Qt thread."""

    text_received = Signal(str)
    status_received = Signal(str, str)


class VoiceService(VoiceView, Protocol):
    def start_wake_listener(self) -> None:
        """Start the optional wake-word listener."""

    def stop_wake_listener(self) -> None:
        """Stop the wake-word listener without closing other voice resources."""

    def shutdown(self) -> None:
        """Release all voice resources."""


class ModelManagerAdapter(QObject):
    """Bridge both the UI prepare contract and the built-in model manager.

    The core model manager exposes ensure_model/load and emits DownloadProgress
    objects. The UI contract exposes prepare(message, percentage). Keeping this
    adapter here lets either core implementation run without GUI-side downloads.
    Local and cloud preparation never performs inference or a cloud request.
    """

    runtime_event = Signal(str, str)

    def __init__(self, manager_type: Any, settings: Settings) -> None:
        super().__init__()
        self._settings = settings
        self.last_preparation_used_cloud = False
        self.cloud_backup_configured = False
        self._progress: Callable[[str, int | None], None] | None = None
        try:
            supports_progress = "on_progress" in inspect.signature(manager_type).parameters
        except (TypeError, ValueError):
            supports_progress = False
        if supports_progress:
            self._manager = manager_type(settings, on_progress=self._download_progress)
        else:
            self._manager = manager_type(settings)

    def _download_progress(self, update: Any) -> None:
        if self._progress is None:
            return
        event = str(getattr(update, "event", "downloading"))
        filename = str(getattr(update, "filename", "model"))
        fraction = getattr(update, "fraction", None)
        percentage = max(0, min(90, round(float(fraction) * 90))) if fraction is not None else None
        downloaded = int(getattr(update, "downloaded_bytes", 0) or 0)
        total = int(getattr(update, "total_bytes", 0) or 0)
        if event == "complete":
            message = f"Downloaded {filename}; loading it into local memory…"
            percentage = 92
        elif downloaded and total:
            message = f"Downloading {filename} — {downloaded / 1_048_576:.0f} / {total / 1_048_576:.0f} MiB"
        else:
            message = f"Downloading {filename}…"
        self._progress(message, percentage)

    def prepare(self, progress: Callable[[str, int | None], None] | None = None) -> object:
        from aether.core.resilient_model import ResilientModel

        self.last_preparation_used_cloud = False
        self.cloud_backup_configured = False
        self._progress = progress
        try:
            try:
                direct_prepare = getattr(self._manager, "prepare", None)
                if callable(direct_prepare):
                    local_model = direct_prepare(progress=progress)
                else:
                    if progress is not None:
                        progress("Checking the local model cache…", 0)
                    ensure_model = getattr(self._manager, "ensure_model", None)
                    if callable(ensure_model):
                        ensure_model()
                    if progress is not None:
                        progress("Loading the local inference runtime…", 94)
                    load = getattr(self._manager, "load", None)
                    if callable(load):
                        load()
                    # Agent consumes the manager's complete() API in this core version.
                    local_model = self._manager
            except Exception as local_error:
                if not getattr(self._settings, "nim_enabled", False):
                    raise RuntimeError(
                        f"{local_error} Local model preparation failed. Retry after checking the model "
                        "cache/runtime, or enable NVIDIA NIM fallback in Settings."
                    ) from local_error
                if not getattr(self._settings, "nim_cloud_consent", False):
                    raise RuntimeError(
                        f"{local_error} Local model preparation failed. Retry, or grant explicit NVIDIA "
                        "NIM cloud consent and save an API key in Settings."
                    ) from local_error
                try:
                    cloud_model = ResilientModel.create_nim_primary(self._settings)
                except Exception as cloud_error:
                    raise RuntimeError(
                        f"{local_error} Cloud fallback is not ready: {cloud_error} "
                        "Use Settings to save a valid NVIDIA API key, then Retry."
                    ) from local_error
                self.last_preparation_used_cloud = True
                if progress is not None:
                    progress(
                        "Local model unavailable; NVIDIA NIM cloud fallback ready — "
                        "prompts and relevant tool context will leave this device.",
                        100,
                    )
                return cloud_model

            if progress is not None:
                progress("Local model ready", 100)
            self.cloud_backup_configured = self._cloud_backup_available()
            if isinstance(local_model, ResilientModel):
                return local_model
            return ResilientModel(
                local_model,
                self._settings,
                event_handler=self.runtime_event.emit,
            )
        finally:
            self._progress = None

    def _cloud_backup_available(self) -> bool:
        if not (
            getattr(self._settings, "nim_enabled", False)
            and getattr(self._settings, "nim_cloud_consent", False)
        ):
            return False
        try:
            from aether.core.credentials import get_nvidia_api_key

            return bool(get_nvidia_api_key())
        except Exception:
            return False

    def selection_description(self) -> str:
        direct_description = getattr(self._manager, "selection_description", None)
        if callable(direct_description):
            return str(direct_description())
        selection = getattr(self._manager, "selection", None)
        if selection is None:
            return "automatic local model selection"
        repo = getattr(selection, "repo_id", "local model")
        filename = getattr(selection, "filename", "GGUF")
        hardware = getattr(self._manager, "hardware", None)
        device = getattr(hardware, "gpu_name", None) or "CPU"
        ram = getattr(hardware, "total_ram_gb", None)
        memory = f" • {ram:.0f} GiB RAM" if isinstance(ram, (int, float)) else ""
        return f"{repo}/{filename} • {device}{memory}"


_INSTANCE_CHANNEL = "aether-palette-activate-v1"


def _signal_existing_instance() -> bool:
    """Ask the existing AETHER process to show its palette without a second process."""
    socket = QLocalSocket()
    socket.connectToServer(_INSTANCE_CHANNEL)
    if not socket.waitForConnected(350):
        return False
    socket.write(b"show\n")
    socket.flush()
    # The second instance has not entered its event loop yet. Explicitly pump
    # the socket write, then give the server time to consume and acknowledge it.
    # flush() may complete synchronously, in which case waitForBytesWritten()
    # can report false even though the server already received the payload.
    socket.waitForBytesWritten(500)
    socket.waitForDisconnected(500)
    return True


class AetherController(QObject):
    """Own long-lived UI integrations and perform an orderly real shutdown."""

    def __init__(
        self,
        application: QApplication,
        settings: Settings,
        model_manager: ModelManagerView,
        agent_type: Any,
        registry: Any,
    ) -> None:
        super().__init__()
        self.application = application
        self.settings = settings
        self._agent_type = agent_type
        self._registry = registry
        self._shared_agent: Any | None = None
        self._shared_agent_model: object | None = None
        self._voice: VoiceService | None = None
        self._quitting = False
        self._cleaned = False
        self._model_signature = self._current_model_signature()
        self._nim_signature = self._current_nim_signature()
        self._selected_chrome_profile: str | None = None
        self._chrome_profile_alias = "aether_selected"
        self._instance_server = QLocalServer(self)
        self._instance_server.newConnection.connect(self._accept_activation)

        self.window = MainWindow(settings, model_manager, self._create_agent)
        self.window.settings_saved.connect(self._settings_saved)
        self.window.chrome_profile_selected.connect(self._window_chrome_profile_selected)
        runtime_event = getattr(model_manager, "runtime_event", None)
        if runtime_event is not None:
            runtime_event.connect(self.window.handle_model_event)
        self.voice_signals = VoiceSignals(self)
        self.voice_signals.text_received.connect(self.window.handle_voice_text)
        self.voice_signals.status_received.connect(self.window.handle_voice_event)

        self.hotkey = GlobalHotkey(settings.hotkey, self)
        self.hotkey.toggle_requested.connect(self.window.toggle_visibility)
        self.tray = self._create_tray()
        self.application.aboutToQuit.connect(self._cleanup)

    def _create_agent(
        self,
        model: object,
        confirmation_handler: ConfirmationHandler,
        event_handler: EventHandler,
    ) -> AgentRunner:
        agent_settings = self.settings
        if self._selected_chrome_profile is not None:
            aliases = dict(self.settings.chrome_profile_aliases)
            aliases[self._chrome_profile_alias] = self._selected_chrome_profile
            agent_settings = replace(self.settings, chrome_profile_aliases=aliases)
        if self._shared_agent is not None and self._shared_agent_model is model:
            configure = getattr(self._shared_agent, "configure", None)
            if callable(configure):
                configure(agent_settings, confirmation_handler, event_handler)
                return self._shared_agent
        self._shared_agent = self._agent_type(
            model,
            self._registry,
            agent_settings,
            confirmation_handler=confirmation_handler,
            event_handler=event_handler,
        )
        self._shared_agent_model = model
        return self._shared_agent

    def _create_tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(self.application.windowIcon(), self)
        tray.setToolTip("AETHER — local intelligence")
        menu = QMenu(self.window)
        self.tray_menu = menu
        menu.setStyleSheet(
            """
            QMenu { background: #121925; color: #e8edf8; border: 1px solid #303c52; padding: 6px; }
            QMenu::item { padding: 8px 26px 8px 16px; border-radius: 5px; }
            QMenu::item:selected { background: #2a3854; color: white; }
            QMenu::item:disabled { color: #657188; }
            QMenu::separator { height: 1px; background: #2a3446; margin: 5px 8px; }
            """
        )
        open_action = QAction("Open AETHER", menu)
        open_action.triggered.connect(self.window.show_palette)
        menu.addAction(open_action)

        self.chrome_profile_menu = menu.addMenu("Select Chrome Profile")
        self._chrome_profile_group = QActionGroup(self.chrome_profile_menu)
        self._chrome_profile_group.setExclusive(True)
        self.chrome_profile_menu.aboutToShow.connect(self._populate_chrome_profiles)

        health_action = QAction("PC Health Scan", menu)
        health_action.setToolTip("Analyze safe cleanup opportunities through the normal local agent")
        health_action.triggered.connect(self._run_health_scan)
        menu.addAction(health_action)
        menu.addSeparator()
        retry_action = QAction("Retry model preparation", menu)
        retry_action.setToolTip("Retry locally, or prepare consented NVIDIA NIM fallback")
        retry_action.triggered.connect(self.window.start_model_preparation)
        menu.addAction(retry_action)
        settings_action = QAction("Settings…", menu)
        settings_action.triggered.connect(self._open_settings)
        menu.addAction(settings_action)
        quit_action = QAction("Quit AETHER", menu)
        quit_action.triggered.connect(self.quit)
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        return tray

    def _populate_chrome_profiles(self) -> None:
        """Refresh profile choices whenever the tray submenu is opened."""
        old_actions = self.chrome_profile_menu.actions()
        self.chrome_profile_menu.clear()
        for action in old_actions:
            self._chrome_profile_group.removeAction(action)
            action.deleteLater()
        try:
            from aether.tools.browser_tools import discover_chrome_profiles

            profiles = discover_chrome_profiles()
        except Exception as exc:
            unavailable = QAction("Profile discovery failed", self.chrome_profile_menu)
            unavailable.setEnabled(False)
            unavailable.setToolTip(str(exc))
            self.chrome_profile_menu.addAction(unavailable)
            self.window.log_message("warning", f"Could not discover Chrome profiles: {exc}")
            return
        if not profiles:
            empty = QAction("No Chrome profiles found", self.chrome_profile_menu)
            empty.setEnabled(False)
            self.chrome_profile_menu.addAction(empty)
            return
        for profile in profiles:
            account = f" — {profile.user_name}" if profile.user_name else ""
            action = QAction(f"{profile.name} ({profile.directory}){account}", self.chrome_profile_menu)
            action.setCheckable(True)
            action.setToolTip(str(profile.path))
            action.setChecked(
                self._selected_chrome_profile is not None
                and profile.directory.casefold() == self._selected_chrome_profile.casefold()
            )
            action.setEnabled(profile.exists)
            action.triggered.connect(self._make_profile_selector(profile.directory, profile.name))
            self._chrome_profile_group.addAction(action)
            self.chrome_profile_menu.addAction(action)

    def _make_profile_selector(self, directory: str, name: str) -> Callable[[bool], None]:
        def select(_checked: bool = False) -> None:
            self._select_chrome_profile(directory, name)

        return select

    def _refresh_window_chrome_profiles(self) -> None:
        try:
            from aether.tools.browser_tools import discover_chrome_profiles

            profiles = discover_chrome_profiles()
        except Exception as exc:
            self.window.log_message("warning", f"Could not discover Chrome profiles: {exc}")
            return
        choices = []
        for profile in profiles:
            if not profile.exists:
                continue
            account = f" — {profile.user_name}" if profile.user_name else ""
            choices.append((profile.directory, f"{profile.name} ({profile.directory}){account}"))
        self.window.set_chrome_profile_choices(choices)

    def _window_chrome_profile_selected(self, directory: str, description: str) -> None:
        if not directory:
            self._selected_chrome_profile = None
            self.window.set_chrome_profile(None)
            self.tray.setToolTip("AETHER — local intelligence")
            self.window.log_message("status", "Chrome profile selection returned to automatic matching.")
            return
        name = description.split(" (", 1)[0]
        self._select_chrome_profile(directory, name, description=description)

    def _select_chrome_profile(self, directory: str, name: str, *, description: str | None = None) -> None:
        """Select a non-persistent alias consumed by each newly created agent."""
        self._selected_chrome_profile = directory
        selected_description = description or f"{name} ({directory})"
        self.window.set_chrome_profile(self._chrome_profile_alias, selected_description, directory)
        self.tray.setToolTip(f"AETHER — local intelligence\nChrome: {selected_description}")
        self.window.log_message(
            "success",
            f"Selected Chrome profile {selected_description}. Subsequent browser commands will use the "
            f"in-memory alias {self._chrome_profile_alias!r} unless you name another profile.",
        )

    def _run_health_scan(self) -> None:
        self.window.submit_command("Analyze my PC for safe cleanup opportunities")

    def start(self) -> None:
        if not self._instance_server.listen(_INSTANCE_CHANNEL):
            self.window.log_message(
                "warning",
                f"Could not listen for palette activation requests: {self._instance_server.errorString()}",
            )
        self.tray.show()
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.window.log_message(
                "warning",
                "No system tray is available. The global hotkey can still reopen AETHER after it is hidden.",
            )
        hotkey_error = self.hotkey.start()
        if hotkey_error:
            self.window.log_message("warning", hotkey_error)
        start_in_tray = (
            bool(getattr(self.settings, "start_in_tray", True))
            and QSystemTrayIcon.isSystemTrayAvailable()
        )
        self._refresh_window_chrome_profiles()
        self.window.start(start_in_tray=start_in_tray)
        self._restart_voice()
        QTimer.singleShot(1400, self._announce_tray)

    def _accept_activation(self) -> None:
        socket = self._instance_server.nextPendingConnection()
        if socket is None:
            return
        socket.readyRead.connect(lambda: self._read_activation(socket))

    def _read_activation(self, socket: QLocalSocket) -> None:
        command = bytes(socket.readAll()).strip()
        if command == b"show":
            self.window.show_palette()
        socket.disconnectFromServer()

    def _announce_tray(self) -> None:
        if self._quitting or not self.tray.isVisible() or not QSystemTrayIcon.supportsMessages():
            return
        self.tray.showMessage(
            "AETHER is running",
            "Press Alt+Space anywhere to show or hide the command palette.",
            QSystemTrayIcon.MessageIcon.Information,
            3500,
        )

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.window.toggle_visibility()

    def _open_settings(self) -> None:
        self.window.show_palette()
        self.window.open_settings()

    def _current_model_signature(self) -> tuple[str | None, str | None, int, int]:
        return (
            self.settings.model_repo,
            self.settings.model_filename,
            self.settings.model_context,
            self.settings.model_threads,
        )

    def _current_nim_signature(self) -> tuple[bool, str, int, bool]:
        return (
            bool(getattr(self.settings, "nim_enabled", False)),
            str(getattr(self.settings, "nim_model", "")),
            int(getattr(self.settings, "nim_timeout_seconds", 30)),
            bool(getattr(self.settings, "nim_cloud_consent", False)),
        )

    def _settings_saved(self, settings_object: object) -> None:
        if not isinstance(settings_object, Settings):
            return
        nim_changed = self._nim_signature != self._current_nim_signature()
        self.settings = settings_object
        self.window.apply_settings(settings_object)
        self.hotkey.stop()
        self.hotkey = GlobalHotkey(settings_object.hotkey, self)
        self.hotkey.toggle_requested.connect(self.window.toggle_visibility)
        hotkey_error = self.hotkey.start()
        if hotkey_error:
            self.window.log_message("warning", hotkey_error)
        self._restart_voice()
        self.window.log_message("success", f"Settings saved to {default_config_path()}")
        local_model_changed = self._model_signature != self._current_model_signature()
        if local_model_changed:
            self.window.log_message(
                "warning",
                "Model configuration changed. Restart AETHER to prepare the newly selected model safely.",
            )
        if nim_changed:
            self._nim_signature = self._current_nim_signature()
            self.window.log_message(
                "status",
                "NVIDIA NIM configuration updated; refreshing model resilience without a cloud request.",
            )
        if not local_model_changed and (nim_changed or not self.window.input.isEnabled()):
            self.window.start_model_preparation()

    def _restart_voice(self) -> None:
        self._shutdown_voice()
        if not self.settings.voice_enabled:
            return
        try:
            from aether.core.voice import VoicePipeline

            voice = VoicePipeline(
                self.settings,
                on_text=self.voice_signals.text_received.emit,
                on_status=self._receive_voice_status,
            )
            self._voice = voice
            self.window.set_voice(voice)
            if self.settings.wake_word_enabled:
                try:
                    voice.start_wake_listener()
                except (ImportError, ModuleNotFoundError, OSError) as exc:
                    # STT/microphone extras are optional and lazy. Keep the same
                    # pipeline alive for spoken replies and the global hotkey.
                    self.window.log_message(
                        "warning",
                        f"Wake-word speech recognition is unavailable: {exc}. "
                        "Spoken replies remain enabled through the TTS fallback chain.",
                    )
            self.window.log_message(
                "voice",
                "voice ready — spoken replies are enabled; speech recognition loads on demand.",
            )
        except (ImportError, ModuleNotFoundError) as exc:
            self._voice = None
            self.window.set_voice(None)
            self.window.log_message(
                "warning",
                f"Voice dependencies are unavailable: {exc}. Install the voice extras or disable voice in Settings.",
            )
        except Exception as exc:
            self._voice = None
            self.window.set_voice(None)
            self.window.log_message("error", f"Voice services could not start: {exc}")

    def _receive_voice_status(self, event_or_message: str, message: str | None = None) -> None:
        """Accept both on_status(message) and on_status(event, message)."""
        event = "voice" if message is None else event_or_message
        text = event_or_message if message is None else message
        self.voice_signals.status_received.emit(event, text)

    def _shutdown_voice(self) -> None:
        voice, self._voice = self._voice, None
        self.window.set_voice(None)
        if voice is None:
            return
        try:
            voice.stop_wake_listener()
        except Exception as exc:
            self.window.log_message("warning", f"Wake-word listener shutdown reported: {exc}")
        try:
            voice.shutdown()
        except Exception as exc:
            self.window.log_message("warning", f"Voice shutdown reported: {exc}")

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self.window.log_message("status", "Shutting down AETHER safely…")
        self._cleanup()
        self.application.quit()

    def _cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        self._quitting = True
        self.hotkey.stop()
        self._instance_server.close()
        # Joining the workers is intentional: QThread must never be destroyed
        # while model preparation or an agent invocation is still executing.
        self.window.shutdown()
        self._shutdown_voice()
        self.tray.hide()


def _application_icon() -> QIcon:
    path = Path(__file__).resolve().parent.parent / "assets" / "aether.svg"
    icon = QIcon(str(path))
    if not icon.isNull():
        return icon
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor("#111827"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QColor("#9dafff"))
    painter.setFont(QFont("Segoe UI", 30, QFont.Weight.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "A")
    painter.end()
    return QIcon(pixmap)


def _complete_onboarding(settings: Settings, startup_enabled: bool, data_dir: Path) -> str | None:
    """Persist first-run choices, returning a user-facing error on failure."""
    candidate = replace(settings, startup_enabled=startup_enabled)
    previous_startup = settings.startup_enabled
    try:
        candidate.validate()
        apply_startup_setting(startup_enabled)
    except (OSError, ValueError, TypeError) as exc:
        return f"Could not apply the startup option: {exc}"
    try:
        candidate.save()
    except Exception as save_exc:
        try:
            apply_startup_setting(previous_startup)
        except Exception as rollback_exc:
            return (
                f"Could not save settings ({save_exc}) and could not restore the previous "
                f"startup option ({rollback_exc})."
            )
        return f"Could not save settings: {save_exc}"
    settings.startup_enabled = startup_enabled
    try:
        mark_first_run_complete(data_dir)
    except OSError as exc:
        return f"Your settings were saved, but onboarding completion could not be recorded: {exc}"
    return None


def _run_application(application: QApplication, data_dir: Path) -> int:
    """Load services and run the UI while the caller owns the instance lock."""
    settings_path = default_config_path()
    config_was_absent = not settings_path.exists()
    try:
        settings = Settings.load()
        onboarding_required = should_show_onboarding(config_was_absent, data_dir)
    except (OSError, ValueError) as exc:
        QMessageBox.critical(None, "AETHER settings", str(exc))
        return 1

    try:
        from aether.core.agent import Agent
        from aether.core.registry import ToolRegistry
        from aether.tools import register_all_tools

        try:
            from aether.core.model import ModelManager
        except ModuleNotFoundError as exc:
            if exc.name != "aether.core.model":
                raise
            from aether.core.model_manager import ModelManager

        model_manager = ModelManagerAdapter(ModelManager, settings)
        registry = ToolRegistry()
        register_all_tools(registry)
    except (ImportError, ModuleNotFoundError) as exc:
        QMessageBox.critical(
            None,
            "AETHER dependencies",
            f"A required component could not be loaded:\n\n{exc}\n\n"
            "Install AETHER's project dependencies and try again.",
        )
        return 1
    except Exception as exc:
        QMessageBox.critical(None, "AETHER startup", f"Could not initialize local services:\n\n{exc}")
        return 1

    if onboarding_required:
        onboarding = OnboardingDialog(settings, model_manager.selection_description())
        enable_windows_glass(onboarding)
        if onboarding.exec() != OnboardingDialog.DialogCode.Accepted:
            return 0
        onboarding_error = _complete_onboarding(settings, onboarding.startup_enabled.isChecked(), data_dir)
        if onboarding_error is not None:
            QMessageBox.critical(None, "AETHER first-run setup", onboarding_error)
            return 1

    controller = AetherController(application, settings, model_manager, Agent, registry)
    controller.start()
    return application.exec()


def _configure_logging(data_dir: Path) -> Path:
    """Initialize bounded local diagnostics without recording prompt contents."""
    log_directory = data_dir / "logs"
    log_directory.mkdir(parents=True, exist_ok=True)
    path = log_directory / "aether.log"
    root = logging.getLogger()
    if any(getattr(handler, "baseFilename", None) == str(path) for handler in root.handlers):
        return path
    handler = RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    if not getattr(sys, "frozen", False):
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(console)
    logging.getLogger(__name__).info("AETHER diagnostics initialized")
    return path


def run() -> int:
    """Start one AETHER instance, returning a process exit code."""
    _ensure_standard_streams()
    application = QApplication(sys.argv)
    application.setApplicationName("AETHER")
    application.setApplicationDisplayName("AETHER")
    application.setOrganizationName("AETHER")
    application.setQuitOnLastWindowClosed(False)
    application.setStyle("Fusion")
    application.setFont(QFont("Segoe UI", 10))
    application.setWindowIcon(_application_icon())

    data_dir = app_data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        QMessageBox.critical(
            None,
            "AETHER app data",
            f"AETHER could not create its writable app-data directory {data_dir}:\n\n{exc}",
        )
        return 1
    try:
        _configure_logging(data_dir)
    except OSError as exc:
        QMessageBox.critical(None, "AETHER diagnostics", f"Could not initialize local logging: {exc}")
        return 1
    instance_lock = QLockFile(str(data_dir / "aether.lock"))
    instance_lock.setStaleLockTime(30_000)
    if not instance_lock.tryLock(100):
        if instance_lock.error() == QLockFile.LockError.LockFailedError:
            if not _signal_existing_instance():
                QMessageBox.information(
                    None,
                    "AETHER is already running",
                    "AETHER is running in the system tray. Open it there or press Alt+Space to show the palette.",
                )
            return 0
        QMessageBox.critical(
            None,
            "AETHER single-instance lock",
            f"AETHER could not lock {data_dir / 'aether.lock'}. Check that the app-data directory "
            f"is writable and that no stale lock remains.\n\nLock error: {instance_lock.error()}",
        )
        return 1

    try:
        return _run_application(application, data_dir)
    finally:
        instance_lock.unlock()
