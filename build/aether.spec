# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir build for AETHER 1.0.

Run from the repository root through build/build.py. The default build contains
CPU llama.cpp and all core tools, but not voice or PyTorch. Set
AETHER_INCLUDE_VOICE=1 to collect the optional voice runtime.
"""

import os
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

BUILD_DIR = Path(SPECPATH).resolve()
ROOT = BUILD_DIR.parent
INCLUDE_VOICE = os.environ.get("AETHER_INCLUDE_VOICE", "0") == "1"

# Include both the UI's SVG and the root Windows icon used by distribution files.
datas = [
    (str(ROOT / "aether" / "assets"), "aether/assets"),
    (str(ROOT / "assets"), "assets"),
    (str(ROOT / "LICENSE"), "."),
]
binaries = []
hiddenimports = [
    "PySide6.QtSvg",  # QIcon loads aether.svg through Qt's SVG plugin.
    "pynput.keyboard._win32",
    "pynput.mouse._win32",
    "pyttsx3.drivers.sapi5",
    "keyring.backends.Windows",
    "screen_brightness_control.windows",
    "winsdk.windows.devices.radios",
]


def collect_package(name: str, *, exclude_prefixes: tuple[str, ...] = ()) -> None:
    """Collect native libraries/data and lazy modules for a required package."""
    package_datas, package_binaries, package_hiddenimports = collect_all(name)
    datas.extend(package_datas)
    binaries.extend(package_binaries)
    hiddenimports.extend(
        module
        for module in package_hiddenimports
        if not any(module.startswith(prefix) for prefix in exclude_prefixes)
    )


# These packages load native libraries, model data, drivers, or submodules at
# runtime in ways that a plain import graph does not reliably capture.
collect_package("llama_cpp", exclude_prefixes=("llama_cpp.server",))
collect_package("playwright")
collect_package("rapidocr_onnxruntime")

datas = [
    (source, destination)
    for source, destination in datas
    if Path(source).name.casefold() != "node.exe"
]

# Playwright drives installed Chrome through CDP. Its 95+ MiB Node executable is
# resolved at runtime from the system or a pinned, verified one-time download.
binaries = [
    (source, destination)
    for source, destination in binaries
    if not destination.replace("\\", "/").lower().endswith("playwright/driver/node.exe")
]

# ONNX Runtime and WinRT have their own PyInstaller hooks for ordinary imports;
# these additions retain provider DLLs and the radio projection's native files.
binaries.extend(collect_dynamic_libs("onnxruntime"))
datas.extend(collect_data_files("winsdk"))
binaries.extend(collect_dynamic_libs("winsdk"))
hiddenimports.extend(collect_submodules("winsdk.windows.devices.radios"))

if INCLUDE_VOICE:
    # Voice builds include local STT and Windows SAPI TTS. Kokoro/Piper remain
    # optional source-installed engines to keep the installer below 150 MiB.
    for package in ("faster_whisper", "ctranslate2", "av", "tokenizers", "sounddevice"):
        collect_package(package)
    # sounddevice's official Windows wheel stores PortAudio in this separate
    # data-only distribution. It is installed transitively on Windows.
    collect_package("_sounddevice_data")

# Type stubs are never executed. PortAudio ships binaries for other operating
# systems and architectures; only the native x64 Windows DLL is required.
datas = [
    (source, destination)
    for source, destination in datas
    if not source.casefold().endswith(".pyi")
    and (
        "portaudio-binaries" not in source.replace("\\", "/").casefold()
        or Path(source).name.casefold() == "libportaudio64bit.dll"
    )
]
binaries = [
    (source, destination)
    for source, destination in binaries
    if "portaudio-binaries" not in source.replace("\\", "/").casefold()
    or Path(source).name.casefold() == "libportaudio64bit.dll"
]

excludes = [
    # Large ML frameworks are optional hardware probes only, never bundled.
    "torch",
    "torch_directml",
    "torchvision",
    "torchaudio",
    "tensorflow",
    "jax",
    "llama_cpp.server",
    "pytest",
    "_pytest",
    "mypy",
    "ruff",
    "build",
    "tkinter",
    "_tkinter",
    "numpy.testing",
    "numpy.f2py",
    "PySide6.QtNetwork",
    "kokoro_onnx",
    "piper",
    # Qt modules unused by this Widgets-only application. PySide6-Essentials
    # already avoids the Addons distribution; these also protect custom builds.
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DRender",
    "PySide6.QtBluetooth",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtDesigner",
    "PySide6.QtGraphs",
    "PySide6.QtHelp",
    "PySide6.QtLocation",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtNfc",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtPositioning",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtSpatialAudio",
    "PySide6.QtSql",
    "PySide6.QtStateMachine",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtUiTools",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
]

if not INCLUDE_VOICE:
    excludes.extend(
        [
            "faster_whisper",
            "ctranslate2",
            "av",
            "sounddevice",
            "_sounddevice_data",
        ]
    )

analysis = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(ROOT / "build" / "hooks")],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(analysis.pure)

executable = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="AETHER",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    contents_directory="_internal",
    version=str(BUILD_DIR / "version_info.txt"),
    icon=str(ROOT / "assets" / "icon.ico"),
)

bundle = COLLECT(
    executable,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AETHER",
)
