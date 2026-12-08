"""Read-only workload headroom forecast. Nothing here prepares or starts work."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from local_model_router.helpers.tier_observation import (
    CPU_MAX_PCT,
    FOREGROUND_YIELD_MS,
    GPU_MAX_PCT,
    RAM_RESERVE_MB,
    STALE_AFTER_S,
    VRAM_RESERVE_MB,
    Reservation,
    ResourceReading,
)

# ponytail: in-process window only. Upgrade path: telemetry sqlite once a
# verified event source is wired. No task text, titles, or input events.
_WINDOW = 8
_MAX_PHASES = 4
_MIN_RUNS = 3
_STATS_FRESH_S = 86_400.0
_APPROVED = frozenset({"studio", "game", "hermes"})
_EVIDENCE = frozenset({"intent", "phase"})
_PREPARE_STEP = "stage_scoped_inputs"
_KEYS = ("cpu_pct", "ram_mb", "gpu_pct", "vram_mb")
# Fields BackendManager.slot_operation_snapshot actually returns.
SLOT_SNAPSHOT_FIELDS = (
    "phase",
    "started_at",
    "active_requests",
    "epoch",
    "manual_stop",
    "lease_reason",
    "restart_suppressed",
    "duration_ms",
)
# Absent from that snapshot. Required before a Studio phase can be learned.
MISSING_STUDIO_PHASE_FIELDS = (
    "studio_phase",
    "advance_notice_s",
    "completed_at",
    "cpu_pct",
    "ram_mb",
    "gpu_pct",
    "vram_mb",
)


@dataclass(frozen=True)
class WorkloadSignal:
    """A verified class and phase. Unapproved classes stay unknown.

    ``started`` is false while the phase is only announced. When it is true,
    ``measured_*`` is the demand already visible in the current reading.
    """

    workload_class: str
    phase: str
    observed_at: float
    evidence: str
    advance_notice_s: float | None = None
    started: bool = False
    measured_cpu_pct: float | None = None
    measured_ram_mb: int | None = None
    measured_gpu_pct: float | None = None
    measured_vram_mb: int | None = None


@dataclass(frozen=True)
class WorkloadSample:
    """Aggregate inputs for one completed phase. Demand totals only."""

    workload_class: str
    phase: str
    observed_at: float
    cpu_pct: float
    ram_mb: int
    gpu_pct: float
    vram_mb: int


class WorkloadStats:
    """Bounded demand history by approved class and phase."""

    def __init__(self) -> None:
        self._runs: dict[tuple[str, str], deque[tuple[float, int, float, int, float]]] = {}

    def record(self, sample: WorkloadSample) -> bool:
        cls = _class_name(sample.workload_class)
        phase = _phase_name(sample.phase)
        point = _sample_point(sample)
        if cls is None or phase is None or point is None:
            return False
        key = (cls, phase)
        bucket = self._runs.get(key)
        if bucket is None:
            if sum(1 for name, _phase in self._runs if name == cls) >= _MAX_PHASES:
                return False
            bucket = deque(maxlen=_WINDOW)
            self._runs[key] = bucket
        if any(existing[4] == point[4] for existing in bucket):
            return False
        bucket.append(point)
        return True

    def export_state(self) -> dict[str, Any]:
        return {
            "runs": [
                {
                    "workload_class": cls,
                    "phase": phase,
                    "samples": [list(point) for point in bucket],
                }
                for (cls, phase), bucket in self._runs.items()
            ]
        }

    def load_state(self, state: object) -> None:
        self._runs.clear()
        if not isinstance(state, Mapping):
            return
        runs = state.get("runs")
        if not isinstance(runs, list):
            return
        for item in runs:
            if not isinstance(item, Mapping):
                continue
            sample_rows = item.get("samples")
            if not isinstance(sample_rows, list):
                continue
            for row in sample_rows[-_WINDOW:]:
                if not isinstance(row, (list, tuple)) or len(row) != 5:
                    continue
                self.record(
                    WorkloadSample(
                        workload_class=str(item.get("workload_class") or ""),
                        phase=str(item.get("phase") or ""),
                        cpu_pct=row[0],
                        ram_mb=row[1],
                        gpu_pct=row[2],
                        vram_mb=row[3],
                        observed_at=row[4],
                    )
                )

    def phase_summary(self, cls: str, phase: str, now: float) -> dict[str, Any] | None:
        bucket = self._runs.get((cls, phase))
        if not bucket:
            return None
        latest = max(row[4] for row in bucket)
        recent: list[tuple[float, int, float, int, float]] = []
        seen: set[float] = set()
        for row in bucket:
            age = now - row[4]
            if row[4] in seen or not 0 <= age <= _STATS_FRESH_S:
                continue
            seen.add(row[4])
            recent.append(row)
        if not recent:
            return {"runs": 0, "typical": None, "peak": None, "age_s": now - latest}
        count = len(recent)
        typical = tuple(sum(row[index] for row in recent) / count for index in range(4))
        peak = tuple(max(row[index] for row in recent) for index in range(4))
        newest = max(row[4] for row in recent)
        return {"runs": count, "typical": typical, "peak": peak, "age_s": now - newest}


def read_workload_signal(source: Any) -> WorkloadSignal | None:
    """Call a read-only signal source. No source, or any failure, is unknown."""
    if not callable(source):
        return None
    try:
        value = source()
    except Exception:
        return None
    if isinstance(value, WorkloadSignal):
        return value
    return None


def forecast_headroom(
    reading: ResourceReading,
    *,
    signal: WorkloadSignal | None,
    stats: WorkloadStats | None,
    reservations: Sequence[Reservation] = (),
    now: float,
) -> dict[str, Any]:
    """Estimate a headroom range and name a preparation step. Do not run it.

    Active load is the current reading. A reservation is counted there, not
    again. An announced phase adds its historical demand. A phase already
    running adds only the increase over its measured contribution.
    """
    if signal is None:
        return _forecast("forecast_unknown")
    if not _current(reading, now):
        return _forecast("stale_reading")
    baseline = _measured(reading)
    if baseline is None:
        return _forecast("reading_unavailable")
    if not _signal_fresh(signal, now):
        return _forecast("signal_expired", basis="measured_capacity", baseline=baseline)
    cls = _class_name(signal.workload_class)
    phase = _phase_name(signal.phase)
    evidence = signal.evidence if signal.evidence in _EVIDENCE else None
    if cls is None or phase is None or evidence is None:
        return _forecast("class_unknown", basis="measured_capacity", baseline=baseline)
    identity = {"workload_class": cls, "phase": phase, "evidence": evidence}
    age = reading.console_input_age_ms
    if age is None:
        return _forecast("input_unknown", basis="measured_capacity", baseline=baseline, **identity)
    if age <= FOREGROUND_YIELD_MS:
        return _forecast("foreground_input", basis="measured_capacity", baseline=baseline, **identity)
    if any(item.managed and item.name for item in reservations):
        return _forecast(
            "reservation_priority",
            basis="measured_capacity",
            baseline=baseline,
            **identity,
        )
    summary = (stats or WorkloadStats()).phase_summary(cls, phase, now)
    if summary is None:
        return _forecast("stats_unknown", basis="measured_capacity", baseline=baseline, **identity)
    if summary["runs"] < 1 or summary["age_s"] < 0 or summary["age_s"] > _STATS_FRESH_S:
        return _forecast(
            "stats_stale",
            basis="measured_capacity",
            baseline=baseline,
            runs=summary["runs"],
            forecast_age_s=summary["age_s"],
            **identity,
        )
    if summary["runs"] < _MIN_RUNS:
        return _forecast(
            "stats_unconfirmed",
            basis="measured_capacity",
            baseline=baseline,
            runs=summary["runs"],
            forecast_age_s=summary["age_s"],
            **identity,
        )
    typical, peak = summary["typical"], summary["peak"]
    accounting = "additional_demand"
    if signal.started:
        measured = _measured_demand(signal)
        if measured is None:
            return _forecast(
                "attribution_unknown",
                basis="measured_capacity",
                baseline=baseline,
                runs=summary["runs"],
                forecast_age_s=summary["age_s"],
                **identity,
            )
        typical = tuple(max(0.0, float(item) - measured[index]) for index, item in enumerate(typical))
        peak = tuple(max(0.0, float(item) - measured[index]) for index, item in enumerate(peak))
        accounting = "measured_increase"
    headroom = _range(baseline, typical, peak)
    useful = _useful(baseline, headroom)
    return _forecast(
        "headroom_drop" if useful else "capacity_holds",
        action="prepare" if useful else "hold",
        step=_PREPARE_STEP if useful else None,
        basis="phase_history",
        accounting=accounting,
        baseline=baseline,
        headroom=headroom,
        runs=summary["runs"],
        forecast_age_s=summary["age_s"],
        lead_s=_lead(signal.advance_notice_s),
        **identity,
    )


def compare_forecast(
    forecast: Mapping[str, Any],
    actual: ResourceReading,
    *,
    forecast_at: float,
) -> dict[str, Any]:
    """Compare a forecast with a later reading and with the unchanged baseline.

    ``lead_s`` and ``announced_notice_s`` are the notice supplied with the
    signal. ``observed_lead_s`` is the time from the forecast to the outcome.
    An outcome at or before ``forecast_at`` is rejected. Usable preparation
    lead reaches only the first verified resource-pressure event, and only
    when this forecast names a preparation step and that event is inside the
    forecast range.
    """
    announced = forecast.get("lead_s")
    rejected = _outcome_rejected(actual, forecast_at)
    report: dict[str, Any] = {
        "comparable": False,
        "overly_optimistic": False,
        "optimistic_resources": [],
        "lead_s": announced,
        "announced_notice_s": announced,
        "observed_lead_s": None,
        "usable_lead_s": None,
        "false_preparation_alerts": 0,
        "confirmed_pressure_events": 0,
        "closer_than_baseline": [],
        "reason": "outcome_not_after_forecast" if rejected else "not_comparable",
    }
    if rejected:
        return report
    observed_lead = float(actual.observed_at) - float(forecast_at)
    report["observed_lead_s"] = observed_lead
    headroom = forecast.get("headroom")
    measured = _measured(actual)
    baseline = forecast.get("baseline")
    if not isinstance(headroom, Mapping) or measured is None or not isinstance(baseline, Mapping):
        return report
    optimistic = [
        key
        for key in _KEYS
        if isinstance(headroom.get(key), Mapping) and headroom[key].get("low") > measured[key]
    ]
    closer = [
        key
        for key in _KEYS
        if _closer(headroom.get(key), baseline.get(key), measured[key])
    ]
    proposed = forecast.get("action") == "prepare" and bool(forecast.get("step"))
    pressured = proposed and _shows_pressure(measured, _claimed_keys(forecast))
    report.update(
        comparable=True,
        overly_optimistic=bool(optimistic),
        optimistic_resources=optimistic,
        usable_lead_s=(
            observed_lead if proposed and pressured and not optimistic and 0 < observed_lead <= _STATS_FRESH_S else None
        ),
        false_preparation_alerts=1 if proposed and not pressured and observed_lead <= _STATS_FRESH_S else 0,
        confirmed_pressure_events=1 if pressured else 0,
        closer_than_baseline=closer,
        reason="compared",
    )
    return report


def score_preparation_lead(
    forecast: Mapping[str, Any],
    outcomes: Sequence[tuple[str, str, ResourceReading]],
    *,
    forecast_at: float,
) -> dict[str, Any]:
    """Score lead inside one workload until the first verified pressure event.

    A later reading that keeps the threatened resource above its floor is a
    false preparation alert. Usable lead is the delay to the first confirmed
    pressure event in the forecast window, and only when the range still
    covers that event.
    """
    workload = forecast.get("workload_class")
    phase = forecast.get("phase")
    proposed = forecast.get("action") == "prepare" and bool(forecast.get("step"))
    claimed = _claimed_keys(forecast)
    headroom = forecast.get("headroom") if isinstance(forecast.get("headroom"), Mapping) else {}
    rows: list[tuple[float, ResourceReading]] = []
    for cls, item_phase, reading in outcomes:
        if cls != workload or item_phase != phase:
            continue
        observed = reading.observed_at
        if isinstance(observed, bool) or not isinstance(observed, (int, float)):
            continue
        delay = float(observed) - float(forecast_at)
        if delay <= 0 or delay > _STATS_FRESH_S:
            continue
        rows.append((delay, reading))
    rows.sort(key=lambda item: item[0])
    false_alerts = 0
    confirmed = 0
    first_delay: float | None = None
    first_optimistic = False
    for delay, reading in rows:
        measured = _measured(reading)
        if measured is None:
            continue
        if proposed and _shows_pressure(measured, claimed):
            confirmed += 1
            if first_delay is None:
                first_delay = delay
                first_optimistic = any(
                    isinstance(headroom.get(key), Mapping)
                    and isinstance(headroom[key].get("low"), (int, float))
                    and not isinstance(headroom[key].get("low"), bool)
                    and headroom[key]["low"] > measured[key]
                    for key in claimed
                )
        elif proposed:
            false_alerts += 1
    return {
        "usable_lead_s": first_delay if proposed and first_delay is not None and not first_optimistic else None,
        "false_preparation_alerts": false_alerts,
        "confirmed_pressure_events": confirmed,
        "observed_lead_s": first_delay,
    }


def studio_events_from_slot_snapshot(
    snapshot: Mapping[str, Any] | None,
) -> tuple[WorkloadSignal | None, WorkloadSample | None]:
    """Return no Studio intent and no completion.

    ``slot_operation_snapshot`` records a GPU hold. Its ``phase`` is the slot
    operation, and it has none of ``MISSING_STUDIO_PHASE_FIELDS``.
    """
    del snapshot
    return (None, None)


def _forecast(reason: str, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "action": "hold",
        "step": None,
        "reason": reason,
        "mode": "observe",
        "workload_class": None,
        "phase": None,
        "evidence": None,
        "runs": 0,
        "forecast_age_s": None,
        "basis": "none",
        "accounting": None,
        "headroom": None,
        "baseline": None,
        "lead_s": None,
    }
    body.update(fields)
    body["reason"] = reason
    return body


def _class_name(value: object) -> str | None:
    if value in _APPROVED:
        return str(value)
    return None


def _phase_name(value: object) -> str | None:
    if isinstance(value, str) and value.isidentifier() and len(value) <= 32:
        return value
    return None


def _sample_point(sample: WorkloadSample) -> tuple[float, int, float, int, float] | None:
    cpu = _percent(sample.cpu_pct)
    gpu = _percent(sample.gpu_pct)
    ram = _megabytes(sample.ram_mb)
    vram = _megabytes(sample.vram_mb)
    at = sample.observed_at
    if cpu is None or gpu is None or ram is None or vram is None:
        return None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    return (cpu, ram, gpu, vram, float(at))


def _percent(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or value > 100:
        return None
    return float(value)


def _megabytes(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return int(value)


def _measured(reading: ResourceReading) -> dict[str, float] | None:
    cpu = _percent(reading.cpu_utilization_pct)
    gpu = _percent(reading.gpu_utilization_pct)
    ram = _megabytes(reading.ram_available_mb)
    vram = _megabytes(reading.gpu_free_mb)
    if cpu is None or gpu is None or ram is None or vram is None:
        return None
    return {
        "cpu_pct": 100.0 - cpu,
        "ram_mb": float(ram),
        "gpu_pct": 100.0 - gpu,
        "vram_mb": float(vram),
    }


def _signal_fresh(signal: WorkloadSignal, now: float) -> bool:
    observed = signal.observed_at
    if isinstance(observed, bool) or not isinstance(observed, (int, float)):
        return False
    age = now - float(observed)
    return 0 <= age <= STALE_AFTER_S


def _measured_demand(signal: WorkloadSignal) -> tuple[float, float, float, float] | None:
    cpu = _percent(signal.measured_cpu_pct)
    gpu = _percent(signal.measured_gpu_pct)
    ram = _megabytes(signal.measured_ram_mb)
    vram = _megabytes(signal.measured_vram_mb)
    if cpu is None or gpu is None or ram is None or vram is None:
        return None
    return (cpu, float(ram), gpu, float(vram))


def _current(reading: ResourceReading, now: float) -> bool:
    if reading.observed_at is None:
        return False
    age = now - reading.observed_at
    return 0 <= age <= STALE_AFTER_S


def _lead(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def _remain(current: float, demand: float) -> float:
    return max(0.0, current - demand)


def _range(baseline: Mapping[str, float], typical: tuple, peak: tuple) -> dict[str, dict[str, float]]:
    bands: dict[str, dict[str, float]] = {}
    for index, key in enumerate(_KEYS):
        low = _remain(baseline[key], float(peak[index]))
        high = _remain(baseline[key], float(typical[index]))
        if key.endswith("_mb"):
            bands[key] = {
                "low": float(int(round(min(low, high)))),
                "high": float(int(round(max(low, high)))),
            }
        else:
            bands[key] = {"low": round(min(low, high), 1), "high": round(max(low, high), 1)}
    return bands


def _outcome_rejected(actual: ResourceReading, forecast_at: float) -> bool:
    observed = actual.observed_at
    if isinstance(observed, bool) or not isinstance(observed, (int, float)):
        return True
    return float(observed) <= float(forecast_at)


def _closer(band: object, baseline: object, actual: float) -> bool:
    if not isinstance(band, Mapping) or isinstance(baseline, bool) or not isinstance(baseline, (int, float)):
        return False
    low = band.get("low")
    high = band.get("high")
    if isinstance(low, bool) or isinstance(high, bool):
        return False
    if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
        return False
    if low <= actual <= high:
        forecast_error = 0.0
    elif actual < low:
        forecast_error = float(low) - actual
    else:
        forecast_error = actual - float(high)
    return forecast_error < abs(float(baseline) - actual)


def _floors() -> dict[str, float]:
    return {
        "cpu_pct": 100.0 - CPU_MAX_PCT,
        "ram_mb": float(RAM_RESERVE_MB),
        "gpu_pct": 100.0 - GPU_MAX_PCT,
        "vram_mb": float(VRAM_RESERVE_MB),
    }


def _claimed_keys(forecast: Mapping[str, Any]) -> list[str]:
    baseline = forecast.get("baseline")
    headroom = forecast.get("headroom")
    if not isinstance(baseline, Mapping) or not isinstance(headroom, Mapping):
        return []
    claimed: list[str] = []
    for key, floor in _floors().items():
        band = headroom.get(key)
        base = baseline.get(key)
        if not isinstance(band, Mapping) or isinstance(base, bool) or not isinstance(base, (int, float)):
            continue
        low = band.get("low")
        if isinstance(low, bool) or not isinstance(low, (int, float)):
            continue
        if base >= floor and low < floor:
            claimed.append(key)
    return claimed


def _shows_pressure(measured: Mapping[str, float], claimed: Sequence[str]) -> bool:
    floors = _floors()
    return any(measured[key] < floors[key] for key in claimed)


def _useful(baseline: Mapping[str, float], headroom: Mapping[str, Mapping[str, float]]) -> bool:
    floors = {
        "cpu_pct": 100.0 - CPU_MAX_PCT,
        "ram_mb": float(RAM_RESERVE_MB),
        "gpu_pct": 100.0 - GPU_MAX_PCT,
        "vram_mb": float(VRAM_RESERVE_MB),
    }
    return any(
        baseline[key] >= floor and headroom[key]["low"] < floor for key, floor in floors.items()
    )
