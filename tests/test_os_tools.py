from __future__ import annotations

import pytest

from aether.tools import os_tools
from aether.tools.os_tools import (
    _normalize_visible_text,
    _ocr_candidates,
    _OcrEntry,
    _windows_only,
    gui_type_text,
    volume,
)


def test_visible_text_normalization_handles_unicode_case_and_whitespace() -> None:
    assert _normalize_visible_text("  Ｓａｖｅ\t  As…  ") == "save as..."
    assert _normalize_visible_text("Crème\nBrûlée") == "crème brûlée"


def test_ocr_candidates_include_short_same_line_sequences_only() -> None:
    save = _OcrEntry("Save", 0.9, 0, 0, 30, 20)
    document = _OcrEntry("Document", 0.8, 40, 1, 110, 21)
    other_line = _OcrEntry("Cancel", 0.99, 0, 100, 50, 120)

    candidates = _ocr_candidates([other_line, document, save])
    texts = [text for text, boxes, confidence in candidates]

    assert "Save Document" in texts
    assert "Save Document Cancel" not in texts
    combined = next(item for item in candidates if item[0] == "Save Document")
    assert combined[1] == [save, document]
    assert combined[2] == pytest.approx(0.85)


def test_windows_only_returns_structured_error_without_native_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os_tools.sys, "platform", "linux")

    result = _windows_only("Test operation")

    assert result is not None
    assert not result.success
    assert result.error == "unsupported_platform"
    assert "only on Windows" in result.message


def test_volume_rejects_invalid_absolute_value_before_audio_backend(
    make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os_tools.sys, "platform", "win32")
    monkeypatch.setattr(
        os_tools,
        "_press_virtual_key",
        lambda key: (_ for _ in ()).throw(AssertionError("native audio must not run")),
    )

    result = volume("set", 101, context=make_context())

    assert not result.success
    assert "between 0 and 100" in result.message


@pytest.mark.parametrize("value", [0, 1.5, 21, True])
def test_volume_rejects_invalid_key_press_counts_without_native_audio(
    value: object, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os_tools.sys, "platform", "win32")
    monkeypatch.setattr(
        os_tools,
        "_press_virtual_key",
        lambda key: (_ for _ in ()).throw(AssertionError("native audio must not run")),
    )

    result = volume("up", value, context=make_context())  # type: ignore[arg-type]

    assert not result.success
    assert "1 to 20" in result.message


def test_gui_typing_validation_runs_before_import_or_input(make_context) -> None:
    result = gui_type_text("text", interval=3, context=make_context())

    assert not result.success
    assert "between 0 and 2" in result.message
