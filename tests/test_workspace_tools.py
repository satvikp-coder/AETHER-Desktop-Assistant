from __future__ import annotations

import sys
from pathlib import Path

import pytest

from aether.core.config import Settings
from aether.tools import workspace_tools
from aether.tools.workspace_tools import (
    ApplicationShortcut,
    WorkspaceError,
    _discover_start_menu_applications,
    _folder_aliases,
    _resolve_application,
    _resolve_folder,
    _shortcut_score,
    _standard_folders,
    _terminal_launcher,
)


def test_standard_folders_prefer_existing_onedrive_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    onedrive = tmp_path / "onedrive"
    home.mkdir()
    for name in ("Desktop", "Documents", "Downloads"):
        (onedrive / name).mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(workspace_tools, "_windows_known_folder", lambda name: None)
    monkeypatch.setenv("OneDrive", str(onedrive))
    monkeypatch.delenv("OneDriveConsumer", raising=False)
    monkeypatch.delenv("OneDriveCommercial", raising=False)

    assert _standard_folders() == {
        name: onedrive / name for name in ("Desktop", "Documents", "Downloads")
    }


def test_folder_aliases_include_only_existing_directories(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid = tmp_path / "valid"
    valid.mkdir()
    file_path = tmp_path / "file.txt"
    file_path.write_text("not a directory", encoding="utf-8")
    context = make_context(
        Settings(
            project_folders={
                "code": str(valid),
                "missing": str(tmp_path / "missing"),
                "file": str(file_path),
                "blank": " ",
            }
        )
    )
    monkeypatch.setattr(workspace_tools, "_standard_folders", dict)

    folders, invalid = _folder_aliases(context)

    assert folders == {"code": valid.resolve()}
    assert set(invalid) == {"missing", "file", "blank"}
    assert invalid["blank"] == "The configured path is empty."


def test_resolve_folder_is_case_insensitive_for_aliases(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(
        workspace_tools, "_folder_aliases", lambda context: ({"Code": project}, {})
    )

    assert _resolve_folder(make_context(), "  cOdE ") == (project, "Code")


def test_resolve_folder_expands_environment_variables_for_direct_paths(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("AETHER_TEST_PROJECT", str(project))
    monkeypatch.setattr(workspace_tools, "_folder_aliases", lambda context: ({}, {}))

    folder, alias = _resolve_folder(make_context(), "$AETHER_TEST_PROJECT")

    assert folder == project.resolve()
    assert alias is None


@pytest.mark.parametrize("name", ["", "  ", "bad\x00path"])
def test_resolve_folder_rejects_empty_or_nul_paths(name: str, make_context) -> None:
    with pytest.raises(WorkspaceError, match="non-empty, valid folder"):
        _resolve_folder(make_context(), name)


def test_resolve_folder_reports_missing_path(make_context, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(workspace_tools, "_folder_aliases", lambda context: ({}, {}))

    with pytest.raises(WorkspaceError, match="Folder does not exist"):
        _resolve_folder(make_context(), str(tmp_path / "absent"))


def test_resolve_application_accepts_direct_executable_and_shortcut(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "tool.EXE"
    executable.write_bytes(b"never executed")
    shortcut = tmp_path / "Editor.lnk"
    shortcut.write_bytes(b"never executed")

    assert _resolve_application(str(executable)) == (executable.resolve(), "tool", 100.0)
    assert _resolve_application(str(shortcut)) == (shortcut.resolve(), "Editor", 100.0)


def test_resolve_application_accepts_executable_from_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "path-tool.exe"
    executable.write_bytes(b"never executed")
    monkeypatch.setattr(
        workspace_tools.shutil,
        "which",
        lambda name: str(executable) if name == "path-tool" else None,
    )

    assert _resolve_application("path-tool") == (executable.resolve(), "path-tool", 100.0)


def test_resolve_application_rejects_non_executable_path_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workspace_tools.shutil, "which", lambda name: "/usr/bin/python")

    with pytest.raises(WorkspaceError, match="Only executable files"):
        _resolve_application("python")


def test_resolve_application_prefers_exact_start_menu_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visual_studio = ApplicationShortcut("Visual Studio Code", tmp_path / "code.lnk")
    visual_studio_other = ApplicationShortcut("Visual Studio", tmp_path / "vs.lnk")
    monkeypatch.setattr(workspace_tools.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        workspace_tools,
        "_discover_start_menu_applications",
        lambda: [visual_studio_other, visual_studio],
    )

    assert _resolve_application("visual studio CODE") == (
        visual_studio.path,
        "Visual Studio Code",
        100.0,
    )


def test_resolve_application_returns_confident_fuzzy_match_and_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = ApplicationShortcut("Code Editor", tmp_path / "editor.lnk")
    browser = ApplicationShortcut("Web Browser", tmp_path / "browser.lnk")
    monkeypatch.setattr(workspace_tools.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        workspace_tools, "_discover_start_menu_applications", lambda: [editor, browser]
    )
    monkeypatch.setattr(
        workspace_tools,
        "_shortcut_score",
        lambda query, candidate: 87.654 if candidate == editor.name else 20.0,
    )

    assert _resolve_application("editor") == (editor.path, editor.name, 87.65)


def test_resolve_application_rejects_low_confidence_match_with_suggestions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    applications = [
        ApplicationShortcut("Alpha", tmp_path / "alpha.lnk"),
        ApplicationShortcut("Beta", tmp_path / "beta.lnk"),
    ]
    monkeypatch.setattr(workspace_tools.shutil, "which", lambda name: None)
    monkeypatch.setattr(workspace_tools, "_discover_start_menu_applications", lambda: applications)
    monkeypatch.setattr(workspace_tools, "_shortcut_score", lambda query, candidate: 10.0)

    with pytest.raises(WorkspaceError, match="Closest applications: Beta, Alpha"):
        _resolve_application("unrelated")


@pytest.mark.parametrize("name", ["", "   ", "bad\x00name"])
def test_resolve_application_rejects_empty_or_nul_before_discovery(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        workspace_tools,
        "_discover_start_menu_applications",
        lambda: (_ for _ in ()).throw(AssertionError("discovery must not run")),
    )

    with pytest.raises(WorkspaceError, match="non-empty application"):
        _resolve_application(name)


def test_shortcut_score_standard_library_fallback_rewards_substrings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "rapidfuzz", None)

    assert _shortcut_score("CODE", "code") == 100.0
    assert _shortcut_score("code", "Visual Studio Code") > _shortcut_score(
        "code", "Calculator"
    )


def test_discover_start_menu_applications_reads_only_temp_shortcut_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appdata = tmp_path / "roaming"
    programdata = tmp_path / "programdata"
    user_root = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    system_root = programdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    (user_root / "Nested").mkdir(parents=True)
    system_root.mkdir(parents=True)
    (user_root / "Nested" / "Zed.lnk").write_bytes(b"shortcut")
    (system_root / "Alpha.lnk").write_bytes(b"shortcut")
    (system_root / "ignore.txt").write_text("not a shortcut", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("PROGRAMDATA", str(programdata))
    monkeypatch.setattr(workspace_tools, "_standard_folders", dict)

    applications = _discover_start_menu_applications()

    assert [item.name for item in applications] == ["Alpha", "Zed"]
    assert all(item.path.is_file() for item in applications)
    assert applications[0].as_dict() == {
        "name": "Alpha",
        "path": str((system_root / "Alpha.lnk").resolve()),
    }


def test_terminal_launcher_keeps_command_as_one_argv_element_without_launching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def which(name: str) -> str | None:
        if name in {"wt.exe", "wt"}:
            return "C:/Terminal/wt.exe"
        if name in {"powershell.exe", "powershell"}:
            return "C:/PowerShell/powershell.exe"
        return None

    monkeypatch.setattr(workspace_tools.shutil, "which", which)

    arguments, terminal_name = _terminal_launcher(tmp_path, "Write-Host 'hello; world'")

    assert terminal_name == "Windows Terminal"
    assert arguments == [
        "C:/Terminal/wt.exe",
        "--startingDirectory",
        str(tmp_path),
        "C:/PowerShell/powershell.exe",
        "-NoLogo",
        "-NoExit",
        "-Command",
        "Write-Host 'hello; world'",
    ]
