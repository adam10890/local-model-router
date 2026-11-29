"""Hermetic tests for local hardware telemetry."""
from __future__ import annotations

from types import SimpleNamespace

from local_model_router.helpers import compute_monitor as monitor


MIB = 1024 * 1024


def test_query_gpus_parses_valid_rows_and_skips_malformed_rows():
    result = SimpleNamespace(
        returncode=0,
        stdout=(
            "0, NVIDIA GeForce RTX 4090, 24576, 6144, 18432, 37, 49\n"
            "malformed row\n"
            "1, NVIDIA L4, 23034, 1024, 22010, 5, N/A\n"
        ),
        stderr="",
    )
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return result

    gpus = monitor.query_gpus(run=fake_run)

    assert gpus == (
        monitor.GPUStats(0, "NVIDIA GeForce RTX 4090", 24576, 6144, 18432, 37.0, 49.0),
        monitor.GPUStats(1, "NVIDIA L4", 23034, 1024, 22010, 5.0, None),
    )
    assert calls[0][1]["timeout"] == 5
    assert calls[0][1]["shell"] is False


def test_query_gpus_returns_empty_when_nvidia_smi_is_unavailable():
    def missing(*args, **kwargs):
        raise FileNotFoundError("nvidia-smi")

    assert monitor.query_gpus(run=missing) == ()


def test_query_cpu_reports_cross_platform_utilization_and_available_ram():
    intervals = []

    def cpu_percent(interval=None):
        intervals.append(interval)
        return 37.5

    fake_psutil = SimpleNamespace(
        cpu_percent=cpu_percent,
        virtual_memory=lambda: SimpleNamespace(
            total=16 * MIB,
            available=6 * MIB,
        ),
    )

    cpu = monitor.query_cpu(psutil_module=fake_psutil)

    assert cpu == monitor.CPUStats(
        utilization_pct=37.5,
        ram_total_mb=16,
        ram_used_mb=10,
        ram_available_mb=6,
    )
    assert intervals == [0.1]


def test_scan_hardware_serializes_compute_and_backward_compatible_vram():
    gpu = monitor.GPUStats(
        id=0,
        name="NVIDIA GeForce RTX 4090",
        total_vram_mb=24576,
        used_vram_mb=6144,
        free_vram_mb=18432,
        utilization_pct=37.0,
        temperature_c=49.0,
    )
    cpu = monitor.CPUStats(
        utilization_pct=25.0,
        ram_total_mb=32768,
        ram_used_mb=12288,
        ram_available_mb=20480,
    )

    snapshot = monitor.scan_hardware(
        gpu_query=lambda: (gpu,),
        cpu_query=lambda: cpu,
        input_query=lambda: 0,
        clock=lambda: 1_750_000_000.25,
    )

    assert snapshot.to_dict() == {
        "available": True,
        "timestamp": 1_750_000_000.25,
        "gpus": [
            {
                "id": 0,
                "name": "NVIDIA GeForce RTX 4090",
                "total_vram_mb": 24576,
                "used_vram_mb": 6144,
                "free_vram_mb": 18432,
                "utilization_pct": 37.0,
                "temperature_c": 49.0,
            }
        ],
        "cpu": {"utilization_pct": 25.0},
        "ram": {
            "total_mb": 32768,
            "used_mb": 12288,
            "available_mb": 20480,
            "utilization_pct": 37.5,
        },
        "console_input_age_ms": 0,
    }
    assert snapshot.vram_summary() == {
        "total_gb": 24.0,
        "used_gb": 6.0,
        "available_gb": 18.0,
        "source": "nvidia-smi",
    }


def test_vram_summary_is_explicit_when_no_nvidia_gpu_is_visible():
    snapshot = monitor.ComputeSnapshot(
        timestamp=1_750_000_000.25,
        gpus=(),
        cpu=monitor.CPUStats(0.0, 1024, 512, 512),
    )

    assert snapshot.vram_summary() == {
        "total_gb": None,
        "used_gb": None,
        "available_gb": None,
        "source": "nvidia-smi_unavailable",
    }


def _age(sessions, ticks, platform="win32"):
    return monitor.query_console_input_age(
        platform=platform,
        read_sessions=lambda: sessions,
        read_ticks=lambda: ticks,
    )


