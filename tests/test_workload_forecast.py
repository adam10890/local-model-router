"""Isolated replay for the read-only workload forecast."""
from __future__ import annotations

from local_model_router.helpers.tier_observation import Reservation, ResourceReading
from local_model_router.helpers.studio_lifecycle import StudioLifecycle, follow_renderer_lifecycle
from local_model_router.helpers.workload_forecast import (
    MISSING_STUDIO_PHASE_FIELDS,
    SLOT_SNAPSHOT_FIELDS,
    WorkloadSample,
    WorkloadSignal,
    WorkloadStats,
    compare_forecast,
    forecast_headroom,
    score_preparation_lead,
    studio_events_from_slot_snapshot,
)

NOW = 1_000_000.0


def _reading(**overrides) -> ResourceReading:
    values = {
        "observed_at": NOW,
        "cpu_utilization_pct": 10.0,
        "ram_available_mb": 20_000,
        "gpu_utilization_pct": 10.0,
        "gpu_free_mb": 20_000,
        "console_input_age_ms": 120_000,
    }
    values.update(overrides)
    return ResourceReading(**values)


def _sample(cls: str, phase: str, at: float, cpu: float, ram: int, gpu: float, vram: int) -> WorkloadSample:
    return WorkloadSample(cls, phase, at, cpu, ram, gpu, vram)


def _stats(rows: tuple[WorkloadSample, ...]) -> WorkloadStats:
    stats = WorkloadStats()
    for row in rows:
        assert stats.record(row)
    return stats


def _signal(cls: str, phase: str, evidence: str, notice: float | None) -> WorkloadSignal:
    return WorkloadSignal(cls, phase, NOW, evidence, notice)


def _replay(stats, signal, actual, **overrides):
    current = _reading(**overrides)
    forecast = forecast_headroom(current, signal=signal, stats=stats, now=NOW)
    return forecast, compare_forecast(forecast, actual, forecast_at=NOW)


def test_studio_intent_forecast_is_optimistic_on_vram_and_names_a_step():
    stats = _stats(
        tuple(
            _sample("studio", "startup", NOW - offset, 20, 4_000, 70, vram)
            for offset, vram in ((30, 12_000), (20, 15_000), (10, 18_000))
        )
    )
    forecast, comparison = _replay(
        stats,
        _signal("studio", "startup", "intent", 15),
        _reading(
            observed_at=NOW + 10,
            cpu_utilization_pct=30,
            ram_available_mb=16_000,
            gpu_utilization_pct=80,
            gpu_free_mb=1_000,
        ),
    )

    assert forecast["action"] == "prepare"
    assert forecast["step"] == "stage_scoped_inputs"
    assert forecast["reason"] == "headroom_drop"
    assert forecast["mode"] == "observe"
    assert forecast["evidence"] == "intent"
    assert forecast["basis"] == "phase_history"
    assert forecast["runs"] == 3
    assert forecast["forecast_age_s"] == 10
    assert forecast["baseline"]["vram_mb"] == 20_000
    assert forecast["headroom"]["vram_mb"] == {"low": 2_000.0, "high": 5_000.0}
    assert comparison["comparable"] is True
    assert comparison["overly_optimistic"] is True
    assert comparison["optimistic_resources"] == ["vram_mb"]
    assert comparison["announced_notice_s"] == 15
    assert comparison["observed_lead_s"] == 10
    assert comparison["usable_lead_s"] is None
    assert "vram_mb" in comparison["closer_than_baseline"]


def test_game_launch_range_covers_the_later_reading():
    stats = _stats(
        tuple(_sample("game", "startup", NOW - offset, 5, 500, 5, 1_000) for offset in (30, 20, 10))
    )
    actual = _reading(
        observed_at=NOW + 5,
        cpu_utilization_pct=15,
        ram_available_mb=19_500,
        gpu_utilization_pct=15,
        gpu_free_mb=19_000,
    )
    forecast, comparison = _replay(stats, _signal("game", "startup", "phase", 8), actual)

    assert forecast["action"] == "hold"
    assert forecast["reason"] == "capacity_holds"
    assert forecast["step"] is None
    assert forecast["workload_class"] == "game"
    assert comparison["comparable"] is True
    assert comparison["overly_optimistic"] is False
    assert comparison["announced_notice_s"] == 8
    assert comparison["observed_lead_s"] == 5
    assert comparison["usable_lead_s"] is None


