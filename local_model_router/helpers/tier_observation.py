"""Read-only tier proposals. Nothing here loads, stops, or pins a model."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

# Observation assumption only. ADR 0009 sets the interactive promotion budget
# at about five seconds and does not define a foreground release threshold.
# Promotion waits longer so a brief pause does not propose a strong load.
# ponytail: these are observation thresholds only.
# Ceiling: constants below. Upgrade path: stage 3 pilot against live latency.
FOREGROUND_YIELD_MS = 5_000
PROMOTION_DWELL_MS = 60_000
STALE_AFTER_S = 15.0
MIN_STABLE_SAMPLES = 3
CPU_MAX_PCT = 60.0
GPU_MAX_PCT = 40.0
RAM_RESERVE_MB = 4_096
VRAM_RESERVE_MB = 4_096

_TIERS = {"warm_weak", "hot_strong"}


@dataclass(frozen=True)
class ResourceReading:
    observed_at: float | None
    cpu_utilization_pct: float | None
    ram_available_mb: int | None
    gpu_utilization_pct: float | None
    gpu_free_mb: int | None
    console_input_age_ms: int | None


@dataclass(frozen=True)
class ReadyDemand:
    """Eligible work waiting to run. Imperium does not own the task records."""

    ready_steps: int
    needs_strong: bool


@dataclass(frozen=True)
class Reservation:
    """A managed hold such as a Studio lease. Ordinary GPU load is not one."""

    name: str
    managed: bool = True


@dataclass(frozen=True)
class TierProposal:
    action: str
    from_tier: str
    to_tier: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "action": self.action,
            "from_tier": self.from_tier,
            "to_tier": self.to_tier,
            "reason": self.reason,
            "mode": "observe",
        }


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def reading_from_compute(compute: Mapping[str, Any]) -> ResourceReading:
    """Copy elapsed time and resource totals. Drop every other field."""
    cpu = compute.get("cpu") if isinstance(compute.get("cpu"), Mapping) else {}
    ram = compute.get("ram") if isinstance(compute.get("ram"), Mapping) else {}
    gpus = compute.get("gpus") if isinstance(compute.get("gpus"), list) else []
    utils: list[float] = []
    free: list[int] = []
    for gpu in gpus:
        if not isinstance(gpu, Mapping):
            continue
        util = _optional_float(gpu.get("utilization_pct"))
        mem = _optional_int(gpu.get("free_vram_mb"))
        if util is not None:
            utils.append(util)
        if mem is not None:
            free.append(mem)
    age = compute.get("console_input_age_ms")
    return ResourceReading(
        observed_at=_optional_float(compute.get("timestamp")),
        cpu_utilization_pct=_optional_float(cpu.get("utilization_pct")),
        ram_available_mb=_optional_int(ram.get("available_mb")),
        gpu_utilization_pct=max(utils) if utils else None,
        gpu_free_mb=min(free) if free else None,
        console_input_age_ms=age if type(age) is int and age >= 0 else None,
    )


def _published_compute_tiers(runtime_slots: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    for facts in runtime_slots.values():
        if not isinstance(facts, Mapping):
            continue
        tier = facts.get("compute_tier")
        if tier in _TIERS:
            found.append(str(tier))
    return found


def verified_compute_tier(runtime_slots: Mapping[str, Any]) -> str:
    """Use a published warm_weak or hot_strong fact. Mixed or absent is unknown."""
    unique = set(_published_compute_tiers(runtime_slots))
    if len(unique) == 1:
        return next(iter(unique))
    return "unknown"


def compute_tier_source(runtime_slots: Mapping[str, Any]) -> str:
    """Where a verified tier would come from. Absent and mixed stay unlabeled."""
    found = _published_compute_tiers(runtime_slots)
    if not found:
        return "absent"
    if len(set(found)) == 1:
        return "runtime_slot"
    return "mixed"


def observation_sources(
    *,
    tier_source: str,
    demand_source: Any,
    manager: Any,
    signal_source: Any,
) -> dict[str, str]:
    """Name the live readers. A missing reader stays absent."""
    tier = tier_source if tier_source in {"absent", "runtime_slot", "mixed"} else "absent"
    reservation = getattr(manager, "slot_operation_snapshot", None)
    return {
        "compute_tier": tier,
        "ready_demand": "ready_demand_source" if callable(demand_source) else "absent",
        "studio_reservation": "slot_operation_snapshot" if callable(reservation) else "absent",
        "workload_signal": _signal_source_name(signal_source),
    }


def _signal_source_name(source: Any) -> str:
    if not callable(source):
        return "absent"
    name = getattr(source, "source_name", None)
    if name == "studio_lifecycle":
        return "studio_lifecycle"
    return "workload_signal_source"


def read_ready_demand(source: Any) -> ReadyDemand | None:
    """Call a read-only demand source. No source, or any failure, is unknown."""
    if not callable(source):
        return None
    try:
        value = source()
    except Exception:
        return None
    if isinstance(value, ReadyDemand):
        return value
    return None


def record_tier_sample(
    samples: list[ResourceReading],
    reading: ResourceReading,
    *,
    limit: int = 8,
) -> None:
    """Keep one entry per hardware timestamp, ordered by measurement time.

    A repeated cache hit does not count. An older sample that arrives late
    does not evict a newer measurement.
    """
    if reading.observed_at is None:
        return
    if any(item.observed_at == reading.observed_at for item in samples):
        return
    samples.append(reading)
    samples.sort(key=lambda item: item.observed_at or 0.0)
    if len(samples) > limit:
        del samples[:-limit]


def reservations_from_manager(manager: Any, slot_ids: Sequence[str]) -> tuple[Reservation, ...]:
    """Read existing lease reasons. Never starts or stops a slot."""
    snapshot = getattr(manager, "slot_operation_snapshot", None)
    if snapshot is None:
        return ()
    found: list[Reservation] = []
    for slot_id in slot_ids:
        try:
            reason = snapshot(slot_id).get("lease_reason")
        except Exception:
            continue
        if isinstance(reason, str) and reason.strip():
            found.append(Reservation(reason.strip()))
    return tuple(found)


def _by_measurement_time(readings: Sequence[ResourceReading]) -> list[ResourceReading]:
    if readings and readings[-1].observed_at is None:
        return list(readings)
    return sorted(
        (reading for reading in readings if reading.observed_at is not None),
        key=lambda reading: reading.observed_at or 0.0,
    )


def _tier(value: str) -> str:
    return value if value in _TIERS else "unknown"


def _fresh(reading: ResourceReading, now: float) -> bool:
    if reading.observed_at is None:
        return False
    age_s = now - reading.observed_at
    return 0 <= age_s <= STALE_AFTER_S


def _proposal(action: str, current: str, target: str, reason: str) -> TierProposal:
    return TierProposal(action=action, from_tier=current, to_tier=target, reason=reason)


def _yield_or_hold(current: str, reason: str) -> TierProposal:
    if current == "hot_strong":
        return _proposal("yield", current, "warm_weak", reason)
    return _proposal("hold", current, current, reason)


def _reserve_problem(reading: ResourceReading) -> str | None:
    if (
        reading.cpu_utilization_pct is None
        or reading.ram_available_mb is None
        or reading.gpu_utilization_pct is None
        or reading.gpu_free_mb is None
    ):
        return "reading_unavailable"
    if reading.gpu_free_mb < VRAM_RESERVE_MB:
        return "vram_reserve"
    if reading.gpu_utilization_pct > GPU_MAX_PCT:
        return "gpu_contention"
    if reading.ram_available_mb < RAM_RESERVE_MB:
        return "ram_reserve"
    if reading.cpu_utilization_pct > CPU_MAX_PCT:
        return "cpu_contention"
    return None


def _reservation_reason(reservations: Sequence[Reservation]) -> str | None:
    managed = [item for item in reservations if item.managed and item.name]
    if any(item.name == "studio_lease" for item in managed):
        return "studio_reservation"
    if managed:
        return "managed_reservation"
    return None


def propose_tier_change(
    readings: Sequence[ResourceReading],
    *,
    now: float,
    current_tier: str,
    demand: ReadyDemand | None,
    reservations: Sequence[Reservation] = (),
) -> TierProposal:
    """Propose one tier change and the reason. The caller does not apply it.

    The newest sample is the latest measurement time. Arrival order does not
    decide it. A failed probe with no timestamp stays last and wins.
    Missing or stale samples never propose a promotion.
    """
    current = _tier(current_tier)
    ordered = _by_measurement_time(readings)
    if not ordered:
        return _yield_or_hold(current, "reading_unavailable")
    newest = ordered[-1]
    if not _fresh(newest, now):
        return _yield_or_hold(current, "stale_reading")
    age = newest.console_input_age_ms
    if age is None:
        return _yield_or_hold(current, "input_unknown")
    if age <= FOREGROUND_YIELD_MS:
        return _yield_or_hold(current, "foreground_input")
    reserved = _reservation_reason(reservations)
    if reserved is not None:
        return _yield_or_hold(current, reserved)
    if demand is None:
        return _proposal("hold", current, current, "demand_unknown")
    if demand.ready_steps < 1:
        return _proposal("hold", current, current, "no_ready_demand")
    if not demand.needs_strong:
        return _proposal("hold", current, current, "demand_fits_weak")
    distinct: list[ResourceReading] = []
    seen: set[float] = set()
    for reading in ordered:
        if not _fresh(reading, now) or reading.observed_at is None or reading.observed_at in seen:
            continue
        seen.add(reading.observed_at)
        distinct.append(reading)
    problems = [_reserve_problem(reading) for reading in distinct]
    if any(problem == "reading_unavailable" for problem in problems):
        return _yield_or_hold(current, "reading_unavailable")
    breached = [problem for problem in problems if problem is not None]
    if breached and len(breached) < len(problems):
        return _proposal("hold", current, current, "load_fluctuation")
    if breached:
        return _proposal("hold", current, current, breached[-1])
    if len(distinct) < MIN_STABLE_SAMPLES:
        return _proposal("hold", current, current, "samples_unconfirmed")
    if age < PROMOTION_DWELL_MS:
        return _proposal("hold", current, current, "promotion_dwell")
    if current == "hot_strong":
        return _proposal("hold", current, current, "already_strong")
    if current != "warm_weak":
        return _proposal("hold", current, current, "tier_unknown")
    return _proposal("promote", current, "hot_strong", "idle_ready")


def proposal_for_status(
    compute: Mapping[str, Any],
    *,
    now: float,
    samples: list[ResourceReading],
    current_tier: str,
    demand: ReadyDemand | None,
    reservations: Sequence[Reservation] = (),
) -> dict[str, str]:
    """Record a new hardware timestamp and propose from the distinct window."""
    newest = reading_from_compute(compute)
    record_tier_sample(samples, newest)
    window = list(samples)
    if newest.observed_at is None:
        window = [*window, newest]
    return propose_tier_change(
        window,
        now=now,
        current_tier=current_tier,
        demand=demand,
        reservations=reservations,
    ).to_dict()
