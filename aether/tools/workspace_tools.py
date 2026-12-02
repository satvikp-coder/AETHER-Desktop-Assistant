"""Safe Windows workspace and application-launching tools."""

from __future__ import annotations

import ctypes
import difflib
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from aether.core.contracts import RiskLevel, ToolContext, ToolResult
from aether.core.registry import ToolRegistry, object_schema


class WorkspaceError(RuntimeError):
    """An expected, user-actionable workspace error."""


@dataclass(frozen=True)
class ApplicationShortcut:
    name: str
    path: Path

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "path": str(self.path)}


# Known Folder GUIDs. Using the shell API handles OneDrive and enterprise folder
# redirection instead of assuming that these folders live below Path.home().
_KNOWN_FOLDER_GUIDS = {
    "Desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "Documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "Downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
}


def _windows_known_folder(name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        raw = _KNOWN_FOLDER_GUIDS[name].strip("{}").replace("-", "")
        guid = GUID(
            int(raw[0:8], 16),
            int(raw[8:12], 16),
            int(raw[12:16], 16),
            (ctypes.c_ubyte * 8)(int(raw[16:18], 16), int(raw[18:20], 16), *[int(raw[index:index + 2], 16) for index in range(20, 32, 2)]),
        )
        pointer = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        result = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(pointer))
        if result != 0 or not pointer.value:
            return None
        try:
            return Path(pointer.value)
        finally:
            ole32.CoTaskMemFree(pointer)
    except (AttributeError, OSError, ValueError, TypeError):
        return None


def _standard_folders() -> dict[str, Path]:
    folders: dict[str, Path] = {}
    home = Path.home()
    for name in _KNOWN_FOLDER_GUIDS:
        resolved = _windows_known_folder(name)
        if resolved is None:
            # OneDrive is a useful fallback when the shell API is unavailable;
            # the existing-directory check below selects the real location.
            candidates = [home / name]
            for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
                value = os.environ.get(variable)
                if value:
                    candidates.insert(0, Path(value) / name)
            resolved = next((candidate for candidate in candidates if candidate.is_dir()), candidates[0])
        folders[name] = resolved
    return folders


def _folder_aliases(context: ToolContext) -> tuple[dict[str, Path], dict[str, str]]:
    folders = _standard_folders()
    invalid: dict[str, str] = {}
    for alias, raw_path in context.settings.project_folders.items():
        try:
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise WorkspaceError("The configured path is empty.")
            path = Path(os.path.expandvars(raw_path)).expanduser().resolve(strict=True)
            if not path.is_dir():
                raise WorkspaceError("The configured path is not a directory.")
            folders[alias] = path
        except (OSError, RuntimeError, WorkspaceError) as exc:
            invalid[alias] = str(exc)
    for alias in list(folders):
        path = folders[alias]
        try:
            resolved = path.resolve(strict=True)
            if not resolved.is_dir():
                raise OSError("Not a directory")
            folders[alias] = resolved
        except OSError as exc:
            invalid[alias] = str(exc)
            del folders[alias]
    return folders, invalid


def _resolve_direct_child_folder(requested: str, folders: dict[str, Path]) -> Path:
    """Find a unique immediate child by exact name or case-insensitive substring."""

    folded = requested.casefold()
    candidates: dict[str, tuple[Path, str]] = {}
    for root_alias, root in folders.items():
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if not child.is_dir() or folded not in child.name.casefold():
                    continue
                resolved = child.resolve(strict=True)
                if not resolved.is_dir():
                    continue
            except (OSError, RuntimeError):
                continue
            key = os.path.normcase(str(resolved))
            candidates.setdefault(key, (resolved, f"{child.name} (below {root_alias})"))

    exact = [item for item in candidates.values() if item[0].name.casefold() == folded]
    matches = exact or list(candidates.values())
    if len(matches) == 1:
        return matches[0][0]
    if len(matches) > 1:
        choices = ", ".join(description for _, description in sorted(matches, key=lambda item: str(item[0]).casefold())[:8])
        raise WorkspaceError(
            f"Ambiguous folder {requested!r}; direct child matches: {choices}. Use a more complete name or an exact path."
        )
    raise WorkspaceError(f"Folder does not exist: {requested}. No matching direct child was found below the known workspace folders.")