def test_long_hermes_job_reports_optimistic_ram_and_its_notice():
    stats = _stats(
        tuple(
            _sample("hermes", "steady", NOW - offset, 30, ram, 5, 1_000)
            for offset, ram in ((30, 12_000), (20, 14_000), (10, 16_000))
        )
    )
    forecast, comparison = _replay(
        stats,
        _signal("hermes", "steady", "phase", 120),
        _reading(
            observed_at=NOW + 40,
            cpu_utilization_pct=40,
            ram_available_mb=3_000,
            gpu_utilization_pct=15,
            gpu_free_mb=19_000,
        ),
    )

    assert forecast["action"] == "prepare"
    assert forecast["workload_class"] == "hermes"
    assert forecast["phase"] == "steady"
    assert forecast["headroom"]["ram_mb"]["low"] == 4_000
    assert comparison["optimistic_resources"] == ["ram_mb"]
    assert comparison["announced_notice_s"] == 120
    assert comparison["observed_lead_s"] == 40
    assert comparison["usable_lead_s"] is None


def test_missing_evidence_reservation_and_foreground_hold():
    stats = _stats(
        tuple(
            _sample("studio", "startup", NOW - offset, 20, 4_000, 70, 18_000)
            for offset in (30, 20, 10)
        )
    )
    signal = _signal("studio", "startup", "intent", 15)
    current = _reading()
    unknown = forecast_headroom(current, signal=_signal("unannounced", "startup", "phase", 15), stats=stats, now=NOW)
    reserved = forecast_headroom(
        current,
        signal=signal,
        stats=stats,
        reservations=(Reservation("studio_lease"),),
        now=NOW,
    )
    foreground = forecast_headroom(current, signal=signal, stats=stats, now=NOW, )
    absent = forecast_headroom(_reading(console_input_age_ms=0), signal=signal, stats=stats, now=NOW)
    no_source = forecast_headroom(current, signal=None, stats=stats, now=NOW)

    assert unknown["action"] == "hold"
    assert unknown["reason"] == "class_unknown"
    assert unknown["workload_class"] is None
    assert unknown["basis"] == "measured_capacity"
    assert unknown["headroom"] is None
    assert reserved["reason"] == "reservation_priority"
    assert reserved["step"] is None
    assert foreground["reason"] == "headroom_drop"
    assert absent["reason"] == "foreground_input"
    assert no_source["reason"] == "forecast_unknown"
    assert no_source["baseline"] is None


def test_stats_stay_bounded_and_reload_without_raw_events():
    stats = WorkloadStats()
    for index in range(9):
        assert stats.record(_sample("studio", "startup", NOW - 40 + index, 20, 4_000, 70, 1_000 + index))
    for phase in ("intent", "startup", "steady", "release"):
        assert stats.record(_sample("game", phase, NOW - 10, 5, 500, 5, 1_000))
    assert stats.record(_sample("game", "extra", NOW - 10, 5, 500, 5, 1_000)) is False
    assert stats.record(_sample("browser", "startup", NOW - 10, 5, 500, 5, 1_000)) is False
    assert stats.record(_sample("studio", "window title", NOW - 10, 5, 500, 5, 1_000)) is False

    exported = stats.export_state()
    studio = next(item for item in exported["runs"] if item["workload_class"] == "studio")
    restored = WorkloadStats()
    restored.load_state(exported)

    assert len(studio["samples"]) == 8
    assert studio["samples"][0][3] == 1_001
    assert "window title" not in str(exported)
    assert restored.phase_summary("studio", "startup", NOW)["runs"] == 8
    assert restored.phase_summary("game", "extra", NOW) is None


def _flat_history(vram: int = 15_000) -> WorkloadStats:
    return _stats(
        tuple(_sample("studio", "steady", NOW - offset, 20, 4_000, 30, vram) for offset in (30, 20, 10))
    )


