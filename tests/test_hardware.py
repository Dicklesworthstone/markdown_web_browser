from __future__ import annotations

import subprocess
from typing import Sequence

import pytest

from app import hardware
from app.hardware import (
    detect_host_capabilities,
    get_host_capabilities,
    reset_host_capabilities_cache,
)


def _runner(stdout: str, *, returncode: int = 0):
    def _invoke(command: Sequence[str], timeout_seconds: float) -> subprocess.CompletedProcess[str]:
        _ = timeout_seconds
        return subprocess.CompletedProcess(
            args=list(command),
            returncode=returncode,
            stdout=stdout,
            stderr="",
        )

    return _invoke


@pytest.mark.parametrize(
    ("own", "limits", "cores"),
    [
        pytest.param("0::/\n", {"": "150000 100000"}, 2, id="container with one and a half"),
        pytest.param(
            "0::/a.slice/b.service\n",
            {"/a.slice/b.service": "400000 100000", "": "100000 100000"},
            4,
            id="service with four",
        ),
        pytest.param(
            "0::/docker/1f\n", {"": "50000 100000"}, 1, id="container that sees the host's name"
        ),
        pytest.param("0::/\n", {"": "max 100000"}, 16, id="no limit"),
        pytest.param("0::/\n", {"": "9900000 100000"}, 16, id="limit above the machine"),
        pytest.param(None, {}, 16, id="no such files, as on a Mac"),
    ],
)
def test_available_cores_respect_the_limit_of_a_container(
    tmp_path, monkeypatch, own, limits, cores
) -> None:
    monkeypatch.setattr(hardware.os, "process_cpu_count", lambda: 16)
    monkeypatch.setattr(hardware, "_CGROUPS", tmp_path / "groups")
    monkeypatch.setattr(hardware, "_OWN_CGROUP", tmp_path / "own")
    if own is not None:
        (tmp_path / "own").write_text(own)
    for group, limit in limits.items():
        folder = tmp_path / f"groups{group}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cpu.max").write_text(limit + "\n")
    assert hardware.available_cores() == cores


def test_detect_host_capabilities_handles_missing_nvidia_smi() -> None:
    def _missing_runner(
        command: Sequence[str], timeout_seconds: float
    ) -> subprocess.CompletedProcess[str]:
        _ = (command, timeout_seconds)
        raise FileNotFoundError

    snapshot = detect_host_capabilities(command_runner=_missing_runner)
    assert snapshot.gpu_count == 0
    assert "nvidia-smi-missing" in snapshot.detection_warnings
    assert snapshot.preferred_hardware_path == "cpu"
    assert snapshot.cpu_logical_cores >= 1
    assert snapshot.cpu_physical_cores >= 1


def test_detect_host_capabilities_parses_nvidia_multi_gpu_inventory() -> None:
    snapshot = detect_host_capabilities(
        command_runner=_runner(
            "0, NVIDIA A100-SXM4-40GB, 40536, 550.54.15, 12.4\n"
            "1, NVIDIA A100-SXM4-40GB, 40536, 550.54.15, 12.4\n"
        )
    )
    assert snapshot.gpu_count == 2
    assert snapshot.has_gpu is True
    assert snapshot.preferred_hardware_path == "gpu"
    assert snapshot.detection_sources == ("nvidia-smi",)
    assert snapshot.gpu_devices[0].vendor == "nvidia"
    assert snapshot.gpu_devices[0].memory_total_mb == 40536
    assert snapshot.gpu_devices[0].runtime_version == "12.4"


def test_detect_host_capabilities_records_parse_warnings() -> None:
    snapshot = detect_host_capabilities(command_runner=_runner("abc,broken,row\n"))
    assert snapshot.gpu_count == 0
    assert "nvidia-smi-parse-error" in snapshot.detection_warnings


def test_hardware_snapshot_to_dict_shape() -> None:
    snapshot = detect_host_capabilities(command_runner=_runner("", returncode=0))
    payload = snapshot.to_dict()
    assert snapshot.cpu_logical_cores >= 1
    assert payload["gpu_count"] == snapshot.gpu_count
    assert payload["preferred_hardware_path"] == snapshot.preferred_hardware_path
    assert isinstance(payload["gpu_devices"], list)


def test_hardware_snapshot_cache_reset() -> None:
    reset_host_capabilities_cache()
    first = get_host_capabilities()
    second = get_host_capabilities()
    assert first == second
    reset_host_capabilities_cache()
