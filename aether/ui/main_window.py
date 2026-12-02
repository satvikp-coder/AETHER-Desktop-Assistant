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

from PySide6.QtCore import (
    Property,
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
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
    QRadialGradient,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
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


class StatusDot(QWidget):
    """A single, restrained accent pulse that never restarts on log activity."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._glow = 0.35
        self._color = QColor("#8296ff")
        self.setFixedSize(16, 16)
        self.setAccessibleName("Runtime status")
        self._pulse = QPropertyAnimation(self, b"glow", self)
        self._pulse.setDuration(1900)
        self._pulse.setStartValue(0.18)
        self._pulse.setKeyValueAt(0.5, 0.92)
        self._pulse.setEndValue(0.18)
        self._pulse.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._pulse.setLoopCount(-1)

    def _get_glow(self) -> float:
        return self._glow

    def _set_glow(self, value: float) -> None:
        self._glow = value
        self.update()

    glow = Property(float, _get_glow, _set_glow)

    def set_tone(self, tone: str) -> None:
        colors = {
            "ready": "#73e2bd",
            "working": "#8296ff",
            "cloud": "#c49bff",
            "warning": "#ffc778",
            "error": "#ff8295",
        }
        self._color = QColor(colors.get(tone, colors["working"]))
        self.update()

    def showEvent(self, event: QShowEvent) -> None:  # type: ignore[override]
        super().showEvent(event)
        if self._pulse.state() != QAbstractAnimation.State.Running:
            self._pulse.start()

    def hideEvent(self, event: QEvent) -> None:  # type: ignore[override]
        self._pulse.stop()
        super().hideEvent(event)

    def shutdown(self) -> None:
        self._pulse.stop()

    def paintEvent(self, event: QPaintEvent) -> None:  # type: ignore[override]
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = self.rect().center()
        halo_color = QColor(self._color)
        halo_color.setAlphaF(0.04 + self._glow * 0.15)
        halo = QRadialGradient(center, 8.0)
        halo.setColorAt(0.0, halo_color)
        halo_color.setAlpha(0)
        halo.setColorAt(1.0, halo_color)
        painter.fillRect(self.rect(), halo)
        painter.setPen(Qt.PenStyle.NoPen)
        core = QColor(self._color)
        core.setAlphaF(0.72 + self._glow * 0.28)
        painter.setBrush(core)
        painter.drawEllipse(center, 3.2 + self._glow * 0.45, 3.2 + self._glow * 0.45)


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
        if active and self.isVisible():
            self._timer.start()
        else:
            self._timer.stop()
        if not active:
            self._levels = [0.12] * len(self._levels)
        self.update()

    def showEvent(self, event: QShowEvent) -> None:  # type: ignore[override]
        super().showEvent(event)
        if self._active:
            self._timer.start()

    def hideEvent(self, event: QEvent) -> None:  # type: ignore[override]
        self._timer.stop()
        super().hideEvent(event)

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
        self._runtime_cloud_active = False
        self._worker: AgentWorker | None = None
        self._preparation: ModelPreparationWorker | None = None
        self._confirmation_dialog: ConfirmationDialog | None = None
        self._drag_offset: QPoint | None = None
        self._quitting = False
        self._voice_active = False
        self._chrome_profile_alias: str | None = None
        self._chrome_profile_description = ""
        self._visible_intent = False
        self._visibility_animation: QParallelAnimationGroup | None = None
        self._animation_kind: str | None = None
        self._rest_geometry = QRect()
        self._tray_hide_timer = QTimer(self)
        self._tray_hide_timer.setSingleShot(True)
        self._tray_hide_timer.timeout.connect(self.hide_palette)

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
        self._escape.activated.connect(self.hide_palette)
        self._update_hardware_label()
        self.append_message(
            "system",
            "AETHER is starting your private local runtime. Model preparation runs in the background.",
        )

    def _build_ui(self) -> None:
        outer = QWidget()
        outer.setObjectName("animationSurface")
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(20, 20, 20, 20)
        self.setCentralWidget(outer)
        # Opacity lives on the central surface, never on the translucent native
        # window. This avoids Windows QPA opacity/translucency conflicts.
        self._opacity_effect = QGraphicsOpacityEffect(outer)
        self._opacity_effect.setOpacity(1.0)
        outer.setGraphicsEffect(self._opacity_effect)

        palette = QFrame()
        palette.setObjectName("palette")
        palette.setStyleSheet(
            """
            QFrame#palette { background: #0c121e; border: 1px solid #303d59; border-radius: 19px; }
            QWidget { color: #e8edf8; font-family: "Segoe UI"; }
            QLabel#brand { color: #f5f7ff; font-size: 19px; font-weight: 700; letter-spacing: 4px; }
            QLabel#subtitle, QLabel#muted, QLabel#hint { color: #8998b3; font-size: 11px; }
            QLabel#subtitle { color: #8296c9; font-size: 9px; font-weight: 600; letter-spacing: 2px; }
            QLabel#privacy { color: #acbaff; background: #18243d; border: 1px solid #354a7c;
                border-radius: 10px; padding: 5px 10px; font-size: 10px; font-weight: 600; }
            QLabel#privacy[cloud="true"] { color: #ddc3ff; background: #28203e; border-color: #604885; }
            QLabel#section { color: #9fadd0; font-size: 10px; font-weight: 700; letter-spacing: 2px; }
            QLabel#status { color: #c4cee0; font-size: 12px; }
            QToolButton#hideButton { color: #8f9bb0; background: transparent; border: 0;
                border-radius: 12px; font-size: 20px; padding: 2px; }
            QToolButton#hideButton:hover { color: #ffffff; background: #252e40; }
            QPlainTextEdit#commandInput { background: #131d2e; color: #f3f6ff; border: 1px solid #354763;
                border-radius: 13px; padding: 13px; font-size: 15px; selection-background-color: #536dfe; }
            QPlainTextEdit#commandInput:focus { border: 1px solid #7e94ff; background: #152136; }
            QPlainTextEdit#commandInput:disabled { color: #68748a; background: #111722; }
            QTextBrowser#executionLog { background: #080e18; color: #dce5f5; border: 1px solid #25334b;
                border-radius: 13px; padding: 9px; font-size: 12px; }
            QPushButton#sendButton { background: #667df2; color: white; border: 1px solid #8195ff; border-radius: 10px;
                padding: 10px 19px; font-weight: 600; min-width: 74px; }
            QPushButton#sendButton:hover { background: #7b90ff; border-color: #a9b7ff; }
            QPushButton#sendButton:disabled { background: #2a3448; color: #748097; border-color: #2a3448; }
            QPushButton#sendButton[running="true"] { background: #4a3041; color: #ffb5bf; border-color: #79465c; }
            QPushButton#retryButton { background: #282139; color: #e2c7ff; border: 1px solid #604b80;
                border-radius: 8px; padding: 5px 11px; font-size: 11px; font-weight: 600; }
            QPushButton#retryButton:hover { background: #3a2c52; border-color: #9678c4; }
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
        shadow.setBlurRadius(42)
        shadow.setOffset(0, 9)
        shadow.setColor(QColor(20, 29, 68, 205))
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
        self.privacy_label = QLabel("PRIVATE  •  ON DEVICE")
        self.privacy_label.setObjectName("privacy")
        title_layout.addWidget(self.privacy_label)
        hide_button = QToolButton()
        hide_button.setObjectName("hideButton")
        hide_button.setText("×")
        hide_button.setToolTip("Hide to system tray (Esc) — AETHER keeps running")
        hide_button.clicked.connect(self.hide_palette)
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
        status_row = QHBoxLayout()
        status_row.setSpacing(7)
        self.status_dot = StatusDot()
        status_row.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignTop)
        self.status_label = QLabel("Preparing local model…")
        self.status_label.setObjectName("status")
        self.status_label.setWordWrap(True)
        status_row.addWidget(self.status_label, 1)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setObjectName("retryButton")
        self.retry_button.setToolTip("Prepare the local model again or use consented NVIDIA NIM fallback")
        self.retry_button.clicked.connect(self.start_model_preparation)
        self.retry_button.hide()
        status_row.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(status_row)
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

    def start(self, *, start_in_tray: bool = True) -> None:
        """Start every background service without requiring a visible palette."""
        self.start_model_preparation()
        if start_in_tray:
            if self.isVisible():
                self._tray_hide_timer.start(1200)
            else:
                self._visible_intent = False
            self.append_message(
                "status",
                "AETHER is running in the background. Press Alt+Space or use the tray to open it.",
            )
        else:
            self.show_palette()

    def start_model_preparation(self) -> None:
        if self._preparation is not None and self._preparation.isRunning():
            return
        if self._worker is not None and self._worker.isRunning():
            self.append_message("warning", "Stop the current command before retrying model preparation.")
            return
        self.retry_button.hide()
        self.progress.show()
        self.progress.setRange(0, 0)
        self._set_status("Preparing local model…", "working")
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
        tone = "cloud" if "cloud" in message.casefold() or "nim" in message.casefold() else "working"
        self._set_status(message, tone)
        if isinstance(percentage, int):
            self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, percentage)))
        else:
            self.progress.setRange(0, 0)
        self.append_message("model", message if percentage is None else f"{message} ({percentage}%)")

    def _model_ready(self, model: object) -> None:
        self._model = model
        self._runtime_cloud_active = bool(
            getattr(self._model_manager, "last_preparation_used_cloud", False)
        )
        self.progress.hide()
        self.retry_button.hide()
        self.input.setEnabled(True)
        self.send_button.setEnabled(True)
        self._update_model_privacy(preparation=True)
        if self.input.isVisible():
            self.input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        self._update_hardware_label()
        if self._cloud_fallback_active():
            self.append_message(
                "warning",
                "Cloud fallback ready. Prompts and relevant tool context may be sent to NVIDIA NIM.",
            )
        else:
            self.append_message("success", "Local model ready. What would you like to do?")

    def _model_failed(self, message: str) -> None:
        self._model = None
        self.progress.hide()
        self.retry_button.show()
        self._set_status(
            "Model unavailable — Retry, or open Settings to configure NVIDIA NIM cloud fallback.",
            "error",
        )
        self.input.setEnabled(False)
        self.send_button.setEnabled(False)
        self._set_privacy_badge("MODEL OFFLINE", cloud=False)
        self.append_message(
            "error",
            f"Model preparation failed: {message} Select Retry after fixing the local model, "
            "or enable NVIDIA NIM with consent and a saved API key in Settings.",
        )

    def _set_status(self, message: str, tone: str = "working") -> None:
        self.status_label.setText(message)
        self.status_dot.set_tone(tone)

    def _set_privacy_badge(self, text: str, *, cloud: bool) -> None:
        self.privacy_label.setText(text)
        self.privacy_label.setProperty("cloud", cloud)
        self.privacy_label.style().unpolish(self.privacy_label)
        self.privacy_label.style().polish(self.privacy_label)

    def _cloud_fallback_active(self) -> bool:
        if self._runtime_cloud_active:
            return True
        if bool(getattr(self._model_manager, "last_preparation_used_cloud", False)):
            return True
        for name in ("using_cloud", "fallback_active", "cloud_active"):
            if bool(getattr(self._model, name, False)):
                return True
        for name in ("last_backend", "active_backend", "backend_name"):
            value = getattr(self._model, name, "")
            if isinstance(value, str) and ("nim" in value.casefold() or "cloud" in value.casefold()):
                return True
        return False

    def _update_model_privacy(self, *, preparation: bool = False) -> None:
        if self._model is None:
            return
        if self._cloud_fallback_active():
            self._set_privacy_badge("CLOUD FALLBACK  •  CONSENTED", cloud=True)
            self._set_status(
                "Ready — NVIDIA NIM cloud fallback is active; prompts may leave this device.",
                "cloud",
            )
            return
        backup = bool(getattr(self._model_manager, "cloud_backup_configured", False))
        if backup:
            self._set_privacy_badge("LOCAL  •  NIM BACKUP", cloud=True)
            self._set_status("Ready — on-device inference with consented NIM backup.", "ready")
        else:
            self._set_privacy_badge("PRIVATE  •  ON DEVICE", cloud=False)
            self._set_status("Ready — your data stays on this device", "ready")
        if preparation:
            self.status_dot.set_tone("ready")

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
        self._set_status(
            "Thinking with NVIDIA NIM cloud fallback…" if self._cloud_fallback_active()
            else "Thinking and executing locally…",
            "cloud" if self._cloud_fallback_active() else "working",
        )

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
        self._set_status("Stopping after the current model operation…", "warning")
        self.send_button.setEnabled(False)
        self._worker.stop()
        if self._confirmation_dialog is not None:
            self._confirmation_dialog.reject()

    def _agent_event(self, event: str, message: str) -> None:
        self.append_message(event, message)
        self._update_model_privacy()
        if message:
            self._set_status(message, "cloud" if self._cloud_fallback_active() else "working")

    def _agent_completed(self, response: str) -> None:
        self.append_message("assistant", response)
        self._update_model_privacy()
        if self._voice is not None and self.settings.voice_enabled and response.strip():
            try:
                self._voice.speak(response)
            except Exception as exc:
                self.append_message("warning", f"Spoken response unavailable: {exc}")

    def _agent_failed(self, message: str) -> None:
        self.append_message("error", message)
        self._update_model_privacy()
        self._set_status("The command failed — review the activity log", "error")

    def _agent_cancelled(self) -> None:
        self.append_message("warning", "Command cancelled. Any pending action was denied.")
        self._update_model_privacy()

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
        """Append a static activity card; never touches show/pulse animations."""
        normalized = kind.lower()
        colors = {
            "user": "#a9b8ff",
            "assistant": "#dce6f7",
            "success": "#7fe0b8",
            "error": "#ff97a5",
            "warning": "#ffd08a",
            "tool": "#83dce5",
            "model": "#acb9d3",
            "voice": "#deb0ff",
            "system": "#96a5bd",
            "status": "#a4b2c7",
        }
        backgrounds = {
            "user": "#141f36",
            "assistant": "#111a29",
            "success": "#10231f",
            "error": "#2a1720",
            "warning": "#292117",
            "tool": "#10252c",
            "voice": "#21182e",
        }
        color = colors.get(normalized, "#b4c0d3")
        background = backgrounds.get(normalized, "#111925")
        timestamp = datetime.now().strftime("%H:%M:%S")
        pill = {
            "tool": "EXECUTION",
            "success": "COMPLETE",
            "user": "COMMAND",
            "voice": "VOICE",
        }.get(normalized, normalized.upper() or "STATUS")
        safe_pill = html.escape(pill)
        safe_message = html.escape(message).replace("\n", "<br>")
        self.log.append(
            f'<table width="100%" cellspacing="0" cellpadding="8" '
            f'style="margin:3px 0 7px 0;background-color:{background};border:1px solid #25344b">'
            f'<tr><td><span style="color:#667791;font-size:10px">{timestamp}</span>'
            f'&nbsp; <span style="color:{color};background-color:#202c42;font-size:10px;'
            f'font-weight:700;letter-spacing:1px">&nbsp;{safe_pill}&nbsp;</span><br>'
            f'<span style="color:{color};font-size:12px">{safe_message}</span></td></tr></table>'
        )
        scrollbar = self.log.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def log_message(self, kind: str, message: str) -> None:
        """Public entry point for composition-root dependency/status messages."""
        self.append_message(kind, message)

    def handle_model_event(self, event: str, message: str) -> None:
        """Reflect a runtime local-to-cloud transition in the privacy chrome."""
        self.append_message(event, message)
        normalized = message.casefold()
        if "nim" in normalized and "fallback" in normalized and "using" in normalized:
            self._runtime_cloud_active = True
        self._update_model_privacy()
        self._set_status(message, "cloud" if self._runtime_cloud_active else "working")

    def toggle_visibility(self) -> None:
        if self._visible_intent:
            self.hide_palette()
        else:
            self.show_palette()

    def _stop_visibility_animation(self) -> None:
        animation = self._visibility_animation
        if animation is not None:
            animation.stop()
            animation.deleteLater()
        self._visibility_animation = None
        self._animation_kind = None

    def _scaled_geometry(self, final: QRect, factor: float, vertical_offset: int) -> QRect:
        width = max(1, round(final.width() * factor))
        height = max(1, round(final.height() * factor))
        return QRect(
            final.x() + (final.width() - width) // 2,
            final.y() + (final.height() - height) // 2 + vertical_offset,
            width,
            height,
        )

    def show_palette(self) -> None:
        self._tray_hide_timer.stop()
        if self.isVisible() and self._visible_intent and self._animation_kind != "hide":
            self.raise_()
            self.activateWindow()
            return
        hiding = self._animation_kind == "hide"
        self._stop_visibility_animation()
        self._visible_intent = True
        if self._rest_geometry.isNull():
            self._center_on_screen()
            self._rest_geometry = self.geometry()
        final = QRect(self._rest_geometry)
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        QMainWindow.show(self)
        self.setGeometry(final)
        self.raise_()
        self.activateWindow()
        if self.input.isEnabled():
            self.input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

        # Re-showing from the tray always gets the full entrance; reversing a
        # hide starts from the current opacity without stacking animators.
        start_opacity = self._opacity_effect.opacity() if hiding else 0.0
        self._opacity_effect.setOpacity(start_opacity)
        self.setGeometry(self._scaled_geometry(final, 0.965, 22))
        animation = QParallelAnimationGroup(self)
        fade = QPropertyAnimation(self._opacity_effect, b"opacity", animation)
        fade.setDuration(390)
        fade.setStartValue(start_opacity)
        fade.setEndValue(1.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        move = QPropertyAnimation(self, b"geometry", animation)
        move.setDuration(440)
        move.setStartValue(self.geometry())
        move.setEndValue(final)
        move.setEasingCurve(QEasingCurve.Type.OutBack)
        animation.addAnimation(fade)
        animation.addAnimation(move)
        self._visibility_animation = animation
        self._animation_kind = "show"
        animation.finished.connect(lambda group=animation: self._visibility_finished(group, "show"))
        animation.start()

    def hide_palette(self, immediate: bool = False) -> None:
        self._tray_hide_timer.stop()
        self._visible_intent = False
        if not self.isVisible() and self._visibility_animation is None:
            return
        if not self._rest_geometry.isNull() and self._animation_kind != "hide":
            self._rest_geometry = self.geometry() if self._animation_kind is None else self._rest_geometry
        self._stop_visibility_animation()
        if immediate or self._quitting:
            QMainWindow.hide(self)
            if not self._rest_geometry.isNull():
                self.setGeometry(self._rest_geometry)
            self._opacity_effect.setOpacity(1.0)
            return
        final = QRect(self._rest_geometry) if not self._rest_geometry.isNull() else self.geometry()
        start = self.geometry()
        animation = QParallelAnimationGroup(self)
        fade = QPropertyAnimation(self._opacity_effect, b"opacity", animation)
        fade.setDuration(180)
        fade.setStartValue(self._opacity_effect.opacity())
        fade.setEndValue(0.0)
        fade.setEasingCurve(QEasingCurve.Type.InCubic)
        move = QPropertyAnimation(self, b"geometry", animation)
        move.setDuration(200)
        move.setStartValue(start)
        move.setEndValue(self._scaled_geometry(final, 0.985, 12))
        move.setEasingCurve(QEasingCurve.Type.InOutCubic)
        animation.addAnimation(fade)
        animation.addAnimation(move)
        self._visibility_animation = animation
        self._animation_kind = "hide"
        animation.finished.connect(lambda group=animation: self._visibility_finished(group, "hide"))
        animation.start()

    def _visibility_finished(self, group: QParallelAnimationGroup, kind: str) -> None:
        if group is not self._visibility_animation:
            return
        self._visibility_animation = None
        self._animation_kind = None
        QObject.deleteLater(group)
        if kind == "hide":
            QMainWindow.hide(self)
        self._opacity_effect.setOpacity(1.0)
        if not self._rest_geometry.isNull():
            self.setGeometry(self._rest_geometry)

    def finish_animations(self) -> None:
        """Settle active transitions, used by deterministic preview/tests."""
        group = self._visibility_animation
        if group is None:
            return
        kind = self._animation_kind or "show"
        group.stop()
        self._visibility_finished(group, kind)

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
        self._set_status(status, "error" if event == "error" else "working")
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
        self.hide_palette()

    def shutdown(self) -> None:
        """Release approval waits and join every QThread before process exit."""
        self._quitting = True
        self._tray_hide_timer.stop()
        self._stop_visibility_animation()
        self.status_dot.shutdown()
        if self._confirmation_dialog is not None:
            self._confirmation_dialog.reject()
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait()
        if self._preparation is not None and self._preparation.isRunning():
            self._preparation.stop()
            self._preparation.wait()
        self.waveform.set_active(False)
        self.hide_palette(immediate=True)
