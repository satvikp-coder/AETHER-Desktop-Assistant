from __future__ import annotations

from types import SimpleNamespace

import pytest

from aether.core import hardware as hardware_module
from aether.core.config import Settings
from aether.core.hardware import (
    LARGE_MODEL_REPO,
    LOW_MEMORY_THRESHOLD_GB,
    SMALL_MODEL_REPO,
    HardwareInfo,
    detect_hardware,
    recommend_model,
    select_model,
)


def machine(
    ram: float,
    *,
    gpu_name: str | None = None,
    gpu_backend: str = "cpu",
    vram: float | None = None,
) -> HardwareInfo:
    return HardwareInfo(
        total_ram_gb=ram,
        available_ram_gb=ram / 2,
        cpu_threads=8,
        gpu_name=gpu_name,
        gpu_vram_gb=vram,
        gpu_backend=gpu_backend,
    )


@pytest.mark.parametrize(
    ("info", "expected_repo", "expected_size", "expected_layers"),
    [
        (machine(11.99), SMALL_MODEL_REPO, "3b", 0),
        (machine(LOW_MEMORY_THRESHOLD_GB), LARGE_MODEL_REPO, "7b", 0),
        (machine(32), LARGE_MODEL_REPO, "7b", 0),
        (machine(4, gpu_name="Test GPU", gpu_backend="cuda", vram=8), LARGE_MODEL_REPO, "7b", -1),
        (machine(4, gpu_name="Test GPU", gpu_backend="directml"), SMALL_MODEL_REPO, "3b", 0),
        (machine(8, gpu_name="Small GPU", gpu_backend="cuda", vram=4), SMALL_MODEL_REPO, "3b", -1),
        (machine(16, gpu_name="Small GPU", gpu_backend="cuda", vram=4), LARGE_MODEL_REPO, "7b", 0),
    ],
)
def test_model_selection_obeys_memory_threshold_and_gpu_override(
    info: HardwareInfo,
    expected_repo: str,
    expected_size: str,
    expected_layers: int,
) -> None:
    selection = select_model(Settings(), info)

    assert selection.repo_id == expected_repo
    assert selection.model_repo == expected_repo
    assert expected_size in selection.filename
    assert selection.model_filename == selection.filename
    if expected_size == "7b":
        assert selection.filenames == (
            "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
            "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
        )
    else:
        assert selection.filenames == ("qwen2.5-3b-instruct-q4_k_m.gguf",)
    assert selection.gpu_layers == expected_layers
    assert selection.uses_gpu is (expected_layers != 0)
    assert selection.as_dict()["reason"] == selection.reason


def test_gpu_backend_without_a_device_name_is_treated_as_cpu_only() -> None:
    info = machine(8, gpu_backend="cuda")

    assert not info.has_gpu
    assert info.cpu_only
    assert select_model(Settings(), info).repo_id == SMALL_MODEL_REPO


def test_single_model_overrides_retain_the_other_automatic_value() -> None:
    info = machine(8)
    repository_override = select_model(Settings(model_repo=" local/custom "), info)
    filename_override = select_model(Settings(model_filename=" custom.gguf "), info)

    assert repository_override.repo_id == "local/custom"
    assert repository_override.filename == "qwen2.5-3b-instruct-q4_k_m.gguf"
    assert "repository overridden" in repository_override.reason
    assert filename_override.repo_id == SMALL_MODEL_REPO
    assert filename_override.filename == "custom.gguf"
    assert "filename overridden" in filename_override.reason


def test_both_model_overrides_are_trimmed_and_recorded() -> None:
    selection = select_model(
        Settings(model_repo=" org/model ", model_filename=" artifact.gguf "),
        machine(16),
    )

    assert (selection.repo_id, selection.filename) == ("org/model", "artifact.gguf")
    assert "repository overridden" in selection.reason
    assert "filename overridden" in selection.reason


@pytest.mark.parametrize(
    "settings",
    [Settings(model_repo="   "), Settings(model_filename="\t")],
)
def test_blank_model_overrides_are_rejected(settings: Settings) -> None:
    with pytest.raises(ValueError, match="must not be blank"):
        select_model(settings, machine(16))


def test_hardware_info_compatibility_properties_and_serialization() -> None:
    info = machine(16, gpu_name="GPU", gpu_backend="windows", vram=4)

    assert info.ram_gb == 16
    assert info.has_gpu
    assert not info.cpu_only
    assert info.as_dict() == {
        "total_ram_gb": 16,
        "available_ram_gb": 8,
        "cpu_threads": 8,
        "gpu_name": "GPU",
        "gpu_vram_gb": 4,
        "gpu_backend": "windows",
        "has_gpu": True,
    }


def test_recommend_model_uses_supplied_hardware_without_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hardware_module,
        "detect_hardware",
        lambda: (_ for _ in ()).throw(AssertionError("detection must not run")),
    )

    assert recommend_model(machine(8), Settings()).repo_id == SMALL_MODEL_REPO


@pytest.mark.parametrize(
    ("cuda", "directml", "windows", "expected_backend", "expected_name", "expected_vram"),
    [
        (("CUDA GPU", 12.0), "DirectML GPU", ("Windows GPU", 4.0), "cuda", "CUDA GPU", 12.0),
        (None, "DirectML GPU", ("Windows GPU", 4.0), "directml", "Windows GPU", 4.0),
        (None, "Named DML", None, "directml", "Named DML", None),
        (None, None, ("Windows GPU", 6.0), "windows", "Windows GPU", 6.0),
        (None, None, None, "cpu", None, None),
    ],
)
def test_detect_hardware_uses_deterministic_probe_precedence(
    monkeypatch: pytest.MonkeyPatch,
    cuda: tuple[str, float] | None,
    directml: str | None,
    windows: tuple[str, float | None] | None,
    expected_backend: str,
    expected_name: str | None,
    expected_vram: float | None,
) -> None:
    fake_psutil = SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(total=16 * 1024**3, available=8 * 1024**3)
    )
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake_psutil)
    monkeypatch.setattr(hardware_module.os, "cpu_count", lambda: 12)
    monkeypatch.setattr(hardware_module, "_cuda_info", lambda: cuda)
    monkeypatch.setattr(hardware_module, "_directml_info", lambda: directml)
    monkeypatch.setattr(hardware_module, "_windows_gpu_info", lambda: windows)

    info = detect_hardware()

    assert (info.total_ram_gb, info.available_ram_gb, info.cpu_threads) == (16.0, 8.0, 12)
    assert (info.gpu_backend, info.gpu_name, info.gpu_vram_gb) == (
        expected_backend,
        expected_name,
        expected_vram,
    )
