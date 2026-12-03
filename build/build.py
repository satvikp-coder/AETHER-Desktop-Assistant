"""Repeatable Windows build for AETHER's onedir app and optional installer.

This script installs dependencies only when explicitly run. It never downloads
language/voice models and never touches %LOCALAPPDATA%\\AETHER.
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_DIR = ROOT / "build"
VENV_DIR = ROOT / ".venv-build"
DIST_APP = ROOT / "dist" / "AETHER"
INSTALLER = ROOT / "dist" / "AETHER-Setup-Windows-x64.exe"
MAX_INSTALLER_BYTES = 150 * 1024 * 1024

SMOKE_TEST = """
import aether
import aether.ui.app
import huggingface_hub
import llama_cpp
import mss
import playwright.sync_api
import rapidocr_onnxruntime
import screen_brightness_control
import winsdk.windows.devices.radios
import keyring
from PIL import ImageGrab
from aether.core.registry import ToolRegistry
from aether.tools import register_all_tools

registry = ToolRegistry()
register_all_tools(registry)
assert len(registry) == 30, f"Expected 30 built-in tools, found {len(registry)}"
assert aether.__version__ == "1.1.5"
print(f"AETHER {aether.__version__}: imports and {len(registry)} tool registrations verified")
"""

VOICE_SMOKE_TEST = """
import faster_whisper
import kokoro_onnx
import piper
import sounddevice
print("Optional voice imports verified (models were not downloaded)")
"""


class BuildError(RuntimeError):
    """A build step failed with an actionable error."""


def run(
    arguments: Sequence[str | os.PathLike[str]],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    allowed_returncodes: set[int] | None = None,
) -> int:
    command = [str(argument) for argument in arguments]
    print(f"\n> {subprocess.list2cmdline(command)}", flush=True)
    completed = subprocess.run(command, cwd=cwd, env=env, check=False)
    allowed = allowed_returncodes or {0}
    if completed.returncode not in allowed:
        raise BuildError(f"Command exited with code {completed.returncode}: {command[0]}")
    return completed.returncode


def venv_python() -> Path:
    executable = VENV_DIR / "Scripts" / "python.exe"
    if not executable.is_file():
        raise BuildError(f"Build environment Python was not created at {executable}")
    return executable


def prepare_environment(recreate: bool, include_voice: bool) -> Path:
    if recreate and VENV_DIR.exists():
        print(f"Removing previous build environment: {VENV_DIR}")
        shutil.rmtree(VENV_DIR)
    if not VENV_DIR.exists():
        run([sys.executable, "-m", "venv", VENV_DIR])
    # Keep the large local build environment out of source control without
    # requiring changes to the repository's root ignore file.
    (VENV_DIR / ".gitignore").write_text("*\n!.gitignore\n", encoding="utf-8")
    python = venv_python()
    run([python, "-m", "pip", "install", "--upgrade", "pip"])
    run([python, "-m", "pip", "install", "-r", ROOT / "requirements-dev.txt"])
    if include_voice:
        run([python, "-m", "pip", "install", "-r", ROOT / "requirements-voice.txt"])
    run([python, "-m", "pip", "install", "--no-deps", "-e", ROOT])

    torch_check = (
        "import importlib.util; "
        "assert importlib.util.find_spec('torch') is None, "
        "'torch is installed; recreate .venv-build without PyTorch before packaging'"
    )
    run([python, "-c", torch_check])
    return python


def run_checks(python: Path, include_voice: bool) -> None:
    tests = ROOT / "tests"
    if tests.is_dir():
        result = run([python, "-m", "pytest", "-q"], allowed_returncodes={0, 5})
        if result == 5:
            print("WARNING: pytest collected no tests; continuing with compile/import checks.")
    else:
        print("WARNING: No tests directory exists; pytest was not run. Compile/import checks follow.")

    run(
        [
            python,
            "-m",
            "compileall",
            "-q",
            ROOT / "aether",
            ROOT / "main.py",
            BUILD_DIR / "build.py",
            BUILD_DIR / "generate_icon.py",
        ]
    )
    run([python, "-c", SMOKE_TEST])
    if include_voice:
        run([python, "-c", VOICE_SMOKE_TEST])


def prune_runtime() -> None:
    """Remove unused localizations/plugins while preserving the active UI backend."""
    internal = DIST_APP / "_internal"
    translations = internal / "PySide6" / "translations"
    if translations.is_dir():
        for translation in translations.glob("*.qm"):
            translation.unlink()
    imageformats = internal / "PySide6" / "plugins" / "imageformats"
    if imageformats.is_dir():
        for plugin in imageformats.iterdir():
            if plugin.is_file() and plugin.name.casefold() not in {"qsvg.dll", "qico.dll"}:
                plugin.unlink()
    optional_style = internal / "PySide6" / "plugins" / "styles" / "qmodernwindowsstyle.dll"
    optional_style.unlink(missing_ok=True)


def find_iscc() -> Path | None:
    configured = os.environ.get("ISCC")
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return candidate.resolve()
        raise BuildError(f"ISCC is set but does not identify a file: {candidate}")
    on_path = shutil.which("ISCC.exe") or shutil.which("ISCC")
    if on_path:
        return Path(on_path).resolve()
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(variable)
        if base:
            candidate = Path(base) / "Inno Setup 6" / "ISCC.exe"
            if candidate.is_file():
                return candidate.resolve()
    return None


def check_installer_size() -> None:
    if not INSTALLER.is_file():
        raise BuildError(f"Inno Setup completed without creating {INSTALLER}")
    size = INSTALLER.stat().st_size
    print(f"Installer size: {size:,} bytes ({size / (1024 * 1024):.2f} MiB)")
    if size >= MAX_INSTALLER_BYTES:
        raise BuildError(
            f"Installer exceeds the strict <150 MiB target ({size:,} >= {MAX_INSTALLER_BYTES:,} bytes). "
            "The oversize file was left for inspection; do not publish it as an accepted release."
        )


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voice", action="store_true", help="Include faster-whisper, sounddevice, and SAPI voice runtime.")
    parser.add_argument("--skip-tests", action="store_true", help="Skip pytest and compile/import checks (not recommended).")
    parser.add_argument("--skip-installer", action="store_true", help="Build only dist/AETHER, even when Inno Setup is installed.")
    parser.add_argument(
        "--require-installer",
        action="store_true",
        help="Fail when Inno Setup is unavailable instead of producing only the onedir app.",
    )
    parser.add_argument(
        "--recreate-venv",
        action="store_true",
        help="Delete and recreate .venv-build before installing dependencies.",
    )
    arguments = parser.parse_args()
    if arguments.skip_installer and arguments.require_installer:
        parser.error("--skip-installer and --require-installer cannot be used together")
    return arguments


def main() -> int:
    arguments = parse_arguments()
    if os.name != "nt":
        raise BuildError("The AETHER frozen app and installer must be built on 64-bit Windows.")
    if not (3, 11) <= sys.version_info[:2] < (3, 14):
        raise BuildError(f"Use Python 3.11-3.13; the build interpreter is {sys.version.split()[0]}.")
    if struct.calcsize("P") * 8 != 64:
        raise BuildError("Use a 64-bit Python interpreter for the Windows x64 installer.")

    iscc = find_iscc()
    if arguments.require_installer and iscc is None:
        raise BuildError("Inno Setup 6 (ISCC.exe) is required but was not found on PATH or in standard locations.")

    print(f"Project: {ROOT}")
    print(f"Voice runtime: {'included' if arguments.voice else 'excluded'}")
    python = prepare_environment(arguments.recreate_venv, arguments.voice)
    if not arguments.skip_tests:
        run_checks(python, arguments.voice)

    run([python, BUILD_DIR / "generate_icon.py"])
    build_environment = os.environ.copy()
    build_environment["AETHER_INCLUDE_VOICE"] = "1" if arguments.voice else "0"
    run(
        [
            python,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            ROOT / "dist",
            "--workpath",
            BUILD_DIR / "work",
            BUILD_DIR / "aether.spec",
        ],
        env=build_environment,
    )
    if not (DIST_APP / "AETHER.exe").is_file():
        raise BuildError(f"PyInstaller did not create {DIST_APP / 'AETHER.exe'}")
    print(f"Onedir app built: {DIST_APP / 'AETHER.exe'}")
    prune_runtime()
    run([DIST_APP / "AETHER.exe", "--self-test"])

    if arguments.skip_installer:
        print("Installer compilation skipped by request; no new installer is reported.")
        return 0
    if iscc is None:
        print("WARNING: Inno Setup 6 was not found. The onedir app is ready, but no installer was built.")
        print("Install Inno Setup or set ISCC to ISCC.exe, then rerun this script.")
        return 0

    INSTALLER.parent.mkdir(parents=True, exist_ok=True)
    INSTALLER.unlink(missing_ok=True)  # Never size-check or report a stale installer.
    run([iscc, BUILD_DIR / "installer.iss"])
    check_installer_size()
    print(f"Installer built and passed the size gate: {INSTALLER}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BuildError as error:
        print(f"\nBUILD FAILED: {error}", file=sys.stderr)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        print("\nBuild interrupted.", file=sys.stderr)
        raise SystemExit(130) from None