def test_console_input_age_keeps_verified_zero_and_elapsed_time():
    assert _age((1, 1), (5_000, 5_000)) == 0
    assert _age((1, 1), (1_000, 2_500)) == 1_500


def test_console_input_age_handles_tick_counter_rollover():
    assert _age((4, 4), (0xFFFFFFF0, 0x10)) == 0x20
    assert _age((1, 1), (0xFFFFFFFF, 0)) == 1


def test_future_ticks_are_unknown_and_zero_and_rollover_stay():
    assert _age((1, 1), (0, 0xFFFFFFFF)) is None
    assert _age((1, 1), (1_001, 1_000)) is None
    assert _age((1, 1), (2_001, 1_000)) is None
    assert _age((1, 1), (1_000, 1_000)) == 0
    assert _age((1, 1), (0xFFFFFFF0, 0x10)) == 0x20
    assert _age((1, 1), (0xFFFFFFFF, 0)) == 1


def test_console_change_after_input_read_is_unknown():
    samples = iter(((1, 1), (2, 2)))
    ticks_called = []

    def sessions():
        return next(samples)

    def ticks():
        ticks_called.append("ticks")
        return (1_000, 1_500)

    assert monitor.query_console_input_age(
        platform="win32",
        read_sessions=sessions,
        read_ticks=ticks,
    ) is None
    assert ticks_called == ["ticks"]


def test_console_recheck_failure_is_unknown():
    calls = {"n": 0}

    def sessions():
        calls["n"] += 1
        if calls["n"] == 1:
            return (1, 1)
        raise OSError("console changed")

    assert monitor.query_console_input_age(
        platform="win32",
        read_sessions=sessions,
        read_ticks=lambda: (1_000, 1_500),
    ) is None
    assert calls["n"] == 2


def test_console_input_age_is_unknown_when_session_or_platform_is_unverified():
    calls = []

    def ticks():
        calls.append("ticks")
        return (0, 0)

    assert monitor.query_console_input_age(
        platform="linux",
        read_sessions=lambda: (1, 1),
        read_ticks=ticks,
    ) is None
    assert calls == []
    for sessions in ((0, 0), (0xFFFFFFFF, 1), (2, 1), (True, 1), (-1, 1)):
        assert monitor.query_console_input_age(
            platform="win32",
            read_sessions=lambda sessions=sessions: sessions,
            read_ticks=ticks,
        ) is None
    assert calls == []


def test_console_input_age_is_unknown_when_the_reading_fails():
    def broken_sessions():
        raise OSError("session")

    def broken_ticks():
        raise OSError("ticks")

    assert monitor.query_console_input_age(
        platform="win32",
        read_sessions=broken_sessions,
        read_ticks=lambda: (1, 2),
    ) is None
    assert monitor.query_console_input_age(
        platform="win32",
        read_sessions=lambda: (1, 1),
        read_ticks=broken_ticks,
    ) is None
    assert _age((1, 1), (True, 10)) is None
    assert _age((1, 1), (-1, 10)) is None
    assert _age((1, 1), (1 << 32, 0)) is None


def test_scan_hardware_stores_only_input_age_and_keeps_other_telemetry():
    cpu = monitor.CPUStats(1.0, 2048, 1024, 1024)

    def unavailable():
        raise OSError("unavailable")

    unknown = monitor.scan_hardware(
        gpu_query=lambda: (),
        cpu_query=lambda: cpu,
        input_query=lambda: None,
        clock=lambda: 10.0,
    )
    failed = monitor.scan_hardware(
        gpu_query=lambda: (),
        cpu_query=lambda: cpu,
        input_query=unavailable,
        clock=lambda: 10.0,
    )
    rejected = monitor.scan_hardware(
        gpu_query=lambda: (),
        cpu_query=lambda: cpu,
        input_query=lambda: {"session_id": 1, "dwTime": 5},
        clock=lambda: 10.0,
    )

    assert unknown.console_input_age_ms is None
    assert failed.console_input_age_ms is None
    assert rejected.console_input_age_ms is None
    for snapshot in (unknown, failed, rejected):
        body = snapshot.to_dict()
        assert body["cpu"] == {"utilization_pct": 1.0}
        assert body["ram"]["total_mb"] == 2048
        assert set(body) == {
            "available",
            "timestamp",
            "gpus",
            "cpu",
            "ram",
            "console_input_age_ms",
        }
        assert "session" not in str(body)
        assert "tick" not in str(body).lower()
