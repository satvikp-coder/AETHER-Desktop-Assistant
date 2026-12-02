"""AETHER's frameless command palette and approval experience."""

from __future__ import annotations

import html
import json
import math
import os
import platform
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import QEvent, QObject, QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QCloseEvent,
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QSpacerItem,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from aether.core.config import Settings
from aether.core.contracts import ApprovalRequest, ConfirmationHandler, EventHandler
from aether.ui.settings_dialog import SettingsDialog
from aether.ui.workers import (
    AgentRunner,
    AgentWorker,
    ModelPreparationWorker,
    ModelPreparer,
)


class ModelManagerView(ModelPreparer, Protocol):
    def selection_description(self) -> str:
        """Describe the configured model without preparing it."""


class VoiceView(Protocol):
    def toggle_listening(self) -> bool | None:
        """Toggle capture and return its state when the implementation knows it."""

    def speak(self, text: str) -> None:
        """Speak a response through the configured local voice pipeline."""


# The composition root owns concrete Agent and ToolRegistry construction.
AgentFactoryWithModel = Callable[[object, ConfirmationHandler, EventHandler], AgentRunner]


class Waveform(QWidget):
    """A lightweight voice-level animation painted without external assets."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._active = False
        self._phase = 0.0
        self._levels = [0.12] * 13
        self._timer = QTimer(self)
        self._timer.setInterval(48)
        self._timer.timeout.connect(self._advance)
        self.setMinimumWidth(74)
        self.setMaximumWidth(92)

    def set_active(self, active: bool) -> None:
        if self._active == active:
            return
        self._active = active
        if active:
            self._timer.start()
        else:
            self._timer.stop()
            self._levels = [0.12] * len(self._levels)
        self.update()

    def _advance(self) -> None:
        self._phase += 0.42
        self._levels = [
            0.18 + 0.72 * abs(math.sin(self._phase + index * 0.71))
            * (0.72 + 0.28 * math.sin(self._phase * 0.53 + index))
            for index in range(len(self._levels))
        ]
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # type: ignore[override]
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        width = 3.0
        spacing = 2.0
        total = len(self._levels) * (width + spacing) - spacing
        start_x = (self.width() - total) / 2
        center_y = self.height() / 2
        for index, level in enumerate(self._levels):
            color = QColor("#7f92ff" if self._active else "#526078")
            if self._active:
                color.setAlphaF(0.58 + 0.42 * level)
            painter.setBrush(QBrush(color))
            bar_height = max(3.0, level * (self.height() - 8))
            painter.drawRoundedRect(
                QRectF(start_x + index * (width + spacing), center_y - bar_height / 2, width, bar_height),
                1.5,
                1.5,
            )


class CommandInput(QPlainTextEdit):
    """Multiline input where Enter submits and Shift+Enter inserts a newline."""

    submitted = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # type: ignore[override]
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
            event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            event.accept()
            self.submitted.emit()
            return
        super().keyPressEvent(event)


class ConfirmationDialog(QDialog):
    """Show the complete approval request and default to a safe denial."""

    def __init__(self, request: ApprovalRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.request = request
        self._cleanup_checkboxes: list[QCheckBox] = []
        self._cleanup_paths: dict[QCheckBox, str] = {}
        self._email_fields: dict[str, QLineEdit] = {}
        self._email_body: QPlainTextEdit | None = None
        self.setWindowTitle("Approval required — AETHER")
        self.setModal(True)
        self.setMinimumWidth(620)
        self.resize(700, 720)
        risk = request.risk.value
        risk_color = {
            "READ_ONLY": "#73a7ff",
            "STATE_CHANGE": "#ffc46b",
            "DESTRUCTIVE": "#ff7885",
        }.get(risk, "#ffc46b")
        self.setStyleSheet(
            f"""
            QDialog {{ background: #0d111b; color: #e8edf8; }}
            QLabel {{ color: #e8edf8; }}
            QLabel#muted {{ color: #8d99af; }}
            QLabel#risk {{ color: {risk_color}; font-weight: 700; letter-spacing: 1px; }}
            QPlainTextEdit, QLineEdit {{ background: #090e17; color: #dce5f5; border: 1px solid #2b3548;
                border-radius: 8px; padding: 10px; selection-background-color: #536dfe; }}
            QCheckBox {{ color: #e8edf8; spacing: 8px; padding: 4px; }}
            QCheckBox::indicator {{ width: 16px; height: 16px; }}
            QScrollArea {{ background: #090e17; border: 1px solid #2b3548; border-radius: 8px; }}
            QPushButton {{ background: #202b3e; color: #edf1fa; border: 1px solid #34425b;
                border-radius: 7px; padding: 10px 20px; font-weight: 600; }}
            QPushButton:hover {{ background: #2b3952; }}
            QPushButton#approve {{ background: #596fe5; border: 0; }}
            QPushButton#approve:hover {{ background: #7188ff; }}
            """
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)

        risk_label = QLabel(f"{risk}  /  APPROVAL REQUIRED")
        risk_label.setObjectName("risk")
        layout.addWidget(risk_label)
        title = QLabel(request.tool_name)
        title.setFont(QFont("Segoe UI", 18, QFont.Weight.DemiBold))
        layout.addWidget(title)
        description = QLabel(request.description)
        description.setWordWrap(True)
        layout.addWidget(description)

        if request.tool_name in {"email_draft", "email_send_reply"}:
            self._add_email_review(layout)
        if risk == "DESTRUCTIVE":
            self._add_cleanup_selection(layout)

        arguments_heading = QLabel("EXACT ARGUMENTS — JSON")
        arguments_heading.setObjectName("muted")
        layout.addWidget(arguments_heading)
        arguments = QPlainTextEdit()
        arguments.setReadOnly(True)
        arguments.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        arguments.setPlainText(json.dumps(request.arguments, indent=2, ensure_ascii=False, default=str))
        arguments.setMinimumHeight(100)
        layout.addWidget(arguments, 1)

        targets_heading = QLabel("DECLARED TARGETS")
        targets_heading.setObjectName("muted")
        layout.addWidget(targets_heading)
        targets = QPlainTextEdit()
        targets.setReadOnly(True)
        targets.setMaximumHeight(80)
        targets.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        targets.setPlainText("\n".join(request.targets) if request.targets else "No targets declared by this tool.")
        layout.addWidget(targets)

        request_id = QLabel(f"Request ID: {request.request_id}")
        request_id.setObjectName("muted")
        layout.addWidget(request_id)
        warning = QLabel("Review the arguments and targets carefully. Closing this dialog denies the request.")
        warning.setObjectName("muted")
        warning.setWordWrap(True)
        layout.addWidget(warning)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        deny = QPushButton("Deny")
        deny.setDefault(True)
        deny.clicked.connect(self.reject)
        buttons.addWidget(deny)
        if self._cleanup_checkboxes:
            approve_selected = QPushButton("Approve selected")
            approve_selected.setObjectName("approve")
            approve_selected.clicked.connect(self._approve_selected)
            buttons.addWidget(approve_selected)
        approve = QPushButton("Approve all" if self._cleanup_checkboxes else "Approve once")
        approve.setObjectName("approve")
        approve.clicked.connect(self.accept)
        buttons.addWidget(approve)
        layout.addLayout(buttons)

    def _add_email_review(self, layout: QVBoxLayout) -> None:
        """Put the exact outgoing email fields above the raw JSON review."""
        heading = QLabel("EMAIL REVIEW — VERIFY THE EXACT CONTENT")
        heading.setObjectName("muted")
        layout.addWidget(heading)
        subject_key = "subject" if "subject" in self.request.arguments else "subject_contains"
        profile = QLineEdit(str(self.request.arguments.get("profile", "")))
        profile.setReadOnly(True)
        profile.setAccessibleName("Exact Chrome email profile")
        layout.addWidget(QLabel("Chrome profile"))
        layout.addWidget(profile)
        for label_text, key in (("Recipient", "to"), ("Subject", subject_key)):
            label = QLabel(label_text)
            layout.addWidget(label)
            field = QLineEdit(str(self.request.arguments.get(key, "")))
            field.setAccessibleName(f"Exact email {label_text.lower()}")
            field.setCursorPosition(0)
            self._email_fields[key] = field
            layout.addWidget(field)
        layout.addWidget(QLabel("Body — edits apply to this one approval"))
        body = QPlainTextEdit(str(self.request.arguments.get("body", "")))
        body.setAccessibleName("Exact email body")
        self._email_body = body
        body.setMinimumHeight(90)
        body.setMaximumHeight(150)
        layout.addWidget(body)

    def _add_cleanup_selection(self, layout: QVBoxLayout) -> None:
        """Create one checkbox for every path requested by destructive cleanup."""
        raw_paths = self.request.arguments.get("paths")
        if not isinstance(raw_paths, (list, tuple)):
            return
        paths = [path for path in raw_paths if isinstance(path, str)]
        if not paths or len(paths) != len(raw_paths):
            return
        heading = QLabel("CLEANUP REVIEW — TEMP/CACHE ITEMS ARE PRE-CHECKED; IMPORTANT FILES ARE NOT")
        heading.setObjectName("muted")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMaximumHeight(220)
        content = QWidget()
        paths_layout = QVBoxLayout(content)
        paths_layout.setContentsMargins(8, 6, 8, 6)
        paths_layout.setSpacing(3)
        important_suffixes = {
            ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".py", ".cpp",
            ".iso", ".exe", ".msi", ".jpg", ".jpeg", ".png", ".mp4", ".mkv",
        }
        safe_suffixes = {".tmp", ".log", ".cache", ".dmp", ".etl", ".bak"}
        groups: list[tuple[str, list[tuple[str, bool]]]] = []
        for raw_path in paths:
            path = Path(raw_path)
            important = path.suffix.casefold() in important_suffixes
            safe = not important and (
                path.suffix.casefold() in safe_suffixes
                or path.name.casefold() == "thumbs.db"
                or any(part.casefold() in {"temp", "tmp", "cache", "gpucache"} for part in path.parts)
            )
            groups.append(("Safe temp/cache files" if safe else "Important files requiring review", [(raw_path, safe)]))
        for group_name in ("Safe temp/cache files", "Important files requiring review"):
            entries = [entry for name, items in groups for entry in items if name == group_name]
            if not entries:
                continue
            group_label = QLabel(group_name)
            group_label.setObjectName("muted")
            paths_layout.addWidget(group_label)
            for raw_path, prechecked in entries:
                path = Path(raw_path)
                try:
                    size = f"{path.stat().st_size / 1_048_576:.2f} MiB"
                except OSError:
                    size = "size unavailable"
                checkbox = QCheckBox(f"{path.name} — {size}\n{raw_path}")
                checkbox.setChecked(prechecked)
                checkbox.setToolTip(f"{raw_path}\n{size}")
                self._cleanup_checkboxes.append(checkbox)
                self._cleanup_paths[checkbox] = raw_path
                paths_layout.addWidget(checkbox)
        paths_layout.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll)

    def accept(self) -> None:
        """Apply explicit email edits before releasing the waiting agent thread."""
        for key, field in self._email_fields.items():
            self.request.arguments[key] = field.text()
        if self._email_body is not None:
            self.request.arguments["body"] = self._email_body.toPlainText()
        super().accept()

    def _approve_selected(self) -> None:
        """Narrow the live request to checked paths, or deny an empty selection."""
        selected_paths = [self._cleanup_paths[checkbox] for checkbox in self._cleanup_checkboxes if checkbox.isChecked()]
        requested_paths = self.request.arguments.get("paths")
        if isinstance(requested_paths, list):
            # SafetyPolicy shallow-copies the argument mapping, so slice mutation
            # also narrows the original list subsequently dispatched by Agent.
            requested_paths[:] = selected_paths
        else:
            self.request.arguments["paths"] = selected_paths
        if selected_paths:
            self.accept()
        else:
            self.reject()


class MainWindow(QMainWindow):
    """Floating command palette; closing it only returns AETHER to the tray."""

    settings_saved = Signal(object)

    def __init__(
        self,
        settings: Settings,
        model_manager: ModelManagerView,
        agent_factory: AgentFactoryWithModel,
        voice: VoiceView | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self._model_manager = model_manager
        self._agent_factory = agent_factory
        self._voice = voice
        self._model: object | None = None
        self._worker: AgentWorker | None = None
        self._preparation: ModelPreparationWorker | None = None
        self._confirmation_dialog: ConfirmationDialog | None = None
        self._drag_offset: QPoint | None = None
        self._quitting = False
        self._voice_active = False
        self._chrome_profile_alias: str | None = None
        self._chrome_profile_description = ""

        self.setWindowTitle("AETHER")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(620, 520)
        self.resize(790, 660)
        self._build_ui()
        self._center_on_screen()
        self._escape = QShortcut(QKeySequence("Esc"), self)
        self._escape.setContext(Qt.ShortcutContext.WindowShortcut)
        self._escape.activated.connect(self.hide)
        self._update_hardware_label()
        self.append_message(
            "system",
            "AETHER is starting your private local runtime. Model preparation runs in the background.",
        )

    def _build_ui(self) -> None:
        outer = QWidget()
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(18, 18, 18, 18)
        self.setCentralWidget(outer)

        palette = QFrame()
        palette.setObjectName("palette")
        palette.setStyleSheet(
            """
            QFrame#palette { background: #0d111b; border: 1px solid #29344a; border-radius: 17px; }
            QWidget { color: #e8edf8; font-family: "Segoe UI"; }
            QLabel#brand { color: #f2f5ff; font-size: 18px; font-weight: 700; letter-spacing: 3px; }
            QLabel#subtitle, QLabel#muted, QLabel#hint { color: #8491a8; font-size: 11px; }
            QLabel#privacy { color: #9dafff; background: #19223a; border: 1px solid #2c3b66;
                border-radius: 9px; padding: 4px 9px; font-size: 10px; font-weight: 600; }
            QLabel#section { color: #aab6cc; font-size: 11px; font-weight: 600; letter-spacing: 1px; }
            QLabel#status { color: #b9c5d8; font-size: 12px; }
            QToolButton#hideButton { color: #8f9bb0; background: transparent; border: 0;
                border-radius: 12px; font-size: 20px; padding: 2px; }
            QToolButton#hideButton:hover { color: #ffffff; background: #252e40; }
            QPlainTextEdit#commandInput { background: #141b29; color: #f0f4fc; border: 1px solid #34415a;
                border-radius: 11px; padding: 12px; font-size: 15px; selection-background-color: #536dfe; }
            QPlainTextEdit#commandInput:focus { border: 1px solid #7188ff; }
            QPlainTextEdit#commandInput:disabled { color: #68748a; background: #111722; }
            QTextBrowser#executionLog { background: #090e17; color: #dce5f5; border: 1px solid #202b3e;
                border-radius: 11px; padding: 10px; font-size: 12px; }
            QPushButton#sendButton { background: #6176ed; color: white; border: 0; border-radius: 9px;
                padding: 10px 18px; font-weight: 600; min-width: 74px; }
            QPushButton#sendButton:hover { background: #7489ff; }
            QPushButton#sendButton:disabled { background: #2a3448; color: #748097; }
            QPushButton#sendButton[running="true"] { background: #4a3041; color: #ffb5bf; }
            QToolButton#voiceButton { background: #1a2333; color: #9aabce; border: 1px solid #303d55;
                border-radius: 9px; font-size: 17px; padding: 7px; }
            QToolButton#voiceButton:hover { background: #26334a; color: #cbd6ff; }
            QToolButton#voiceButton[active="true"] { color: #ff9daa; background: #382333; border-color: #82465c; }
            QProgressBar { background: #192234; border: 0; border-radius: 2px; max-height: 4px; }
            QProgressBar::chunk { background: #7086f5; border-radius: 2px; }
            QScrollBar:vertical { background: transparent; width: 8px; margin: 2px; }
            QScrollBar::handle:vertical { background: #344159; border-radius: 4px; min-height: 28px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            """
        )
        shadow = QGraphicsDropShadowEffect(palette)
        shadow.setBlurRadius(38)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 180))
        palette.setGraphicsEffect(shadow)
        outer_layout.addWidget(palette)
        layout = QVBoxLayout(palette)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(13)

        self._title_bar = QWidget()
        self._title_bar.installEventFilter(self)
        title_layout = QHBoxLayout(self._title_bar)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(10)
        icon_label = QLabel()
        icon = QIcon(str(self._asset_path()))
        pixmap = icon.pixmap(30, 30)
        if not pixmap.isNull():
            icon_label.setPixmap(pixmap)
        title_layout.addWidget(icon_label)
        brand_box = QVBoxLayout()
        brand_box.setSpacing(0)
        brand = QLabel("AETHER")
        brand.setObjectName("brand")
        subtitle = QLabel("LOCAL INTELLIGENCE")
        subtitle.setObjectName("subtitle")
        brand_box.addWidget(brand)
        brand_box.addWidget(subtitle)
        title_layout.addLayout(brand_box)
        title_layout.addStretch(1)
        privacy = QLabel("PRIVATE  •  ON DEVICE")
        privacy.setObjectName("privacy")
        title_layout.addWidget(privacy)
        hide_button = QToolButton()
        hide_button.setObjectName("hideButton")
        hide_button.setText("×")
        hide_button.setToolTip("Hide to system tray (Esc)")
        hide_button.clicked.connect(self.hide)
        title_layout.addWidget(hide_button)
        layout.addWidget(self._title_bar)

        input_label = QLabel("COMMAND")
        input_label.setObjectName("section")
        layout.addWidget(input_label)
        self.input = CommandInput()
        self.input.setObjectName("commandInput")
        self.input.setPlaceholderText("Ask AETHER to help, automate, or create…")
        self.input.setFixedHeight(88)
        self.input.setEnabled(False)
        self.input.submitted.connect(self._submit)
        layout.addWidget(self.input)

        command_controls = QHBoxLayout()
        self.voice_button = QToolButton()
        self.voice_button.setObjectName("voiceButton")
        self.voice_button.setText("◉")
        self.voice_button.setFixedSize(42, 38)
        self.voice_button.setToolTip("Toggle voice input")
        self.voice_button.setEnabled(self._voice is not None)
        self.voice_button.clicked.connect(self._toggle_voice)
        command_controls.addWidget(self.voice_button)
        self.waveform = Waveform()
        command_controls.addWidget(self.waveform)
        command_controls.addSpacerItem(QSpacerItem(8, 1, QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum))
        command_controls.addStretch(1)
        self.send_button = QPushButton("Run  ↵")
        self.send_button.setObjectName("sendButton")
        self.send_button.setEnabled(False)
        self.send_button.clicked.connect(self._send_clicked)
        command_controls.addWidget(self.send_button)
        layout.addLayout(command_controls)

        log_heading = QHBoxLayout()
        log_label = QLabel("ACTIVITY")
        log_label.setObjectName("section")
        log_heading.addWidget(log_label)
        log_heading.addStretch(1)
        live = QLabel("●  LIVE")
        live.setObjectName("muted")
        log_heading.addWidget(live)
        layout.addLayout(log_heading)
        self.log = QTextBrowser()
        self.log.setObjectName("executionLog")
        self.log.setOpenExternalLinks(False)
        self.log.setUndoRedoEnabled(False)
        layout.addWidget(self.log, 1)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        layout.addWidget(self.progress)
        self.status_label = QLabel("Preparing local model…")
        self.status_label.setObjectName("status")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.hardware_label = QLabel()
        self.hardware_label.setObjectName("muted")
        self.hardware_label.setWordWrap(True)
        layout.addWidget(self.hardware_label)

        footer = QHBoxLayout()
        hint = QLabel("Enter run   •   Shift+Enter new line   •   Esc hide   •   Alt+Space toggle")
        hint.setObjectName("hint")
        footer.addWidget(hint)
        footer.addStretch(1)
        grip = QSizeGrip(palette)
        grip.setFixedSize(14, 14)
        footer.addWidget(grip)
        layout.addLayout(footer)

    def _asset_path(self) -> Path:
        return Path(__file__).resolve().parent.parent / "assets" / "aether.svg"

    def _center_on_screen(self) -> None:
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            self.move(available.center() - self.rect().center())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # type: ignore[override]
        if watched is self._title_bar:
            if event.type() == QEvent.Type.MouseButtonPress:
                mouse = event
                if isinstance(mouse, QMouseEvent) and mouse.button() == Qt.MouseButton.LeftButton:
                    self._drag_offset = mouse.globalPosition().toPoint() - self.frameGeometry().topLeft()
                    return True
            elif event.type() == QEvent.Type.MouseMove:
                mouse = event
                if (
                    isinstance(mouse, QMouseEvent)
                    and self._drag_offset is not None
                    and mouse.buttons() & Qt.MouseButton.LeftButton
                ):
                    self.move(mouse.globalPosition().toPoint() - self._drag_offset)
                    return True
            elif event.type() == QEvent.Type.MouseButtonRelease:
                self._drag_offset = None
        return super().eventFilter(watched, event)

    def start(self) -> None:
        self.show_palette()
        self.start_model_preparation()

    def start_model_preparation(self) -> None:
        if self._preparation is not None and self._preparation.isRunning():
            return
        preparation = ModelPreparationWorker(self._model_manager, self)
        self._preparation = preparation
        preparation.progress_changed.connect(self._model_progress)
        preparation.model_prepared.connect(self._model_ready)
        preparation.preparation_failed.connect(self._model_failed)
        preparation.preparation_cancelled.connect(
            lambda: self.append_message("warning", "Model preparation was cancelled.")
        )
        preparation.finished.connect(self._preparation_finished)
        preparation.finished.connect(preparation.deleteLater)
        preparation.start()

    def _preparation_finished(self) -> None:
        self._preparation = None

    def _model_progress(self, message: str, percentage: object) -> None:
        self.status_label.setText(message)
        if isinstance(percentage, int):
            self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, percentage)))
        else:
            self.progress.setRange(0, 0)
        self.append_message("model", message if percentage is None else f"{message} ({percentage}%)")

    def _model_ready(self, model: object) -> None:
        self._model = model
        self.progress.hide()
        self.status_label.setText("Ready — your data stays on this device")
        self.input.setEnabled(True)
        self.send_button.setEnabled(True)
        self.input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        self._update_hardware_label()
        self.append_message("success", "Local model ready. What would you like to do?")

    def _model_failed(self, message: str) -> None:
        self._model = None
        self.progress.hide()
        self.status_label.setText("Model unavailable — check Settings and the activity log")
        self.input.setEnabled(False)
        self.send_button.setEnabled(False)
        self.append_message("error", f"Model preparation failed: {message}")

    def _update_hardware_label(self) -> None:
        try:
            selection = self._model_manager.selection_description()
        except Exception as exc:
            selection = f"model selection unavailable ({exc})"
        description = (
            f"{platform.system()} {platform.release()}  •  {os.cpu_count() or 1} logical CPUs  •  "
            f"{self.settings.model_threads} inference threads  •  {selection}"
        )
        self.hardware_label.setText(description)
        self.hardware_label.setToolTip(description)

    def _send_clicked(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.stop_agent()
        else:
            self._submit()

    def _submit(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        if self._model is None:
            self.append_message("warning", "The local model is not ready yet.")
            return
        text = self.input.toPlainText().strip()
        if not text:
            return
        model = self._model
        self.input.clear()
        self.append_message("user", text)
        self.status_label.setText("Thinking and executing locally…")

        def create_agent(confirmation: ConfirmationHandler, events: EventHandler) -> AgentRunner:
            return self._agent_factory(model, confirmation, events)

        agent_text = text
        if self._chrome_profile_alias is not None:
            agent_text = (
                f"If this request uses Chrome, Gmail, YouTube, or another browser tool, use the "
                f"in-memory Chrome profile alias {self._chrome_profile_alias!r} "
                f"({self._chrome_profile_description}), unless the user explicitly names another profile.\n\n"
                f"User request: {text}"
            )
        worker = AgentWorker(create_agent, agent_text, self)
        self._worker = worker
        worker.event_emitted.connect(self._agent_event)
        worker.confirmation_requested.connect(self._show_confirmation)
        worker.run_completed.connect(self._agent_completed)
        worker.run_failed.connect(self._agent_failed)
        worker.run_cancelled.connect(self._agent_cancelled)
        worker.finished.connect(self._agent_thread_finished)
        worker.finished.connect(worker.deleteLater)
        self._set_running(True)
        worker.start()

    def submit_command(self, text: str) -> None:
        """Submit a tray or integration command through the normal agent path."""
        command = text.strip()
        if not command:
            return
        self.show_palette()
        if self._worker is not None and self._worker.isRunning():
            self.append_message("warning", "Finish or stop the current command before starting another quick action.")
            return
        self.input.setPlainText(command)
        self._submit()

    def set_chrome_profile(self, alias: str | None, description: str = "") -> None:
        """Apply the tray's in-memory browser profile to subsequent agent prompts."""
        self._chrome_profile_alias = alias
        self._chrome_profile_description = description

    def _set_running(self, running: bool) -> None:
        self.send_button.setProperty("running", running)
        self.send_button.setText("Stop" if running else "Run  ↵")
        self.send_button.setEnabled(True)
        self.send_button.style().unpolish(self.send_button)
        self.send_button.style().polish(self.send_button)

    def stop_agent(self) -> None:
        if self._worker is None or not self._worker.isRunning():
            return
        self.status_label.setText("Stopping after the current model operation…")
        self.send_button.setEnabled(False)
        self._worker.stop()
        if self._confirmation_dialog is not None:
            self._confirmation_dialog.reject()

    def _agent_event(self, event: str, message: str) -> None:
        self.append_message(event, message)
        if message:
            self.status_label.setText(message)

    def _agent_completed(self, response: str) -> None:
        self.append_message("assistant", response)
        self.status_label.setText("Ready")
        if self._voice is not None and self.settings.voice_enabled and response.strip():
            try:
                self._voice.speak(response)
            except Exception as exc:
                self.append_message("warning", f"Spoken response unavailable: {exc}")

    def _agent_failed(self, message: str) -> None:
        self.append_message("error", message)
        self.status_label.setText("The command failed — review the activity log")

    def _agent_cancelled(self) -> None:
        self.append_message("warning", "Command cancelled. Any pending action was denied.")
        self.status_label.setText("Ready")

    def _agent_thread_finished(self) -> None:
        if self._confirmation_dialog is not None:
            self._confirmation_dialog.reject()
        self._worker = None
        if not self._quitting:
            self._set_running(False)
            self.send_button.setEnabled(self._model is not None)

    def _show_confirmation(self, request_object: object) -> None:
        if not isinstance(request_object, ApprovalRequest):
            self.append_message("error", "Received an invalid approval request; the action was denied.")
            if self._worker is not None:
                self._worker.stop()
            return
        worker = self._worker
        if worker is None or worker.cancellation_requested:
            return
        self.show_palette()
        dialog = ConfirmationDialog(request_object, self)
        self._confirmation_dialog = dialog
        try:
            approved = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self._confirmation_dialog = None
        worker.resolve_confirmation(request_object.request_id, approved)

    def append_message(self, kind: str, message: str) -> None:
        colors = {
            "user": "#91a7ff",
            "assistant": "#dce6f7",
            "success": "#76d9ad",
            "error": "#ff8c99",
            "warning": "#ffc778",
            "tool": "#7ed6df",
            "model": "#a5b3ce",
            "voice": "#d8a3ff",
            "system": "#8c9bb3",
            "status": "#9aa8bd",
        }
        color = colors.get(kind.lower(), "#aab8cd")
        timestamp = datetime.now().strftime("%H:%M:%S")
        label = html.escape(kind.upper())
        safe_message = html.escape(message).replace("\n", "<br>")
        self.log.append(
            f'<div style="margin:3px 0 8px 0"><span style="color:#596980">{timestamp}</span>'
            f' <span style="color:{color};font-weight:600">{label}</span><br>'
            f'<span style="color:{color}">{safe_message}</span></div>'
        )
        scrollbar = self.log.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def log_message(self, kind: str, message: str) -> None:
        """Public entry point for composition-root dependency/status messages."""
        self.append_message(kind, message)

    def toggle_visibility(self) -> None:
        if self.isVisible():
            self.hide()
        else:
            self.show_palette()

    def show_palette(self) -> None:
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()
        if self.input.isEnabled():
            self.input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.settings, self)
        dialog.settings_saved.connect(self.settings_saved)
        dialog.exec()

    def apply_settings(self, settings: Settings) -> None:
        self.settings = settings
        self._update_hardware_label()

    def set_voice(self, voice: VoiceView | None) -> None:
        self._voice = voice
        self.voice_button.setEnabled(voice is not None)
        if voice is None:
            self._set_voice_active(False)

    def _toggle_voice(self) -> None:
        if self._voice is None:
            self.append_message("warning", "Voice support is unavailable. Enable it in Settings and install its dependencies.")
            return
        try:
            listening = self._voice.toggle_listening()
            self._set_voice_active(listening if isinstance(listening, bool) else not self._voice_active)
        except Exception as exc:
            self._set_voice_active(False)
            self.append_message("error", f"Voice input failed: {exc}")

    def handle_voice_text(self, text: str) -> None:
        self.show_palette()
        self.append_message("voice", text)
        self.input.setPlainText(text)
        if self._model is not None and (self._worker is None or not self._worker.isRunning()):
            self._submit()
        elif self._model is None:
            self.append_message("warning", "Voice text received, but the language model is not ready.")

    def handle_voice_event(self, event: str, status: str) -> None:
        self.append_message(event or "voice", status)
        self.status_label.setText(status)
        normalized = status.casefold()
        if "listening…" in normalized and "push-to-talk" in normalized:
            self._set_voice_active(True)
        elif event in {"transcribing", "error", "speaking"} or any(
            phrase in normalized
            for phrase in ("no speech", "stopped", "disabled", "unavailable", "cancelled", "wake word")
        ):
            self._set_voice_active(False)

    def handle_voice_status(self, status: str) -> None:
        """Compatibility entry point for single-argument voice callbacks."""
        normalized = status.casefold()
        self.handle_voice_event("voice", status)
        if "listening" in normalized and "not" not in normalized and "stop" not in normalized:
            self._set_voice_active(True)

    def _set_voice_active(self, active: bool) -> None:
        self._voice_active = active
        self.waveform.set_active(active)
        self.voice_button.setProperty("active", active)
        self.voice_button.setToolTip("Stop voice input" if active else "Toggle voice input")
        self.voice_button.style().unpolish(self.voice_button)
        self.voice_button.style().polish(self.voice_button)

    def closeEvent(self, event: QCloseEvent) -> None:  # type: ignore[override]
        if self._quitting:
            event.accept()
            return
        event.ignore()
        self.hide()

    def shutdown(self) -> None:
        """Release approval waits and join every QThread before process exit."""
        self._quitting = True
        if self._confirmation_dialog is not None:
            self._confirmation_dialog.reject()
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait()
        if self._preparation is not None and self._preparation.isRunning():
            self._preparation.stop()
            self._preparation.wait()
        self.waveform.set_active(False)
        self.hide()
