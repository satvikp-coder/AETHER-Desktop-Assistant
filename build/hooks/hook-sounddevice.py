"""Collect only the x64 Windows PortAudio runtime required by AETHER."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

datas = [
    (source, destination)
    for source, destination in collect_data_files("_sounddevice_data")
    if Path(source).name.casefold() == "libportaudio64bit.dll"
]
