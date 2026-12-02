"""Settings editor for models, voice, startup, and friendly path aliases."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import fields, replace
from pathlib import Path
from typing import Literal

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aether.core.config import DEFAULT_NIM_MODEL, Settings

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "AETHER"
_NIM_MODELS = (
    ("Lightning 30B", "nvidia/nemotron-3.5-lightning-30b-a3b"),
    ("Super VL 120B", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
    ("Ultra 550B", "nvidia/nemotron-3-ultra-550b-a55b"),
)
_DEFAULT_NIM_MODEL = DEFAULT_NIM_MODEL


def _startup_command() -> str:
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([sys.executable])
    return subprocess.list2cmdline([sys.executable, "-m", "aether"])


def apply_startup_setting(enabled: bool) -> None:
    """Synchronize the per-user Windows Run key without requiring elevation."""
    if sys.platform != "win32":
        if enabled:
            raise ValueError("Automatic startup is currently supported only on Windows.")
        return
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, _RUN_VALUE, 0, winreg.REG_SZ, _startup_command())
        else:
            try:
                winreg.DeleteValue(key, _RUN_VALUE)
            except FileNotFoundError:
                return


class AliasEditor(QWidget):
    """A compact two-column editor with accessible add/remove/browse actions."""

    def __init__(
        self,
        title: str,
        explanation: str,
        aliases: dict[str, str],
        browse_kind: Literal["project", "chrome_profile"],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._browse_kind = browse_kind
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        heading = QLabel(title)
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)
        description = QLabel(explanation)
        description.setObjectName("muted")
        description.setWordWrap(True)
        layout.addWidget(description)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(("Alias", "Folder" if browse_kind == "project" else "Chrome profile"))
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(132)
        self.table.setToolTip("Double-click a cell to edit it")
        layout.addWidget(self.table)

        controls = QHBoxLayout()
        add_button = QPushButton("Add alias")
        add_button.clicked.connect(self.add_alias)
        remove_button = QPushButton("Remove selected")
        remove_button.clicked.connect(self.remove_selected)
        browse_button = QPushButton("Browse…")
        browse_button.clicked.connect(self.browse)
        controls.addWidget(add_button)
        controls.addWidget(remove_button)
        controls.addStretch(1)
        controls.addWidget(browse_button)
        layout.addLayout(controls)

        for alias, value in aliases.items():
            self._append_row(alias, value)

    def _append_row(self, alias: str = "", value: str = "") -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(alias))
        self.table.setItem(row, 1, QTableWidgetItem(value))

    def add_alias(self) -> None:
        self._append_row()
        self.table.setCurrentCell(self.table.rowCount() - 1, 0)
        self.table.editItem(self.table.item(self.table.rowCount() - 1, 0))

    def remove_selected(self) -> None:
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    def browse(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "Select a folder")
        if not selected:
            return
        row = self.table.currentRow()
        if row < 0:
            self._append_row(value=selected)
            row = self.table.rowCount() - 1
        value = Path(selected).name if self._browse_kind == "chrome_profile" else selected
        self.table.setItem(row, 1, QTableWidgetItem(value))

    def aliases(self) -> dict[str, str]:
        result: dict[str, str] = {}
        seen: set[str] = set()
        for row in range(self.table.rowCount()):
            alias_item = self.table.item(row, 0)
            value_item = self.table.item(row, 1)
            alias = alias_item.text().strip() if alias_item else ""
            value = value_item.text().strip() if value_item else ""
            if not alias and not value:
                continue
            if not alias or not value:
                raise ValueError(f"Row {row + 1} in {self._browse_kind} aliases needs both an alias and a value.")
            folded = alias.casefold()
            if folded in seen:
                raise ValueError(f"The alias {alias!r} is used more than once.")
            seen.add(folded)
            result[alias] = value
        return result


class SettingsDialog(QDialog):
    """Validate and atomically persist all user-editable preferences."""

    settings_saved = Signal(object)

    def __init__(self, settings: Settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._clear_nim_key = False
        self.setWindowTitle("AETHER Settings")
        self.setModal(True)
        self.setMinimumWidth(680)
        self.resize(720, 780)
        self.setStyleSheet(
            """
            QDialog, QScrollArea, QWidget#scrollContent { background: #0d111b; color: #e8edf8; }
            QLabel { color: #e8edf8; }
            QLabel#muted { color: #8d99af; font-size: 12px; }
            QLabel#sectionTitle { color: #aebdff; font-size: 15px; font-weight: 600; }
            QLineEdit, QComboBox, QSpinBox, QTableWidget {
                background: #141b29; color: #e8edf8; border: 1px solid #2b3548;
                border-radius: 7px; padding: 7px; selection-background-color: #536dfe;
            }
            QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QTableWidget:focus { border-color: #7188ff; }
            QLabel#cloudWarning { color: #ffd2a0; background: #292117; border: 1px solid #5d4930;
                border-radius: 8px; padding: 10px; }
            QLabel#keyStatus { color: #a8b7d2; font-size: 11px; }
            QComboBox QAbstractItemView { background: #141b29; color: #e8edf8; }
            QTableWidget { gridline-color: #253044; alternate-background-color: #111825; padding: 0; }
            QHeaderView::section { background: #1a2333; color: #aebbd0; border: 0; padding: 7px; }
            QGroupBox { border: 1px solid #273247; border-radius: 10px; margin-top: 12px; padding: 12px; }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; color: #aebdff; padding: 0 5px; }
            QPushButton { background: #202b3e; color: #edf1fa; border: 1px solid #34425b; border-radius: 7px; padding: 8px 13px; }
            QPushButton:hover { background: #2b3952; border-color: #6178bd; }
            QPushButton#saveButton { background: #6176ed; border: 0; font-weight: 600; }
            QPushButton#saveButton:hover { background: #7589ff; }
            QCheckBox { color: #dbe3f2; spacing: 8px; }
            QCheckBox::indicator { width: 16px; height: 16px; }
            QScrollBar:vertical { background: transparent; width: 9px; }
            QScrollBar::handle:vertical { background: #35425a; border-radius: 4px; min-height: 25px; }
            """
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 18, 18, 18)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content.setObjectName("scrollContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(2, 2, 12, 2)
        layout.setSpacing(16)

        model_group = QGroupBox("Local language model")
        model_form = QFormLayout(model_group)
        self.model_repo = QLineEdit(settings.model_repo or "")
        self.model_repo.setPlaceholderText("Optional Hugging Face repository, e.g. user/model-GGUF")
        self.model_filename = QLineEdit(settings.model_filename or "")
        self.model_filename.setPlaceholderText("Optional model filename, e.g. model-q4.gguf")
        model_form.addRow("Model repository", self.model_repo)
        model_form.addRow("Model filename", self.model_filename)
        model_note = QLabel("Leave both blank to use AETHER's default local model. Changes take effect after restarting AETHER.")
        model_note.setObjectName("muted")
        model_note.setWordWrap(True)
        model_form.addRow(model_note)
        layout.addWidget(model_group)

        nim_group = QGroupBox("NVIDIA NIM — optional cloud fallback")
        nim_layout = QVBoxLayout(nim_group)
        self.nim_enabled = QCheckBox("Enable NVIDIA NIM when local inference is unavailable")
        self.nim_enabled.setChecked(bool(getattr(settings, "nim_enabled", False)))
        nim_layout.addWidget(self.nim_enabled)
        nim_details = QWidget()
        nim_form = QFormLayout(nim_details)
        nim_form.setContentsMargins(0, 0, 0, 0)
        self.nim_model = QComboBox()
        for label, model_id in _NIM_MODELS:
            self.nim_model.addItem(label, model_id)
        configured_model = str(getattr(settings, "nim_model", _DEFAULT_NIM_MODEL) or _DEFAULT_NIM_MODEL)
        model_index = self.nim_model.findData(configured_model)
        if model_index < 0:
            self.nim_model.addItem(configured_model, configured_model)
            model_index = self.nim_model.count() - 1
        self.nim_model.setCurrentIndex(model_index)
        nim_form.addRow("Cloud model", self.nim_model)
        self.nim_timeout_seconds = QSpinBox()
        self.nim_timeout_seconds.setRange(1, 300)
        self.nim_timeout_seconds.setSuffix(" seconds")
        self.nim_timeout_seconds.setValue(int(getattr(settings, "nim_timeout_seconds", 30)))
        nim_form.addRow("Request timeout", self.nim_timeout_seconds)
        self.nim_api_key = QLineEdit()
        self.nim_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.nim_api_key.setPlaceholderText("Leave blank to preserve the saved key")
        self.nim_api_key.setAccessibleName("New NVIDIA NIM API key")
        self.nim_api_key.setClearButtonEnabled(True)
        self.nim_api_key.textChanged.connect(self._nim_key_changed)
        nim_form.addRow("API key", self.nim_api_key)
        key_controls = QHBoxLayout()
        self.nim_key_status = QLabel("Keys use the OS credential store and are never written to config.json.")
        self.nim_key_status.setObjectName("keyStatus")
        self.nim_key_status.setWordWrap(True)
        key_controls.addWidget(self.nim_key_status, 1)
        self.clear_nim_key = QPushButton("Clear saved key")
        self.clear_nim_key.clicked.connect(self._mark_nim_key_cleared)
        key_controls.addWidget(self.clear_nim_key)
        nim_form.addRow(key_controls)
        cloud_warning = QLabel(
            "Cloud privacy: when fallback is used, prompts, model responses, and relevant tool or "
            "document context are sent to NVIDIA-hosted NIM. Local-only mode never uses this service."
        )
        cloud_warning.setObjectName("cloudWarning")
        cloud_warning.setWordWrap(True)
        nim_form.addRow(cloud_warning)
        self.nim_cloud_consent = QCheckBox(
            "I explicitly consent to sending prompts and relevant tool context to NVIDIA NIM for cloud fallback."
        )
        self.nim_cloud_consent.setChecked(bool(getattr(settings, "nim_cloud_consent", False)))
        nim_form.addRow(self.nim_cloud_consent)
        nim_layout.addWidget(nim_details)
        nim_details.setToolTip("These controls may be configured before enabling fallback; only consent and a saved key permit cloud use.")
        layout.addWidget(nim_group)

        voice_group = QGroupBox("Voice and activation")
        voice_layout = QVBoxLayout(voice_group)
        whisper_row = QFormLayout()
        self.whisper_model = QComboBox()
        self.whisper_model.addItems(("tiny.en", "base.en", "small.en"))
        self.whisper_model.setCurrentText(settings.whisper_model)
        whisper_row.addRow("Whisper model", self.whisper_model)
        voice_layout.addLayout(whisper_row)
        self.voice_enabled = QCheckBox("Enable push-to-talk voice input and spoken responses")
        self.voice_enabled.setChecked(settings.voice_enabled)
        self.wake_word_enabled = QCheckBox("Listen for the wake word while AETHER is running")
        self.wake_word_enabled.setChecked(settings.wake_word_enabled)
        self.wake_word_enabled.setEnabled(settings.voice_enabled)
        self.voice_enabled.toggled.connect(self.wake_word_enabled.setEnabled)
        self.startup_enabled = QCheckBox("Launch AETHER when I sign in to Windows")
        self.startup_enabled.setChecked(settings.startup_enabled)
        self.start_in_tray = QCheckBox("Start in system tray")
        tray_setting_available = "start_in_tray" in {item.name for item in fields(Settings)}
        self.start_in_tray.setChecked(bool(getattr(settings, "start_in_tray", True)))
        self.start_in_tray.setEnabled(tray_setting_available)
        if not tray_setting_available:
            self.start_in_tray.setToolTip("Background startup is always enabled in this version.")
        else:
            self.start_in_tray.setToolTip("Model, voice, and Alt+Space remain active while the palette is hidden.")
        voice_layout.addWidget(self.voice_enabled)
        voice_layout.addWidget(self.wake_word_enabled)
        voice_layout.addWidget(self.startup_enabled)
        voice_layout.addWidget(self.start_in_tray)
        layout.addWidget(voice_group)

        self.project_editor = AliasEditor(
            "Project folder aliases",
            "Use short names such as “website” in commands instead of full project paths.",
            settings.project_folders,
            "project",
        )
        self.chrome_editor = AliasEditor(
            "Chrome profile aliases",
            "Map friendly names to Chrome profile folders such as “Default” or “Profile 1”. Browsing stores the selected folder name.",
            settings.chrome_profile_aliases,
            "chrome_profile",
        )
        layout.addWidget(self.project_editor)
        layout.addWidget(self.chrome_editor)
        layout.addStretch(1)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        save_button.setObjectName("saveButton")
        save_button.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def _nim_key_changed(self, text: str) -> None:
        if text:
            self._clear_nim_key = False
            self.nim_key_status.setText("A new key will be saved securely when you select Save.")

    def _mark_nim_key_cleared(self) -> None:
        self.nim_api_key.clear()
        self._clear_nim_key = True
        self.nim_key_status.setText("The saved key will be cleared when you select Save.")

    def _persist_nim_credentials(self) -> None:
        """The key never enters Settings, JSON, logs, or the settings_saved signal."""
        key = self.nim_api_key.text().strip()
        if not key and not self._clear_nim_key:
            return
        from aether.core import credentials

        if key:
            save = getattr(credentials, "save_nim_api_key", None)
            if not callable(save):
                save = credentials.save_nvidia_api_key
            save(key)
            self.nim_api_key.clear()
            self._clear_nim_key = False
            return
        if self._clear_nim_key:
            delete = getattr(credentials, "delete_nim_api_key", None)
            if not callable(delete):
                delete = getattr(credentials, "delete_nvidia_api_key", None)
            if not callable(delete):
                delete = getattr(credentials, "clear_nim_api_key", None)
            if not callable(delete):
                raise RuntimeError("This credential store does not provide a Clear saved key operation.")
            delete()
            self._clear_nim_key = False

    def accept(self) -> None:
        try:
            values = dict(
                model_repo=self.model_repo.text().strip() or None,
                model_filename=self.model_filename.text().strip() or None,
                whisper_model=self.whisper_model.currentText(),
                voice_enabled=self.voice_enabled.isChecked(),
                wake_word_enabled=self.wake_word_enabled.isChecked(),
                startup_enabled=self.startup_enabled.isChecked(),
                project_folders=self.project_editor.aliases(),
                chrome_profile_aliases=self.chrome_editor.aliases(),
                nim_enabled=self.nim_enabled.isChecked(),
                nim_model=self.nim_model.currentData(),
                nim_timeout_seconds=self.nim_timeout_seconds.value(),
                nim_cloud_consent=self.nim_cloud_consent.isChecked(),
            )
            setting_names = {item.name for item in fields(Settings)}
            if "start_in_tray" in setting_names:
                values["start_in_tray"] = self.start_in_tray.isChecked()
            # Forward-compatible with cores before/after NIM fields were added.
            candidate = replace(
                self._settings,
                **{name: value for name, value in values.items() if name in setting_names},
            )
            candidate.validate()
            previous_startup = self._settings.startup_enabled
            apply_startup_setting(candidate.startup_enabled)
            try:
                self._persist_nim_credentials()
                candidate.save()
            except Exception as save_exc:
                try:
                    apply_startup_setting(previous_startup)
                except Exception as rollback_exc:
                    raise OSError(
                        f"Settings could not be saved ({save_exc}); restoring the previous startup "
                        f"option also failed ({rollback_exc})."
                    ) from save_exc
                raise
            for item in fields(Settings):
                setattr(self._settings, item.name, getattr(candidate, item.name))
            self.settings_saved.emit(self._settings)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
            QMessageBox.critical(self, "Could not save settings", str(exc))
            return
        super().accept()