def test_running_phase_adds_only_the_increase_over_measured_use():
    stats = _flat_history()
    running = WorkloadSignal(
        "studio",
        "steady",
        NOW,
        "phase",
        started=True,
        measured_cpu_pct=20,
        measured_ram_mb=4_000,
        measured_gpu_pct=30,
        measured_vram_mb=15_000,
    )
    current = _reading(
        cpu_utilization_pct=30,
        ram_available_mb=16_000,
        gpu_utilization_pct=40,
        gpu_free_mb=5_000,
    )
    in_progress = forecast_headroom(current, signal=running, stats=stats, now=NOW)
    announced = forecast_headroom(
        _reading(gpu_free_mb=20_000),
        signal=_signal("studio", "steady", "intent", 15),
        stats=stats,
        now=NOW,
    )
    unknown = forecast_headroom(
        current,
        signal=WorkloadSignal("studio", "steady", NOW, "phase", started=True),
        stats=stats,
        now=NOW,
    )

    assert in_progress["accounting"] == "measured_increase"
    assert in_progress["action"] == "hold"
    assert in_progress["reason"] == "capacity_holds"
    assert in_progress["baseline"]["vram_mb"] == 5_000
    assert in_progress["headroom"]["vram_mb"] == {"low": 5_000.0, "high": 5_000.0}
    assert announced["accounting"] == "additional_demand"
    assert announced["baseline"]["vram_mb"] == 20_000
    assert announced["headroom"]["vram_mb"]["low"] == 5_000
    rising = _stats(
        tuple(
            _sample("studio", "steady", NOW - offset, 20, 4_000, 30, vram)
            for offset, vram in ((30, 15_000), (20, 15_000), (10, 18_000))
        )
    )
    increase = forecast_headroom(current, signal=running, stats=rising, now=NOW)
    assert increase["accounting"] == "measured_increase"
    assert increase["headroom"]["vram_mb"] == {"low": 2_000.0, "high": 4_000.0}
    assert unknown["reason"] == "attribution_unknown"
    assert unknown["basis"] == "measured_capacity"
    assert unknown["headroom"] is None
    assert unknown["baseline"]["vram_mb"] == 5_000


def test_one_replayed_run_and_one_recent_run_do_not_confirm_history():
    stats = WorkloadStats()
    sample = _sample("studio", "startup", NOW - 10, 20, 4_000, 70, 18_000)
    assert stats.record(sample) is True
    assert stats.record(sample) is False
    assert stats.record(sample) is False
    replayed = forecast_headroom(_reading(), signal=_signal("studio", "startup", "intent", 15), stats=stats, now=NOW)
    mixed = WorkloadStats()
    assert mixed.record(_sample("studio", "startup", NOW - (3 * 86_400), 20, 4_000, 70, 12_000))
    assert mixed.record(_sample("studio", "startup", NOW - (2 * 86_400), 20, 4_000, 70, 15_000))
    assert mixed.record(_sample("studio", "startup", NOW - 10, 20, 4_000, 70, 18_000))
    one_recent = forecast_headroom(
        _reading(),
        signal=_signal("studio", "startup", "intent", 15),
        stats=mixed,
        now=NOW,
    )
    expired = forecast_headroom(
        _reading(),
        signal=WorkloadSignal("studio", "startup", NOW - 16, "intent", 15),
        stats=_flat_history(),
        now=NOW,
    )

    assert replayed["reason"] == "stats_unconfirmed"
    assert replayed["runs"] == 1
    assert replayed["headroom"] is None
    assert one_recent["reason"] == "stats_unconfirmed"
    assert one_recent["runs"] == 1
    assert expired["reason"] == "signal_expired"
    assert expired["basis"] == "measured_capacity"
    assert expired["headroom"] is None


