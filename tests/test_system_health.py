from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from aether.core.contracts import RiskLevel, ToolResult
from aether.core.hardware import HardwareInfo
from aether.core.registry import ToolRegistry
from aether.tools import system_tools
from aether.tools.system_tools import get_system_health


def process(pid: int, *, cpu: float | None = None, rss: int | None = None, name: str | None = None) -> Any:
    memory_info = SimpleNamespace(rss=rss) if rss is not None else None
    return SimpleNamespace(
        info={
            "pid": pid,
            "name": name or f"process-{pid}",
            "cpu_percent": cpu,
            "memory_info": memory_info,
        }
    )


def install_basic_psutil(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install only in-memory psutil probes; no test touches the host health APIs."""
    gib = 1024**3
    monkeypatch.setattr(system_tools.psutil, "cpu_percent", lambda interval: 37.5)
    monkeypatch.setattr(system_tools.psutil, "cpu_count", lambda logical: 16 if logical else 8)
    monkeypatch.setattr(
        system_tools.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=16 * gib, available=7 * gib, used=9 * gib, percent=56.25),
    )
    monkeypatch.setattr(system_tools.psutil, "disk_partitions", lambda all: [])
    monkeypatch.setattr(system_tools.psutil, "sensors_battery", lambda: None)
    monkeypatch.setattr(system_tools.psutil, "process_iter", lambda attrs, ad_value: iter(()))


def test_health_returns_structured_metrics_and_top_ten_processes(
    monkeypatch: pytest.MonkeyPatch, make_context
) -> None:
    install_basic_psutil(monkeypatch)
    gib = 1024**3
    fixed = SimpleNamespace(device="C:", mountpoint="C:\\", fstype="NTFS", opts="rw,fixed")
    removable = SimpleNamespace(device="D:", mountpoint="D:\\", fstype="FAT32", opts="rw,removable")
    inaccessible = SimpleNamespace(device="E:", mountpoint="E:\\", fstype="NTFS", opts="rw,fixed")
    monkeypatch.setattr(system_tools.psutil, "disk_partitions", lambda all: [fixed, removable, inaccessible])

    def disk_usage(mountpoint: str) -> Any:
        if mountpoint == "E:\\":
            raise PermissionError("synthetic denied disk")
        return SimpleNamespace(total=100 * gib, used=40 * gib, free=60 * gib, percent=40.0)

    monkeypatch.setattr(system_tools.psutil, "disk_usage", disk_usage)
    monkeypatch.setattr(
        system_tools.psutil,
        "sensors_battery",
        lambda: SimpleNamespace(percent=82.0, secsleft=3600, power_plugged=False),
    )
    monkeypatch.setattr(
        system_tools,
        "detect_hardware",
        lambda: HardwareInfo(16.0, 7.0, 16, "Test GPU", 8.0, "cuda"),
    )
    processes = [process(pid, cpu=float(pid), rss=(13 - pid) * 1000) for pid in range(1, 13)]

    class DeniedProcess:
        @property
        def info(self) -> dict[str, Any]:
            raise psutil.AccessDenied(pid=99)

    processes.append(DeniedProcess())
    monkeypatch.setattr(system_tools.psutil, "process_iter", lambda attrs, ad_value: iter(processes))

    result = get_system_health(context=make_context())

    assert isinstance(result, ToolResult)
    assert result.success
    assert result.error is None
    assert result.data["cpu"] == {"percent": 37.5, "logical_cores": 16}
    assert result.data["memory"] == {
        "total_bytes": 16 * gib,
        "available_bytes": 7 * gib,
        "used_bytes": 9 * gib,
        "percent": 56.25,
    }
    assert result.data["disks"] == [
        {
            "device": "C:",
            "mountpoint": "C:\\",
            "filesystem": "NTFS",
            "total_bytes": 100 * gib,
            "used_bytes": 40 * gib,
            "free_bytes": 60 * gib,
            "percent": 40.0,
        }
    ]
    assert result.data["battery"] == {"percent": 82.0, "seconds_remaining": 3600, "power_plugged": False}
    assert result.data["gpu"] == {
        "available": True,
        "name": "Test GPU",
        "vram_gb": 8.0,
        "backend": "cuda",
    }
    assert [item["pid"] for item in result.data["processes"]["by_cpu"]] == list(range(12, 2, -1))
    assert [item["pid"] for item in result.data["processes"]["by_rss"]] == list(range(1, 11))
    assert len(result.data["processes"]["by_cpu"]) == 10
    assert len(result.data["processes"]["by_rss"]) == 10
    assert result.data["processes"]["scanned"] == 12
    assert result.data["processes"]["skipped"] == 1
    assert result.data["processes"]["truncated"] is False
    assert any("disk E:\\" in error for error in result.data["errors"])
    assert result.data["generated_at"].endswith("+00:00")


def test_gpu_failure_never_hides_other_health_data(monkeypatch: pytest.MonkeyPatch, make_context) -> None:
    install_basic_psutil(monkeypatch)
    monkeypatch.setattr(system_tools, "detect_hardware", lambda: (_ for _ in ()).throw(RuntimeError("GPU unavailable")))

    result = get_system_health(context=make_context())

    assert result.success
    assert result.data["cpu"]["percent"] == 37.5
    assert result.data["memory"]["total_bytes"] == 16 * 1024**3
    assert result.data["gpu"]["available"] is False
    assert result.data["gpu"]["name"] is None
    assert result.data["gpu"]["backend"] is None
    assert "GPU unavailable" in result.data["gpu"]["error"]
    assert any(error.startswith("GPU detection: RuntimeError") for error in result.data["errors"])
    assert result.data["battery"] is None


def test_battery_special_times_and_absent_sensor_are_safe(monkeypatch: pytest.MonkeyPatch, make_context) -> None:
    install_basic_psutil(monkeypatch)
    monkeypatch.setattr(
        system_tools,
        "detect_hardware",
        lambda: HardwareInfo(16.0, 7.0, 16),
    )
    monkeypatch.setattr(
        system_tools.psutil,
        "sensors_battery",
        lambda: SimpleNamespace(percent=100.0, secsleft=psutil.POWER_TIME_UNLIMITED, power_plugged=True),
    )

    result = get_system_health(context=make_context())

    assert result.data["battery"] == {"percent": 100.0, "seconds_remaining": None, "power_plugged": True}
    assert result.data["gpu"] == {"available": False, "name": None, "vram_gb": None, "backend": "cpu"}


def test_access_denied_during_iteration_is_counted_and_iteration_continues(
    monkeypatch: pytest.MonkeyPatch, make_context
) -> None:
    install_basic_psutil(monkeypatch)
    monkeypatch.setattr(system_tools, "detect_hardware", lambda: HardwareInfo(16.0, 7.0, 16))

    class DeniedOnce:
        def __init__(self) -> None:
            self.values = iter([process(1, cpu=10.0, rss=100), process(3, cpu=30.0, rss=300)])
            self.denied = False

        def __iter__(self):
            return self

        def __next__(self):
            if not self.denied:
                self.denied = True
                raise psutil.AccessDenied(pid=2)
            return next(self.values)

    monkeypatch.setattr(system_tools.psutil, "process_iter", lambda attrs, ad_value: DeniedOnce())

    result = get_system_health(context=make_context())

    assert result.success
    assert result.data["processes"]["scanned"] == 2
    assert result.data["processes"]["skipped"] == 1
    assert [item["pid"] for item in result.data["processes"]["by_cpu"]] == [3, 1]


def test_process_iteration_has_a_hard_bound(monkeypatch: pytest.MonkeyPatch, make_context) -> None:
    install_basic_psutil(monkeypatch)
    monkeypatch.setattr(system_tools, "detect_hardware", lambda: HardwareInfo(16.0, 7.0, 16))
    monkeypatch.setattr(system_tools, "_MAX_HEALTH_PROCESSES", 5)
    monkeypatch.setattr(
        system_tools.psutil,
        "process_iter",
        lambda attrs, ad_value: iter([process(pid, cpu=float(pid), rss=pid) for pid in range(50)]),
    )

    result = get_system_health(context=make_context())

    processes = result.data["processes"]
    assert processes["scanned"] == 5
    assert processes["truncated"] is True
    assert len(processes["by_cpu"]) == 5
    assert len(processes["by_rss"]) == 5
    assert [item["pid"] for item in processes["by_cpu"]] == [4, 3, 2, 1, 0]


def test_process_enumeration_access_denied_returns_empty_process_data(
    monkeypatch: pytest.MonkeyPatch, make_context
) -> None:
    install_basic_psutil(monkeypatch)
    monkeypatch.setattr(system_tools, "detect_hardware", lambda: HardwareInfo(16.0, 7.0, 16))

    def denied(attrs, ad_value):
        raise psutil.AccessDenied()

    monkeypatch.setattr(system_tools.psutil, "process_iter", denied)

    result = get_system_health(context=make_context())

    assert result.success
    assert result.data["processes"] == {
        "by_cpu": [],
        "by_rss": [],
        "scanned": 0,
        "skipped": 0,
        "truncated": False,
    }
    assert any("process enumeration" in error for error in result.data["errors"])


def test_system_health_registers_as_read_only_without_invoking_probes() -> None:
    registry = ToolRegistry()

    system_tools.register_tools(registry)

    spec = registry.get("get_system_health")
    assert spec.handler is get_system_health
    assert spec.risk is RiskLevel.READ_ONLY
    assert spec.parameters == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    assert len(registry) == 6
