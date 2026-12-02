"""Hardware discovery and deterministic local-model selection.

Only psutil is required for detection.  torch, torch-directml, and PowerShell are
optional probes; none of them is imported at module import time.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

from aether.core.config import Settings

SMALL_MODEL_REPO = "Qwen/Qwen2.5-3B-Instruct-GGUF"
LARGE_MODEL_REPO = "Qwen/Qwen2.5-7B-Instruct-GGUF"
MODEL_FILENAME = "qwen2.5-3b-instruct-q4_k_m.gguf"
LARGE_MODEL_FILENAMES = (
    "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
    "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
)
LOW_MEMORY_THRESHOLD_GB = 12.0
GPU_MODEL_THRESHOLD_GB = 6.0


@dataclass(frozen=True, slots=True)
class HardwareInfo:
    """A snapshot of resources relevant to local inference."""

    total_ram_gb: float
    available_ram_gb: float
    cpu_threads: int
    gpu_name: str | None = None
    gpu_vram_gb: float | None = None
    gpu_backend: str = "cpu"

    @property
    def has_gpu(self) -> bool:
        return self.gpu_backend != "cpu" and self.gpu_name is not None

    @property
    def cpu_only(self) -> bool:
        return not self.has_gpu

    @property
    def ram_gb(self) -> float:
        """Compatibility-friendly short name for total physical RAM."""
        return self.total_ram_gb

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_ram_gb": self.total_ram_gb,
            "available_ram_gb": self.available_ram_gb,
            "cpu_threads": self.cpu_threads,
            "gpu_name": self.gpu_name,
            "gpu_vram_gb": self.gpu_vram_gb,
            "gpu_backend": self.gpu_backend,
            "has_gpu": self.has_gpu,
        }


@dataclass(frozen=True, slots=True)
class ModelSelection:
    """The GGUF artifact and llama.cpp backend selected for this machine."""

    repo_id: str
    filename: str
    gpu_layers: int
    reason: str
    additional_filenames: tuple[str, ...] = ()

    @property
    def filenames(self) -> tuple[str, ...]:
        return (self.filename, *self.additional_filenames)

    @property
    def model_repo(self) -> str:
        return self.repo_id

    @property
    def model_filename(self) -> str:
        return self.filename

    @property
    def uses_gpu(self) -> bool:
        return self.gpu_layers != 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "repo_id": self.repo_id,
            "filename": self.filename,
            "filenames": list(self.filenames),
            "gpu_layers": self.gpu_layers,
            "reason": self.reason,
        }


def _gb(value: float) -> float:
    return round(float(value) / (1024**3), 2)


def _cuda_info() -> tuple[str, float] | None:
    """Return the CUDA device with the most VRAM, if torch can provide one."""
    try:
        import torch  # type: ignore[import-not-found]

        if not torch.cuda.is_available() or torch.cuda.device_count() < 1:
            return None
        devices: list[tuple[float, str]] = []
        for index in range(torch.cuda.device_count()):
            properties = torch.cuda.get_device_properties(index)
            name = str(properties.name or f"CUDA device {index}")
            devices.append((_gb(properties.total_memory), name))
        vram, name = max(devices, key=lambda item: item[0])
        return name, vram
    except (ImportError, OSError, RuntimeError, AttributeError):
        # A broken optional CUDA installation must not prevent CPU inference.
        return None


def _directml_info() -> str | None:
    try:
        import torch_directml  # type: ignore[import-not-found]

        if hasattr(torch_directml, "is_available") and not torch_directml.is_available():
            return None
        count = int(torch_directml.device_count())
        if count < 1:
            return None
        if hasattr(torch_directml, "device_name"):
            name = str(torch_directml.device_name(0)).strip()
            if name:
                return name
        return "DirectML GPU"
    except (ImportError, OSError, RuntimeError, AttributeError, TypeError, ValueError):
        return None


def _windows_gpu_info() -> tuple[str, float | None] | None:
    """Query local Windows video controllers without WMI or network services."""
    if sys.platform != "win32":
        return None
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-CimInstance -ClassName Win32_VideoController | "
        "ForEach-Object { [PSCustomObject]@{ Name=[string]$_.Name; "
        "AdapterRAM=[uint64]$_.AdapterRAM } } | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        payload = json.loads(result.stdout)
        rows = payload if isinstance(payload, list) else [payload]
        adapters: list[tuple[float | None, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("Name") or "").strip()
            if not name or "microsoft basic display" in name.lower():
                continue
            raw_memory = row.get("AdapterRAM")
            try:
                memory = int(raw_memory or 0)
            except (TypeError, ValueError, OverflowError):
                memory = 0
            adapters.append((_gb(memory) if memory > 0 else None, name))
        if not adapters:
            return None
        # Prefer a known VRAM value, then the first reported display adapter.
        with_memory = [item for item in adapters if item[0] is not None]
        if with_memory:
            vram, name = max(with_memory, key=lambda item: item[0] or 0.0)
            return name, vram
        return adapters[0][1], None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError):
        return None


def detect_hardware() -> HardwareInfo:
    """Inspect RAM and the best available local GPU.

    psutil is deliberately the sole required detection dependency.  CUDA takes
    precedence because it exposes reliable VRAM; DirectML and the Windows display
    adapter query are progressively more general fallbacks.
    """
    try:
        import psutil
    except ImportError as exc:
        raise RuntimeError(
            "Hardware detection requires psutil. Install the 'psutil' package."
        ) from exc

    memory = psutil.virtual_memory()
    total_ram = _gb(memory.total)
    available_ram = _gb(memory.available)
    cpu_threads = max(1, os.cpu_count() or 1)

    cuda = _cuda_info()
    if cuda is not None:
        cuda_name, cuda_vram = cuda
        return HardwareInfo(total_ram, available_ram, cpu_threads, cuda_name, cuda_vram, "cuda")

    directml_name = _directml_info()
    windows = _windows_gpu_info()
    if directml_name is not None:
        directml_vram = windows[1] if windows is not None else None
        name = directml_name
        if windows is not None and name == "DirectML GPU":
            name = windows[0]
        return HardwareInfo(total_ram, available_ram, cpu_threads, name, directml_vram, "directml")
    if windows is not None:
        windows_name, windows_vram = windows
        return HardwareInfo(total_ram, available_ram, cpu_threads, windows_name, windows_vram, "windows")

    return HardwareInfo(total_ram, available_ram, cpu_threads)


def select_model(settings: Settings, hardware: HardwareInfo | None = None) -> ModelSelection:
    """Select a Q4_K_M Qwen model, honoring either settings override.

    A CPU-only machine with less than 12 GiB RAM receives the 3B model.  All
    other configurations use 7B.  Supplying only one override retains the
    automatically selected value for the other setting.
    """
    info = hardware or detect_hardware()
    vram = info.gpu_vram_gb if info.has_gpu else None
    small = info.total_ram_gb < LOW_MEMORY_THRESHOLD_GB and (
        vram is None or vram < GPU_MODEL_THRESHOLD_GB
    )
    repo = SMALL_MODEL_REPO if small else LARGE_MODEL_REPO
    filename = MODEL_FILENAME if small else LARGE_MODEL_FILENAMES[0]
    additional = () if small else LARGE_MODEL_FILENAMES[1:]
    reason = (
        "Less than 12 GiB RAM and no GPU with at least 6 GiB VRAM; selected the 3B model."
        if small
        else "At least 12 GiB RAM or a GPU with at least 6 GiB VRAM; selected the 7B model."
    )
    if settings.model_repo:
        repo = settings.model_repo.strip()
        reason += " Model repository overridden in settings."
    if settings.model_filename:
        filename = settings.model_filename.strip()
        additional = ()
        reason += " Model filename overridden in settings; multipart defaults disabled."
    if not repo or not filename:
        raise ValueError("model_repo and model_filename overrides must not be blank.")

    required_vram = 3.0 if small else GPU_MODEL_THRESHOLD_GB
    can_offload = info.has_gpu and vram is not None and vram >= required_vram
    return ModelSelection(
        repo_id=repo,
        filename=filename,
        gpu_layers=-1 if can_offload else 0,
        reason=reason,
        additional_filenames=additional,
    )


def recommend_model(
    hardware: HardwareInfo | None = None, settings: Settings | None = None
) -> ModelSelection:
    """Convenience wrapper for callers that only need a recommendation."""
    return select_model(settings or Settings(), hardware)
