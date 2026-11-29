"""Replay tests for read-only tier proposals."""
from __future__ import annotations

from local_model_router.helpers.tier_observation import (
    ReadyDemand,
    Reservation,
    ResourceReading,
    propose_tier_change,
    record_tier_sample,
)

NOW = 1_000_000.0
STRONG = ReadyDemand(ready_steps=1, needs_strong=True)


def _reading(age, at, *, gpu=10.0, cpu=10.0, ram=16_384, free=12_288):
    return ResourceReading(
        observed_at=at,
        cpu_utilization_pct=cpu,
        ram_available_mb=ram,
        gpu_utilization_pct=gpu,
        gpu_free_mb=free,
        console_input_age_ms=age,
    )


def _window(age, gpu_values=(10.0, 10.0, 10.0)):
    return tuple(_reading(age, NOW - 10 + index, gpu=gpu) for index, gpu in enumerate(gpu_values))


def test_foreground_return_yields_immediately_and_keeps_a_verified_zero():
    proposal = propose_tier_change(
        (_reading(0, NOW),),
        now=NOW,
        current_tier="hot_strong",
        demand=STRONG,
    )

    assert proposal.to_dict() == {
        "action": "yield",
        "from_tier": "hot_strong",
        "to_tier": "warm_weak",
        "reason": "foreground_input",
        "mode": "observe",
    }
    at_budget = propose_tier_change(
        (_reading(5_000, NOW),),
        now=NOW,
        current_tier="hot_strong",
        demand=STRONG,
    )
    assert at_budget.reason == "foreground_input"
    already_weak = propose_tier_change(
        (_reading(0, NOW),),
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )
    assert already_weak.action == "hold"
    assert already_weak.reason == "foreground_input"


def test_late_older_sample_does_not_displace_newer_foreground_or_promote():
    arrivals = (
        _reading(120_000, 95),
        _reading(0, 105),
        _reading(120_000, 100),
    )
    strong = propose_tier_change(arrivals, now=105, current_tier="hot_strong", demand=STRONG)
    weak = propose_tier_change(arrivals, now=105, current_tier="warm_weak", demand=STRONG)
    samples: list[ResourceReading] = []
    for at in (105, 104, 103, 100):
        record_tier_sample(samples, _reading(0 if at == 105 else 120_000, at), limit=3)

    assert strong.action == "yield"
    assert strong.reason == "foreground_input"
    assert weak.action == "hold"
    assert weak.reason == "foreground_input"
    assert [item.observed_at for item in samples] == [103, 104, 105]


def test_repeated_snapshot_does_not_satisfy_three_distinct_samples():
    sample = _reading(120_000, NOW)
    proposal = propose_tier_change(
        (sample, sample, sample),
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )

    assert proposal.action == "hold"
    assert proposal.reason == "samples_unconfirmed"


def test_idle_recovery_proposes_strong_only_after_dwell_and_stable_reserves():
    ready = propose_tier_change(
        _window(60_000),
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )
    too_soon = propose_tier_change(
        _window(59_999),
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )

    assert ready.action == "promote"
    assert ready.to_tier == "hot_strong"
    assert ready.reason == "idle_ready"
    assert too_soon.action == "hold"
    assert too_soon.reason == "promotion_dwell"


def test_studio_reservation_is_distinct_from_ordinary_gpu_load():
    idle = _window(120_000)
    reserved = propose_tier_change(
        idle,
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
        reservations=(Reservation("studio_lease"),),
    )
    occupied = propose_tier_change(
        _window(120_000, (90.0, 90.0, 90.0)),
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )
    yielding = propose_tier_change(
        idle,
        now=NOW,
        current_tier="hot_strong",
        demand=STRONG,
        reservations=(Reservation("studio_lease"),),
    )

    assert reserved.action == "hold"
    assert reserved.reason == "studio_reservation"
    assert occupied.reason == "gpu_contention"
    assert yielding.action == "yield"
    assert yielding.reason == "studio_reservation"
    assert yielding.to_tier == "warm_weak"


def test_fluctuating_load_does_not_propose_promotion():
    proposal = propose_tier_change(
        _window(120_000, (10.0, 95.0, 12.0)),
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )

    assert proposal.action == "hold"
    assert proposal.reason == "load_fluctuation"
    assert proposal.to_tier == "warm_weak"


def test_missing_and_stale_readings_are_conservative():
    missing_input = propose_tier_change(
        (_reading(None, NOW),),
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )
    missing_while_strong = propose_tier_change(
        (_reading(None, NOW),),
        now=NOW,
        current_tier="hot_strong",
        demand=STRONG,
    )
    stale = propose_tier_change(
        _window(120_000),
        now=NOW + 30,
        current_tier="warm_weak",
        demand=STRONG,
    )
    stale_while_strong = propose_tier_change(
        (_reading(120_000, NOW),),
        now=NOW + 30,
        current_tier="hot_strong",
        demand=STRONG,
    )
    no_gpu = propose_tier_change(
        (ResourceReading(NOW, 10.0, 16_384, None, None, 120_000),) * 3,
        now=NOW,
        current_tier="warm_weak",
        demand=STRONG,
    )
    unknown_demand = propose_tier_change(
        _window(120_000),
        now=NOW,
        current_tier="warm_weak",
        demand=None,
    )

    assert missing_input.action == "hold"
    assert missing_input.reason == "input_unknown"
    assert missing_while_strong.action == "yield"
    assert missing_while_strong.reason == "input_unknown"
    assert stale.action == "hold"
    assert stale.reason == "stale_reading"
    assert stale_while_strong.action == "yield"
    assert stale_while_strong.reason == "stale_reading"
    assert no_gpu.action == "hold"
    assert no_gpu.reason == "reading_unavailable"
    assert unknown_demand.action == "hold"
    assert unknown_demand.reason == "demand_unknown"