def _resolve_folder(context: ToolContext, name_or_path: str) -> tuple[Path, str | None]:
    requested = name_or_path.strip()
    if not requested or "\x00" in requested:
        raise WorkspaceError("A non-empty, valid folder path or alias is required.")
    folders, _ = _folder_aliases(context)
    folded = requested.casefold()
    alias = next((name for name in folders if name.casefold() == folded), None)
    if alias is not None:
        return folders[alias], alias

    expanded = Path(os.path.expandvars(requested)).expanduser()
    try:
        candidate = expanded.resolve(strict=True)
    except FileNotFoundError as exc:
        try:
            return _resolve_direct_child_folder(requested, folders), None
        except WorkspaceError as child_exc:
            raise WorkspaceError(str(child_exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError(f"Could not resolve folder {requested!r}: {exc}") from exc
    if not candidate.is_dir():
        raise WorkspaceError(f"Not a directory: {candidate}")
    return candidate, None


def list_project_folders(context: ToolContext) -> ToolResult:
    try:
        folders, invalid = _folder_aliases(context)
        entries = [{"alias": alias, "path": str(path)} for alias, path in sorted(folders.items(), key=lambda item: item[0].casefold())]
        return ToolResult(
            success=True,
            message=f"Resolved {len(entries)} existing workspace folder(s).",
            data={"folders": entries, "count": len(entries), "invalid_aliases": invalid},
        )
    except (OSError, WorkspaceError) as exc:
        return ToolResult.failure(f"Could not list workspace folders: {exc}")


def _open_in_file_manager(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    executable = shutil.which(opener)
    if not executable:
        raise WorkspaceError(f"No file manager opener ({opener}) was found on PATH.")
    subprocess.Popen([executable, str(path)], shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_folder(context: ToolContext, path: str) -> ToolResult:
    try:
        folder, alias = _resolve_folder(context, path)
        _open_in_file_manager(folder)
        context.log(f"Opened workspace folder: {folder}")
        return ToolResult(success=True, message=f"Opened folder: {folder}", data={"path": str(folder), "alias": alias})
    except (WorkspaceError, OSError) as exc:
        return ToolResult.failure(f"Could not open folder: {exc}")


def _terminal_launcher(folder: Path, command: str) -> tuple[list[str], str]:
    terminal = shutil.which("wt.exe") or shutil.which("wt")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not powershell and sys.platform == "win32":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if candidate.is_file():
            powershell = str(candidate)
    if not powershell:
        raise WorkspaceError("Windows PowerShell was not found; the folder was opened but no terminal was launched.")

    # Every item remains a distinct argv element and Popen uses shell=False.
    # In particular, list2cmdline quotes the complete -Command payload as one
    # argument on Windows instead of concatenating an untrusted command line.
    shell_arguments = [powershell, "-NoLogo", "-NoExit"]
    if command:
        shell_arguments.extend(["-Command", command])
    if terminal:
        arguments = [terminal, "--startingDirectory", str(folder), *shell_arguments]
        terminal_name = "Windows Terminal"
    else:
        arguments = shell_arguments
        terminal_name = "Windows PowerShell"
    return arguments, terminal_name


def _powershell_single_quoted(value: str) -> str:
    """Return a literal PowerShell string; embedded quotes cannot escape it."""

    return "'" + value.replace("'", "''") + "'"


def _claude_terminal_command(initial_prompt: str | None = None) -> str:
    if initial_prompt is None:
        return "claude"
    if not initial_prompt.strip():
        raise WorkspaceError("initial_prompt must contain non-whitespace text when supplied.")
    if "\x00" in initial_prompt:
        raise WorkspaceError("initial_prompt cannot contain NUL characters.")
    # PowerShell's call operator invokes a fixed program name. Single-quote
    # doubling keeps semicolons, substitutions, quotes, and newlines literal.
    return f"& 'claude' -- {_powershell_single_quoted(initial_prompt)}"


def _start_interactive_terminal(folder: Path, command: str) -> tuple[str, subprocess.Popen[bytes]]:
    arguments, terminal_name = _terminal_launcher(folder, command)
    process = subprocess.Popen(
        arguments,
        cwd=str(folder),
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )
    return terminal_name, process


def workspace_setup(
    context: ToolContext,
    path: str,
    application: str = "",
    command: str = "",
    initial_prompt: str | None = None,
) -> ToolResult:
    terminal_started = False
    try:
        application = application.strip()
        command = command.strip()
        if "\x00" in application or "\x00" in command:
            raise WorkspaceError("Application and command cannot contain NUL characters.")
        if initial_prompt is not None:
            if command or (application and application.casefold() != "claude"):
                raise WorkspaceError("initial_prompt can be used only to launch Claude, not with another application or an explicit command.")
            terminal_command = _claude_terminal_command(initial_prompt)
        else:
            terminal_command = command
            if application and not terminal_command:
                # ``claude`` is the conventional default; other application names
                # are also passed as the command explicitly requested by the user.
                terminal_command = "claude" if application.casefold() == "claude" else application

        folder, alias = _resolve_folder(context, path)
        _open_in_file_manager(folder)
        if application or command or initial_prompt is not None:
            if initial_prompt is not None:
                terminal_name, process = _start_interactive_terminal(folder, terminal_command)
            else:
                arguments, terminal_name = _terminal_launcher(folder, terminal_command)
                process = subprocess.Popen(
                    arguments,
                    cwd=str(folder),
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                )
            terminal_started = True
            context.log(f"Opened {terminal_name} in {folder}" + (f" with command: {terminal_command}" if terminal_command else ""))
            return ToolResult(
                success=True,
                message=f"Opened Explorer and {terminal_name} in {folder}.",
                data={
                    "path": str(folder),
                    "alias": alias,
                    "terminal": terminal_name,
                    "command": terminal_command,
                    "initial_prompt_provided": initial_prompt is not None,
                    "pid": process.pid,
                },
            )
        return ToolResult(
            success=True,
            message=f"Opened Explorer in {folder}; no terminal was requested.",
            data={"path": str(folder), "alias": alias, "terminal": "", "terminal_started": terminal_started, "initial_prompt_provided": False},
        )
    except (WorkspaceError, OSError, subprocess.SubprocessError) as exc:
        return ToolResult.failure(
            f"Workspace setup was incomplete (Explorer may already be open): {exc}",
            path=path,
            terminal_started=terminal_started,
            initial_prompt_provided=initial_prompt is not None,
        )


def launch_claude_session(
    folder_path: str,
    initial_prompt: str | None = None,
    *,
    context: ToolContext,
) -> ToolResult:
    """Launch an interactive Claude CLI session without evaluating prompt text as code."""

    if sys.platform != "win32":
        return ToolResult.failure("Claude session launching through Windows Terminal/PowerShell is supported only on Windows.")
    try:
        terminal_command = _claude_terminal_command(initial_prompt)
        folder, alias = _resolve_folder(context, folder_path)
        terminal_name, process = _start_interactive_terminal(folder, terminal_command)
    except (WorkspaceError, OSError, subprocess.SubprocessError) as exc:
        return ToolResult.failure(
            f"Could not launch the Claude session; no successful launch is confirmed: {exc}",
            path=folder_path,
            initial_prompt_provided=initial_prompt is not None,
        )
    context.log(f"Requested an interactive Claude session in {folder} using {terminal_name}.")
    return ToolResult(
        success=True,
        message=f"Claude session launch requested in {folder} using {terminal_name}; interact with it in the opened terminal.",
        data={
            "path": str(folder),
            "alias": alias,
            "terminal": terminal_name,
            "pid": process.pid,
            "initial_prompt_provided": initial_prompt is not None,
            "initial_prompt_characters": len(initial_prompt) if initial_prompt is not None else 0,
            "interactive": True,
        },
    )


def _start_menu_roots() -> list[Path]:
    roots: list[Path] = []
    for variable in ("APPDATA", "PROGRAMDATA"):
        base = os.environ.get(variable)
        if base:
            roots.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    if not roots:
        home = Path.home()
        roots.extend(
            [
                home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
                Path(os.environ.get("SystemDrive", "C:")) / "ProgramData" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            ]
        )
    return roots


def _application_shortcut_roots() -> list[Path]:
    roots = _start_menu_roots()
    desktop = _standard_folders().get("Desktop")
    if desktop is not None:
        roots.append(desktop)
    unique: dict[str, Path] = {}
    for root in roots:
        unique.setdefault(os.path.normcase(os.path.abspath(str(root))), root)
    return list(unique.values())


def _discover_start_menu_applications() -> list[ApplicationShortcut]:
    """Index Start Menu and Desktop shortcuts; PATH executables resolve separately."""

    applications: dict[str, ApplicationShortcut] = {}
    for root in _application_shortcut_roots():
        if not root.is_dir():
            continue
        try:
            shortcuts = root.rglob("*.lnk")
            for shortcut in shortcuts:
                try:
                    if not shortcut.is_file():
                        continue
                    item = ApplicationShortcut(shortcut.stem, shortcut.resolve())
                    key = os.path.normcase(str(item.path))
                    applications.setdefault(key, item)
                except OSError:
                    continue
        except OSError:
            continue
    return sorted(applications.values(), key=lambda item: (item.name.casefold(), str(item.path).casefold()))


def list_applications(context: ToolContext) -> ToolResult:
    try:
        applications = _discover_start_menu_applications()
        entries = [item.as_dict() for item in applications]
        return ToolResult(
            success=True,
            message=f"Found {len(entries)} Start Menu/Desktop application shortcut(s).",
            data={"applications": entries, "count": len(entries)},
        )
    except OSError as exc:
        return ToolResult.failure(f"Could not list applications: {exc}")


def _shortcut_score(query: str, candidate: str) -> float:
    if query.casefold() == candidate.casefold():
        return 100.0
    try:
        from rapidfuzz import fuzz

        return max(fuzz.token_set_ratio(query, candidate), fuzz.partial_ratio(query, candidate) * 0.95)
    except (ImportError, ModuleNotFoundError):
        # Optional dependency fallback: deterministic standard-library matching.
        folded_query, folded_candidate = query.casefold(), candidate.casefold()
        substring_bonus = 0.15 if folded_query in folded_candidate else 0.0
        return min(100.0, 100.0 * (difflib.SequenceMatcher(None, folded_query, folded_candidate).ratio() + substring_bonus))


def _resolve_application(name: str) -> tuple[Path, str, float | None]:
    requested = name.strip()
    if not requested or "\x00" in requested:
        raise WorkspaceError("A non-empty application name is required.")

    direct = Path(os.path.expandvars(requested)).expanduser()
    if direct.is_file() and direct.suffix.casefold() in {".exe", ".lnk"}:
        return direct.resolve(), direct.stem, 100.0

    executable = shutil.which(requested)
    if executable:
        path = Path(executable)
        if path.suffix.casefold() != ".exe":
            raise WorkspaceError(f"Only executable files can be launched directly; resolved {path.suffix or 'non-executable'} instead.")
        if path.is_file():
            return path.resolve(), path.stem, 100.0

    applications = _discover_start_menu_applications()
    if not applications:
        raise WorkspaceError(f"Application {name!r} was not found on PATH, the Start Menu, or the Desktop.")
    exact = next((item for item in applications if item.name.casefold() == requested.casefold()), None)
    if exact:
        return exact.path, exact.name, 100.0
    ranked = sorted(
        ((_shortcut_score(requested, item.name), item) for item in applications),
        key=lambda pair: (pair[0], pair[1].name.casefold()),
        reverse=True,
    )
    score, match = ranked[0]
    if score < 65.0:
        suggestions = ", ".join(item.name for _, item in ranked[:3])
        raise WorkspaceError(f"No confident Start Menu/Desktop match for {name!r}. Closest applications: {suggestions}.")
    return match.path, match.name, round(score, 2)


def _launch_shortcut(path: Path, arguments: list[str]) -> None:
    if sys.platform != "win32":
        raise WorkspaceError("Windows .lnk shortcuts can only be launched on Windows.")
    # ShellExecute resolves the shortcut target; arguments are quoted as one
    # Windows command line and no command interpreter is invoked.
    os.startfile(str(path), arguments=subprocess.list2cmdline(arguments))  # type: ignore[attr-defined]


def launch_application(context: ToolContext, name: str, args: list[str] | None = None) -> ToolResult:
    arguments = list(args or [])
    if any("\x00" in argument for argument in arguments):
        return ToolResult.failure("Application arguments cannot contain NUL characters.")
    try:
        path, matched_name, score = _resolve_application(name)
        if path.suffix.casefold() == ".lnk":
            _launch_shortcut(path, arguments)
            pid = None
        else:
            process = subprocess.Popen(
                [str(path), *arguments],
                cwd=str(path.parent),
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            pid = process.pid
        context.log(f"Application launch requested: {matched_name}" + (f" with arguments {arguments!r}" if arguments else ""))
        return ToolResult(
            success=True,
            message=f"Launch requested for {matched_name}.",
            data={"requested": name, "name": matched_name, "path": str(path), "args": arguments, "match_score": score, "pid": pid},
        )
    except (WorkspaceError, OSError, subprocess.SubprocessError) as exc:
        return ToolResult.failure(f"Could not launch application: {exc}", requested=name, args=arguments)


def register_tools(registry: ToolRegistry) -> None:
    registry.register(
        "list_project_folders",
        "List existing Desktop, Documents, Downloads, and configured project-folder aliases.",
        object_schema(),
        list_project_folders,
        RiskLevel.READ_ONLY,
    )
    registry.register(
        "open_folder",
        "Open an existing directory or workspace alias in the system file manager.",
        object_schema({"path": {"type": "string", "minLength": 1, "description": "Existing directory path or configured alias."}}, ("path",)),
        open_folder,
        RiskLevel.STATE_CHANGE,
        ("file_manager",),
    )
    registry.register(
        "workspace_setup",
        "Open Explorer and, when application, command, or initial_prompt is supplied, Windows Terminal/PowerShell in a directory. Commands and Claude prompts require destructive approval.",
        object_schema(
            {
                "path": {"type": "string", "minLength": 1, "description": "Exact path, alias, known folder, or unique partial direct-child folder name."},
                "application": {"type": "string", "default": "", "description": "Optional terminal application; 'claude' launches claude by default."},
                "command": {"type": "string", "default": "", "description": "Optional explicit PowerShell command; overrides application."},
                "initial_prompt": {"type": "string", "minLength": 1, "maxLength": 10000, "description": "Optional literal Claude prompt, safely quoted rather than executed as PowerShell."},
            },
            ("path",),
        ),
        workspace_setup,
        RiskLevel.DESTRUCTIVE,
        ("file_manager", "terminal"),
    )
    registry.register(
        "launch_claude_session",
        "Resolve a workspace and launch an interactive Claude CLI session in Windows Terminal or PowerShell. An optional initial prompt is passed as a literal quoted argument, never shell code.",
        object_schema(
            {
                "folder_path": {"type": "string", "minLength": 1, "description": "Exact path, alias, known folder, or unique partial direct-child folder name."},
                "initial_prompt": {"type": "string", "minLength": 1, "maxLength": 10000, "description": "Optional literal first prompt for Claude."},
            },
            ("folder_path",),
        ),
        launch_claude_session,
        RiskLevel.STATE_CHANGE,
        ("terminal",),
    )
    registry.register(
        "launch_application",
        "Launch an .exe from PATH or a fuzzy-matched Start Menu/Desktop .lnk with a safely separated argument list.",
        object_schema(
            {
                "name": {"type": "string", "minLength": 1, "description": "Executable name/path or Start Menu application name."},
                "args": {"type": "array", "items": {"type": "string"}, "default": []},
            },
            ("name",),
        ),
        launch_application,
        RiskLevel.STATE_CHANGE,
        ("application",),
    )
    registry.register(
        "list_applications",
        "List application shortcuts from per-user/all-users Start Menus and the current user's Desktop; PATH executables can be launched by name.",
        object_schema(),
        list_applications,
        RiskLevel.READ_ONLY,
    )