def test_usable_lead_follows_the_outcome_only_after_a_useful_step():
    stats = _stats(
        tuple(
            _sample("studio", "startup", NOW - offset, 20, 4_000, 70, vram)
            for offset, vram in ((30, 12_000), (20, 15_000), (10, 18_000))
        )
    )
    signal = _signal("studio", "startup", "intent", 30)
    forecast = forecast_headroom(_reading(), signal=signal, stats=stats, now=NOW)
    covered = _reading(
        observed_at=NOW + 12,
        cpu_utilization_pct=30,
        ram_available_mb=16_000,
        gpu_utilization_pct=80,
        gpu_free_mb=3_000,
    )
    comparison = compare_forecast(forecast, covered, forecast_at=NOW)
    at_forecast = compare_forecast(forecast, _reading(observed_at=NOW, gpu_free_mb=3_000), forecast_at=NOW)
    before = compare_forecast(forecast, _reading(observed_at=NOW - 1, gpu_free_mb=3_000), forecast_at=NOW)

    assert forecast["action"] == "prepare"
    assert forecast["step"] == "stage_scoped_inputs"
    assert comparison["comparable"] is True
    assert comparison["overly_optimistic"] is False
    assert comparison["announced_notice_s"] == 30
    assert comparison["observed_lead_s"] == 12
    assert comparison["usable_lead_s"] == 12
    assert "vram_mb" in comparison["closer_than_baseline"]
    assert at_forecast["reason"] == "outcome_not_after_forecast"
    assert at_forecast["usable_lead_s"] is None
    assert before["comparable"] is False
    assert before["observed_lead_s"] is None


def test_slot_snapshot_is_not_a_studio_phase_source():
    snapshot = {
        "phase": "stopping",
        "started_at": 10.0,
        "active_requests": 0,
        "epoch": 2,
        "manual_stop": True,
        "lease_reason": "studio_lease",
        "restart_suppressed": False,
        "duration_ms": 25,
    }

    assert set(snapshot) == set(SLOT_SNAPSHOT_FIELDS)
    assert set(MISSING_STUDIO_PHASE_FIELDS).isdisjoint(snapshot)
    assert studio_events_from_slot_snapshot(snapshot) == (None, None)


def _prepare_forecast():
    stats = _stats(
        tuple(
            _sample("studio", "startup", NOW - offset, 20, 4_000, 70, vram)
            for offset, vram in ((30, 12_000), (20, 15_000), (10, 18_000))
        )
    )
    return forecast_headroom(_reading(), signal=_signal("studio", "startup", "intent", 30), stats=stats, now=NOW)


def test_quiet_vram_after_a_prepare_forecast_earns_no_usable_lead():
    forecast = _prepare_forecast()
    quiet = ("studio", "startup", _reading(observed_at=NOW + 600, gpu_free_mb=20_000))
    other = ("game", "startup", _reading(observed_at=NOW + 5, gpu_free_mb=1_000))
    score = score_preparation_lead(forecast, (other, quiet), forecast_at=NOW)
    direct = compare_forecast(forecast, quiet[2], forecast_at=NOW)

    assert forecast["action"] == "prepare"
    assert score["usable_lead_s"] is None
    assert score["false_preparation_alerts"] == 1
    assert score["confirmed_pressure_events"] == 0
    assert direct["usable_lead_s"] is None
    assert direct["false_preparation_alerts"] == 1
    assert direct["confirmed_pressure_events"] == 0


def test_usable_lead_stops_at_the_first_pressure_event():
    forecast = _prepare_forecast()
    quiet = ("studio", "startup", _reading(observed_at=NOW + 10, gpu_free_mb=20_000))
    pressed = ("studio", "startup", _reading(observed_at=NOW + 40, gpu_free_mb=2_000))
    score = score_preparation_lead(forecast, (pressed, quiet), forecast_at=NOW)

    assert score["usable_lead_s"] == 40
    assert score["observed_lead_s"] == 40
    assert score["false_preparation_alerts"] == 1
    assert score["confirmed_pressure_events"] == 1


def test_simulated_renderer_learns_one_completion_per_attempt():
    lifecycle = StudioLifecycle()
    seen: list[str] = []

    def renderer(job_id: str) -> dict:
        seen.append(job_id)
        return {
            "prompt_id": "prompt-1",
            "status_str": "success",
            "completed": True,
            "isolated": True,
            "completed_at": NOW - 10,
            "cpu_pct": 20,
            "ram_mb": 4_000,
            "gpu_pct": 70,
            "vram_mb": 18_000,
        }

    first = follow_renderer_lifecycle(lifecycle, "attempt-1", at=NOW - 12, renderer=renderer)
    replay = lifecycle.note_completion(
        "attempt-1",
        prompt_id="prompt-1",
        at=NOW - 1,
        isolated=True,
        demand={"cpu_pct": 20, "ram_mb": 4_000, "gpu_pct": 70, "vram_mb": 18_000},
    )
    lifecycle.note_intent("attempt-2", at=NOW - 9)
    noisy = lifecycle.note_completion(
        "attempt-2",
        prompt_id="prompt-2",
        at=NOW - 8,
        isolated=False,
        demand={"free_vram_mb": 5_000},
    )

    assert first["intent_before_renderer"] is True
    assert first["learned"] is True
    assert seen == ["attempt-1"]
    assert replay is False
    assert noisy is False
    assert lifecycle.attribution("attempt-2") == "unknown"
    assert lifecycle() is None
    assert lifecycle.stats.phase_summary("studio", "render", NOW)["runs"] == 1
    assert "prompt-1" not in str(lifecycle.stats.export_state())


