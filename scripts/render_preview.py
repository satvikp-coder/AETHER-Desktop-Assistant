"""Render deterministic offscreen UI previews without starting models or tools."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from aether.core.config import Settings
from aether.core.contracts import ApprovalRequest, RiskLevel
from aether.ui.main_window import ConfirmationDialog, MainWindow

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs" / "images"


class PreviewModel:
    def selection_description(self) -> str:
        return "Qwen/Qwen2.5-7B-Instruct-GGUF • CPU • 16 GiB RAM"


def save_widget(widget, path: Path) -> None:  # type: ignore[no-untyped-def]
    # The Windows QPA plugin loads real system fonts even when widgets are not
    # shown on screen; the offscreen plugin has no fonts and renders tofu boxes.
    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    if not widget.isVisible():
        widget.show()
    QApplication.processEvents()
    image = widget.grab()
    if image.isNull() or image.width() < 600 or image.height() < 400:
        raise RuntimeError(f"Preview rendering failed for {path}")
    if not image.save(str(path), "PNG"):
        raise RuntimeError(f"Could not save preview {path}")
    if path.stat().st_size < 10_000:
        raise RuntimeError(f"Preview appears blank: {path}")


def main() -> int:
    application = QApplication([])
    application.setApplicationName("AETHER Preview")
    application.setFont(QFont("Segoe UI", 10))
    OUTPUT.mkdir(parents=True, exist_ok=True)

    window = MainWindow(Settings(), PreviewModel(), lambda model, confirm, events: None)
    window.append_message("user", "Analyze my PC and open my Work Chrome profile.")
    window.append_message("tool", "get_system_health [READ_ONLY]")
    window.append_message("success", "System health snapshot captured with 1 fixed disk.")
    window.append_message("assistant", "I found safe temporary files and important downloads for your review.")
    # Capture the real opening transition only after its opacity and geometry
    # have settled, so the documentation image is polished and deterministic.
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.show_palette()
    QTest.qWait(550)
    window.finish_animations()
    # Disabled opacity effects are visually identical at 1.0 and avoid a
    # Windows WA_DontShowOnScreen grab bug that otherwise yields a black PNG.
    window._opacity_effect.setEnabled(False)
    QApplication.processEvents()
    save_widget(window, OUTPUT / "aether-palette.png")

    request = ApprovalRequest(
        tool_name="cleanup_files",
        description="Review exact files before one-time cleanup approval.",
        arguments={"paths": ["C:/Users/Example/AppData/Local/Temp/cache.tmp", "C:/Users/Example/Downloads/Quarterly Report.docx"], "permanent": False},
        targets=("paths: C:/Users/Example/AppData/Local/Temp/cache.tmp", "paths: C:/Users/Example/Downloads/Quarterly Report.docx"),
        risk=RiskLevel.DESTRUCTIVE,
    )
    dialog = ConfirmationDialog(request)
    save_widget(dialog, OUTPUT / "aether-cleanup-review.png")
    window.shutdown()
    application.quit()
    print(f"Rendered verified previews in {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
