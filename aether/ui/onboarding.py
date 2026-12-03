"""First-run consent and onboarding persistence for AETHER."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from aether.core.config import Settings, app_data_dir


def should_show_onboarding(config_was_absent: bool, data_dir: Path | None = None) -> bool:
    """Return whether first-run consent is needed without changing Settings.

    Existing installations without an onboarding file are treated as already
    onboarded. An explicit false flag resumes an interrupted first run, while a
    true flag suppresses onboarding even if the settings file was later removed.
    """
    directory = data_dir or app_data_dir()
    path = directory / "onboarding.json"
    if not path.exists():
        return config_was_absent
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read onboarding status from {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Onboarding status in {path} must be a JSON object.")
    if "first_run_complete" not in payload:
        return config_was_absent
    complete = payload["first_run_complete"]
    if not isinstance(complete, bool):
        raise ValueError(f"first_run_complete in {path} must be true or false.")
    return not complete


def mark_first_run_complete(data_dir: Path | None = None) -> Path:
    """Atomically record first-run completion in AETHER's app-data directory."""
    directory = data_dir or app_data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "onboarding.json"
    handle, temporary_name = tempfile.mkstemp(prefix="onboarding-", suffix=".json", dir=directory)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"first_run_complete": True}, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return path


class OnboardingDialog(QDialog):
    """Explain the initial local-model download before any worker is started."""

    def __init__(
        self,
        settings: Settings,
        selection_description: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Welcome to AETHER")
        self.setModal(True)
        self.setMinimumWidth(570)
        self.setStyleSheet(
            """
            QDialog { background: #0d111b; color: #e8edf8; }
            QLabel { color: #e8edf8; }
            QLabel#muted { color: #9aa8bd; }
            QLabel#downloadWarning { color: #ffd18a; background: #292234;
                border: 1px solid #594564; border-radius: 8px; padding: 12px; }
            QFrame#selection { background: #141b29; border: 1px solid #2b3548; border-radius: 8px; }
            QCheckBox { color: #dbe3f2; spacing: 8px; padding: 6px 0; }
            QCheckBox::indicator { width: 17px; height: 17px; }
            QPushButton { background: #202b3e; color: #edf1fa; border: 1px solid #34425b;
                border-radius: 7px; padding: 9px 18px; font-weight: 600; }
            QPushButton:hover { background: #2b3952; }
            QPushButton#continueButton { background: #0A84FF; border: 0; }
            QPushButton#continueButton:hover { background: #339DFF; }
            """
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 24, 26, 22)
        layout.setSpacing(14)

        eyebrow = QLabel("WELCOME TO AETHER")
        eyebrow.setObjectName("muted")
        layout.addWidget(eyebrow)
        title = QLabel("Your local-first personal assistant")
        title.setFont(QFont("Segoe UI", 20, QFont.Weight.DemiBold))
        layout.addWidget(title)
        introduction = QLabel(
            "AETHER runs commands through a language model on this device, with voice and "
            "Alt+Space available in the background. Review the initial setup before preparation begins."
        )
        introduction.setObjectName("muted")
        introduction.setWordWrap(True)
        layout.addWidget(introduction)

        selection = QFrame()
        selection.setObjectName("selection")
        selection_layout = QVBoxLayout(selection)
        selection_layout.setContentsMargins(13, 11, 13, 11)
        selection_heading = QLabel("SELECTED MODEL & HARDWARE")
        selection_heading.setObjectName("muted")
        selection_layout.addWidget(selection_heading)
        selection_label = QLabel(selection_description)
        selection_label.setWordWrap(True)
        selection_layout.addWidget(selection_label)
        layout.addWidget(selection)

        warning = QLabel(
            "Multi-GB download: if the selected model is not cached, AETHER will download "
            "several gigabytes of model data. This can take a while and use significant disk "
            "space and network data. The model is then loaded into local memory."
        )
        warning.setObjectName("downloadWarning")
        warning.setWordWrap(True)
        layout.addWidget(warning)

        self.startup_enabled = QCheckBox("Launch AETHER when I sign in to Windows")
        self.startup_enabled.setChecked(settings.startup_enabled)
        self.startup_enabled.setEnabled(sys.platform == "win32")
        if sys.platform != "win32":
            self.startup_enabled.setToolTip("Automatic sign-in startup is currently supported only on Windows.")
        layout.addWidget(self.startup_enabled)

        background_note = QLabel(
            "After Continue, AETHER starts in the system tray. Model preparation, voice, and the "
            "global hotkey keep running while the palette is hidden. Optional NVIDIA NIM cloud "
            "fallback is off until you grant explicit consent in Settings."
        )
        background_note.setObjectName("muted")
        background_note.setWordWrap(True)
        layout.addWidget(background_note)
        privacy = QLabel("You can change the model, voice, cloud fallback, aliases, and startup option later in Settings.")
        privacy.setObjectName("muted")
        privacy.setWordWrap(True)
        layout.addWidget(privacy)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        continue_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        continue_button.setText("Continue")
        continue_button.setObjectName("continueButton")
        continue_button.setDefault(True)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel_button.setText("Quit")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
