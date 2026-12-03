"""Apple-inspired glass colors and Qt styling for the AETHER palette."""

from __future__ import annotations

APPLE_BLUE = "#0A84FF"
APPLE_GREEN = "#30D158"
APPLE_RED = "#FF453A"
GLASS_BACKGROUND = "rgba(18, 20, 29, 216)"
GLASS_CARD = "rgba(31, 34, 46, 188)"
GLASS_BORDER = "rgba(255, 255, 255, 38)"
TEXT_PRIMARY = "#F5F5F7"
TEXT_SECONDARY = "#A8ADB9"


def palette_stylesheet() -> str:
    return f"""
    QFrame#palette {{
        background: {GLASS_BACKGROUND};
        border: 1px solid {GLASS_BORDER};
        border-radius: 24px;
    }}
    QWidget {{ color: {TEXT_PRIMARY}; font-family: "Segoe UI Variable", "Segoe UI", sans-serif; }}
    QLabel#brand {{ color: {TEXT_PRIMARY}; font-size: 18px; font-weight: 700; letter-spacing: 3px; }}
    QLabel#subtitle, QLabel#muted, QLabel#hint {{ color: {TEXT_SECONDARY}; font-size: 11px; }}
    QLabel#privacy {{
        color: #8CC4FF; background: rgba(10, 132, 255, 24); border: 1px solid rgba(10, 132, 255, 62);
        border-radius: 10px; padding: 4px 10px; font-size: 10px; font-weight: 650;
    }}
    QLabel#privacy[cloud="true"] {{ color: #FFD59F; background: rgba(255, 159, 10, 24); border-color: rgba(255, 159, 10, 64); }}
    QLabel#section {{ color: #B9C0CF; font-size: 11px; font-weight: 650; letter-spacing: 1px; }}
    QLabel#status {{ color: #D7DCE7; font-size: 12px; }}
    QToolButton#hideButton, QToolButton#minimizeButton {{ color: #AEB5C4; background: transparent; border: 0; border-radius: 12px; font-size: 20px; padding: 2px; }}
    QToolButton#hideButton:hover, QToolButton#minimizeButton:hover {{ color: white; background: rgba(255, 255, 255, 18); }}
    QComboBox#chromeProfilePicker {{
        background: {GLASS_CARD}; color: {TEXT_PRIMARY}; border: 1px solid rgba(255, 255, 255, 34);
        border-radius: 10px; padding: 7px 11px; selection-background-color: {APPLE_BLUE};
    }}
    QComboBox#chromeProfilePicker::drop-down {{ border: 0; width: 26px; }}
    QComboBox#chromeProfilePicker QAbstractItemView {{
        background: #171B26; color: {TEXT_PRIMARY}; border: 1px solid #353D50;
        selection-background-color: #284E78; outline: 0;
    }}
    QPlainTextEdit#commandInput {{
        background: {GLASS_CARD}; color: {TEXT_PRIMARY}; border: 1px solid rgba(255, 255, 255, 34);
        border-radius: 15px; padding: 13px; font-size: 15px; selection-background-color: {APPLE_BLUE};
    }}
    QPlainTextEdit#commandInput:focus {{ border: 1px solid rgba(10, 132, 255, 150); }}
    QPlainTextEdit#commandInput:disabled {{ color: #70798B; background: rgba(24, 27, 38, 180); }}
    QTextBrowser#executionLog {{
        background: rgba(8, 11, 19, 174); color: #E4E9F3; border: 1px solid rgba(255, 255, 255, 24);
        border-radius: 15px; padding: 10px; font-size: 12px;
    }}
    QPushButton#sendButton {{
        background: {APPLE_BLUE}; color: white; border: 0; border-radius: 11px;
        padding: 10px 19px; font-weight: 650; min-width: 74px;
    }}
    QPushButton#sendButton:hover {{ background: #339DFF; }}
    QPushButton#sendButton:pressed {{ background: #0069D9; }}
    QPushButton#sendButton:disabled {{ background: rgba(72, 80, 99, 140); color: #A0A7B6; }}
    QPushButton#sendButton[running="true"] {{ background: rgba(255, 69, 58, 160); color: #FFD9D5; }}
    QPushButton#retryButton {{ background: rgba(255, 159, 10, 28); color: #FFD59F; border: 1px solid rgba(255, 159, 10, 70); border-radius: 9px; padding: 5px 11px; font-size: 11px; font-weight: 600; }}
    QPushButton#retryButton:hover {{ background: rgba(255, 159, 10, 48); border-color: rgba(255, 159, 10, 120); }}
    QToolButton#voiceButton {{
        background: rgba(255, 255, 255, 14); color: #AFC4EA; border: 1px solid rgba(255, 255, 255, 30);
        border-radius: 11px; font-size: 17px; padding: 7px;
    }}
    QToolButton#voiceButton:hover {{ background: rgba(10, 132, 255, 30); color: #D6E8FF; }}
    QToolButton#voiceButton[active="true"] {{ color: #FFB4AC; background: rgba(255, 69, 58, 34); border-color: rgba(255, 69, 58, 100); }}
    QProgressBar {{ background: rgba(255, 255, 255, 14); border: 0; border-radius: 3px; max-height: 5px; }}
    QProgressBar::chunk {{ background: {APPLE_BLUE}; border-radius: 3px; }}
    QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
    QScrollBar::handle:vertical {{ background: rgba(255, 255, 255, 42); border-radius: 4px; min-height: 28px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    """


__all__ = [
    "APPLE_BLUE",
    "APPLE_GREEN",
    "APPLE_RED",
    "GLASS_BACKGROUND",
    "GLASS_BORDER",
    "GLASS_CARD",
    "TEXT_PRIMARY",
    "TEXT_SECONDARY",
    "palette_stylesheet",
]