_DEMAND = {"cpu_pct": 20, "ram_mb": 4_000, "gpu_pct": 70, "vram_mb": 12_000}


def test_prompt_dedup_stays_inside_the_attempt_window():
    lifecycle = StudioLifecycle()
    for index in range(40):
        assert lifecycle.note_intent(f"job-{index}", at=NOW) is not None
        assert lifecycle.note_completion(
            f"job-{index}",
            prompt_id=f"prompt-{index}",
            at=NOW + index,
            isolated=True,
            demand=_DEMAND,
        ) is True

    assert lifecycle.retained() == (32, 32)
    assert lifecycle() is None
    assert lifecycle.note_completion(
        "job-39",
        prompt_id="prompt-39",
        at=NOW + 40,
        isolated=True,
        demand=_DEMAND,
    ) is False
    assert lifecycle.note_completion(
        "job-8",
        prompt_id="prompt-8",
        at=NOW + 41,
        isolated=True,
        demand=_DEMAND,
    ) is False
    assert lifecycle.note_completion(
        "job-7",
        prompt_id="prompt-7",
        at=NOW + 42,
        isolated=True,
        demand=_DEMAND,
    ) is False
    assert lifecycle.note_intent("job-released", at=NOW) is not None
    assert lifecycle.note_completion(
        "job-released",
        prompt_id="prompt-7",
        at=NOW + 43,
        isolated=True,
        demand=_DEMAND,
    ) is True
    assert lifecycle.retained() == (32, 32)
    assert lifecycle.stats.phase_summary("studio", "render", NOW + 100)["runs"] == 8


def test_old_terminal_event_keeps_the_newer_intent():
    lifecycle = StudioLifecycle()
    assert lifecycle.note_intent("job-old", at=NOW) is not None
    newer = lifecycle.note_intent("job-new", at=NOW + 1, advance_notice_s=15)
    assert lifecycle.note_completion(
        "job-old",
        prompt_id="prompt-old",
        at=NOW + 2,
        isolated=True,
        demand=_DEMAND,
    ) is True
    assert lifecycle.note_failure("job-old") is True
    assert lifecycle() == newer

    def failed(_job_id: str) -> dict:
        return {"prompt_id": "prompt-bad", "status_str": "error", "completed": False}

    outcome = follow_renderer_lifecycle(lifecycle, "job-fail", at=NOW + 3, renderer=failed)
    assert outcome["learned"] is False
    assert lifecycle() is None
    assert lifecycle.stats.phase_summary("studio", "render", NOW + 3)["runs"] == 1

    def boom(_job_id: str) -> dict:
        raise RuntimeError("renderer failed")

    raised = False
    try:
        follow_renderer_lifecycle(lifecycle, "job-boom", at=NOW + 4, renderer=boom)
    except RuntimeError:
        raised = True
    assert raised is True
    assert lifecycle() is None


