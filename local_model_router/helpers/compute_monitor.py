"""Best-effort local GPU, CPU, RAM, and console-input age telemetry."""
from __future__ import annotations

import logging
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable

import psutil

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
_TICK_MODULUS = 1 << 32
_NO_CONSOLE_SESSION = 0xFFFFFFFF
_NVIDIA_SMI_COMMAND = (
    "nvidia-smi",
    "--query-gpu=index,name,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu",
    "--format=csv,noheader,nounits",
)


@dataclass(frozen=True)
class GPUStats:
    id: int
    name: str
    total_vram_mb: int
    used_vram_mb: int
    free_vram_mb: int
    utilization_pct: float
    temperature_c: float | None


@dataclass(frozen=True)
class CPUStats:
    utilization_pct: float
    ram_total_mb: int
    ram_used_mb: int
    ram_available_mb: int


@dataclass(frozen=True)
class ComputeSnapshot:
    timestamp: float
    gpus: tuple[GPUStats, ...]
    cpu: CPUStats
    console_input_age_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        ram_utilization = (
            self.cpu.ram_used_mb / self.cpu.ram_total_mb * 100
            if self.cpu.ram_total_mb
            else 0.0
        )
        return {
            "available": True,
            "timestamp": self.timestamp,
            "gpus": [asdict(gpu) for gpu in self.gpus],
            "cpu": {"utilization_pct": self.cpu.utilization_pct},
            "ram": {
                "total_mb": self.cpu.ram_total_mb,
                "used_mb": self.cpu.ram_used_mb,
                "available_mb": self.cpu.ram_available_mb,
                "utilization_pct": round(ram_utilization, 1),
            },
            "console_input_age_ms": self.console_input_age_ms,
        }

    def vram_summary(self) -> dict[str, float | str | None]:
        if not self.gpus:
            return {
                "total_gb": None,
                "used_gb": None,
                "available_gb": None,
                "source": "nvidia-smi_unavailable",
            }

        total_mb = sum(gpu.total_vram_mb for gpu in self.gpus)
        used_mb = sum(gpu.used_vram_mb for gpu in self.gpus)
        available_mb = sum(gpu.free_vram_mb for gpu in self.gpus)
        return {
            "total_gb": round(total_mb / 1024, 2),
            "used_gb": round(used_mb / 1024, 2),
            "available_gb": round(available_mb / 1024, 2),
            "source": "nvidia-smi",
        }


def _optional_float(value: str) -> float | None:
    return None if value.upper() == "N/A" else float(value)


