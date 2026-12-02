"""Playwright hook retaining its driver JS but not its duplicate Node runtime."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

datas = [
    (source, destination)
    for source, destination in collect_data_files("playwright")
    if Path(source).name.casefold() != "node.exe"
]