def test_event_delivery_is_separate_from_measured_learning():
    lifecycle = StudioLifecycle()
    intent = lifecycle.accept_event({"kind": "intent", "job_id": "job-1", "at": NOW})
    unknown = lifecycle.accept_event(
        {
            "kind": "completion",
            "job_id": "job-1",
            "prompt_id": "prompt-1",
            "at": NOW + 1,
            "isolated": False,
            "cpu_pct": 20,
            "ram_mb": 4_000,
            "gpu_pct": 70,
            "vram_mb": 12_000,
            "prompt": "do not store this prompt",
        }
    )
    again = lifecycle.accept_event(
        {
            "kind": "completion",
            "job_id": "job-1",
            "prompt_id": "prompt-1",
            "at": NOW + 2,
            "isolated": True,
            "cpu_pct": 20,
            "ram_mb": 4_000,
            "gpu_pct": 70,
            "vram_mb": 12_000,
        }
    )

    assert intent == {"delivered": True, "learned": False, "duplicate": False, "reason": "intent"}
    assert unknown["delivered"] is True and unknown["learned"] is False
    assert unknown["reason"] == "attribution_unknown"
    assert again["duplicate"] is True and again["learned"] is False
    assert lifecycle.delivery_report() == {"accepted": 2, "learned": 0, "duplicates": 1}
    assert lifecycle.stats.phase_summary("studio", "render", NOW + 3) is None
    assert "do not store this prompt" not in str(lifecycle.stats.export_state())


def test_invalid_event_types_and_completion_after_failure_do_not_learn():
    lifecycle = StudioLifecycle()
    rejected = lifecycle.accept_event({"kind": "intent", "job_id": "job-1", "at": "now"})
    assert rejected == {"delivered": False, "learned": False, "duplicate": False, "reason": "rejected"}
    assert lifecycle.delivery_report() == {"accepted": 0, "learned": 0, "duplicates": 0}
    assert lifecycle() is None

    assert lifecycle.accept_event({"kind": "intent", "job_id": "job-1", "at": NOW})["reason"] == "intent"
    assert lifecycle.accept_event({"kind": "failure", "job_id": "job-1", "at": NOW + 1})["reason"] == "failure"
    completion = lifecycle.accept_event(
        {
            "kind": "completion",
            "job_id": "job-1",
            "prompt_id": "prompt-1",
            "at": NOW + 2,
            "isolated": True,
            "cpu_pct": 20,
            "ram_mb": 4_000,
            "gpu_pct": 70,
            "vram_mb": 12_000,
        }
    )
    assert completion == {"delivered": True, "learned": False, "duplicate": True, "reason": "duplicate"}
    assert lifecycle.delivery_report()["learned"] == 0
    assert lifecycle.stats.phase_summary("studio", "render", NOW + 3) is None


def test_replayed_terminal_intent_leaves_the_new_intent_active():
    failed = StudioLifecycle()
    assert failed.accept_event({"kind": "intent", "job_id": "job-old", "at": NOW})["reason"] == "intent"
    assert failed.accept_event({"kind": "failure", "job_id": "job-old", "at": NOW + 1})["reason"] == "failure"
    assert failed.accept_event(
        {"kind": "intent", "job_id": "job-new", "at": NOW + 2, "advance_notice_s": 15}
    )["reason"] == "intent"
    active = failed()
    replay = failed.accept_event({"kind": "intent", "job_id": "job-old", "at": NOW + 3})
    assert replay == {"delivered": True, "learned": False, "duplicate": True, "reason": "duplicate"}
    assert failed() is active
    assert active is not None and active.observed_at == NOW + 2
    assert failed.note_intent("job-old", at=NOW + 4) is None
    assert failed() is active
    assert failed.delivery_report() == {"accepted": 3, "learned": 0, "duplicates": 1}

    completed = StudioLifecycle()
    assert completed.accept_event({"kind": "intent", "job_id": "job-old", "at": NOW})["reason"] == "intent"
    learned = completed.accept_event(
        {
            "kind": "completion",
            "job_id": "job-old",
            "prompt_id": "prompt-old",
            "at": NOW + 1,
            "isolated": True,
            **_DEMAND,
        }
    )
    assert learned["learned"] is True
    assert completed.accept_event({"kind": "intent", "job_id": "job-new", "at": NOW + 2})["reason"] == "intent"
    active = completed()
    replay = completed.accept_event({"kind": "intent", "job_id": "job-old", "at": NOW + 3})
    assert replay == {"delivered": True, "learned": False, "duplicate": True, "reason": "duplicate"}
    assert completed() is active
    assert active is not None and active.observed_at == NOW + 2
    assert completed.note_intent("job-old", at=NOW + 4) is None
    assert completed() is active
    assert completed.stats.phase_summary("studio", "render", NOW + 4)["runs"] == 1
    assert completed.delivery_report() == {"accepted": 3, "learned": 1, "duplicates": 1}