def query_gpus(
    *,
    run: Callable[..., Any] = subprocess.run,
) -> tuple[GPUStats, ...]:
    """Return NVIDIA GPU data, or an empty tuple when it is unavailable."""
    try:
        result = run(
            _NVIDIA_SMI_COMMAND,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            shell=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.debug("nvidia-smi unavailable: %s", exc)
        return ()

    if result.returncode != 0:
        logger.debug("nvidia-smi failed: %s", result.stderr.strip())
        return ()

    gpus = []
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 7:
            logger.warning("Ignoring malformed nvidia-smi row")
            continue
        try:
            gpus.append(
                GPUStats(
                    id=int(parts[0]),
                    name=parts[1],
                    total_vram_mb=int(float(parts[2])),
                    used_vram_mb=int(float(parts[3])),
                    free_vram_mb=int(float(parts[4])),
                    utilization_pct=float(parts[5]),
                    temperature_c=_optional_float(parts[6]),
                )
            )
        except ValueError:
            logger.warning("Ignoring invalid nvidia-smi values")
    return tuple(gpus)


def query_cpu(*, psutil_module: Any = psutil) -> CPUStats:
    """Return cross-platform CPU and RAM data from psutil."""
    memory = psutil_module.virtual_memory()
    total_mb = int(memory.total // _MIB)
    available_mb = int(memory.available // _MIB)
    return CPUStats(
        utilization_pct=round(float(psutil_module.cpu_percent(interval=0.1)), 1),
        ram_total_mb=total_mb,
        ram_used_mb=max(0, total_mb - available_mb),
        ram_available_mb=available_mb,
    )


def _dword(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 0xFFFFFFFF


def _sessions_verified(console_session: object, process_session: object) -> bool:
    """True only when this process is in the interactive console session.

    Session 0 is the non-interactive service session. ``0xFFFFFFFF`` means no
    console is attached. A mismatch means ``GetLastInputInfo`` would describe
    a different session, so the reading is not the active console.
    """
    if not _dword(console_session) or not _dword(process_session):
        return False
    if console_session in (0, _NO_CONSOLE_SESSION):
        return False
    return console_session == process_session


def _elapsed_ms(last_tick: int, now_tick: int) -> int | None:
    """Short forward arc from ``last_tick`` to ``now_tick``, or None if ambiguous.

    On a 32-bit clock the long way around is the same pair as a short step in
    the other direction. ``last_tick=0`` with ``now_tick=0xFFFFFFFF`` is that
    long arc and is rejected. A genuine rollover is the short arc across zero,
    and equal ticks are a verified zero.
    """
    if last_tick == now_tick:
        return 0
    if last_tick < now_tick:
        elapsed = now_tick - last_tick
    else:
        elapsed = _TICK_MODULUS - (last_tick - now_tick)
    if elapsed >= _TICK_MODULUS // 2:
        return None
    return elapsed


def query_console_input_age(
    *,
    platform: str | None = None,
    read_sessions: Callable[[], tuple[int, int]] | None = None,
    read_ticks: Callable[[], tuple[int, int]] | None = None,
) -> int | None:
    """Return the age of the last input in the active Windows console session.

    ``0`` is a verified measurement. ``None`` means the session or the
    measurement could not be verified. The console is checked again after
    the input timestamp is read. Callers receive elapsed time only.
    """
    if (sys.platform if platform is None else platform) != "win32":
        return None
    sessions = read_sessions or _read_windows_console_sessions
    ticks = read_ticks or _read_windows_input_ticks
    try:
        first_console, first_process = sessions()
    except (OSError, OverflowError, TypeError, ValueError):
        logger.debug("console session unavailable")
        return None
    if not _sessions_verified(first_console, first_process):
        return None
    try:
        last_tick, now_tick = ticks()
    except (OSError, OverflowError, TypeError, ValueError):
        logger.debug("console input age unavailable")
        return None
    try:
        console_session, process_session = sessions()
    except (OSError, OverflowError, TypeError, ValueError):
        logger.debug("console session unavailable")
        return None
    if console_session != first_console or not _sessions_verified(console_session, process_session):
        return None
    if not _dword(last_tick) or not _dword(now_tick):
        return None
    return _elapsed_ms(last_tick, now_tick)


def _read_windows_console_sessions() -> tuple[int, int]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    console_session = ctypes.WINFUNCTYPE(wintypes.DWORD)(
        ("WTSGetActiveConsoleSessionId", kernel32)
    )()
    process_session = wintypes.DWORD()
    in_session = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    )(("ProcessIdToSessionId", kernel32))
    pid = ctypes.WINFUNCTYPE(wintypes.DWORD)(("GetCurrentProcessId", kernel32))()
    if not in_session(pid, ctypes.byref(process_session)):
        raise OSError(ctypes.get_last_error() or 0, "ProcessIdToSessionId failed")
    return int(console_session), int(process_session.value)


def _read_windows_input_ticks() -> tuple[int, int]:
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = (("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD))

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.POINTER(LASTINPUTINFO))(
        ("GetLastInputInfo", user32)
    )(ctypes.byref(info)):
        raise OSError(ctypes.get_last_error() or 0, "GetLastInputInfo failed")
    now_tick = ctypes.WINFUNCTYPE(wintypes.DWORD)(("GetTickCount", kernel32))()
    return int(info.dwTime), int(now_tick)


def _console_input_age_ms(input_query: Callable[[], int | None]) -> int | None:
    try:
        age = input_query()
    except (OSError, OverflowError, TypeError, ValueError):
        logger.debug("console input age unavailable")
        return None
    if isinstance(age, int) and not isinstance(age, bool) and 0 <= age <= 0xFFFFFFFF:
        return age
    return None


def scan_hardware(
    *,
    gpu_query: Callable[[], tuple[GPUStats, ...]] = query_gpus,
    cpu_query: Callable[[], CPUStats] = query_cpu,
    input_query: Callable[[], int | None] = query_console_input_age,
    clock: Callable[[], float] = time.time,
) -> ComputeSnapshot:
    """Collect one local hardware snapshot."""
    return ComputeSnapshot(
        timestamp=clock(),
        gpus=gpu_query(),
        cpu=cpu_query(),
        console_input_age_ms=_console_input_age_ms(input_query),
    )
