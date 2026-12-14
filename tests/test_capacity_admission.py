"""Hermetic tests for live capacity admission. No GPU and no network."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from starlette.testclient import TestClient

from local_model_router.helpers.compute_monitor import GPUStats
from local_model_router.service.capacity import (
    REASON_CODES,
    REASON_CPU,
    REASON_PARALLEL,
    REASON_SWAP,
    CapacityMonitor,
    CapacityRequest,
    CapacityView,
    Ewma,
    EwmaSeries,
    can_admit_parallel,
    choose_lane,
    context_budget,
    kv_margin,
    parse_props,
    parse_slot_census,
    swap_hold_seconds,
)
from local_model_router.service.fleet_manager import FleetQueue, SlotQueues

ROOT = Path(__file__).resolve().parents[1]
REMOVED_CAP = "A0_FLEET_" + "MAX_ACTIVE"


def _view(**overrides) -> CapacityView:
    base = dict(
        total_slots=4,
        active=0,
        pool_tokens=100_000,
        used_tokens=0,
        decode_tok_s={1: 80.0},
        prefill_tok_s={1: 4_000.0},
        n_ctx_cpu=10_000,
        cpu_supports_tools=True,
        cpu_supports_json=True,
        cpu_queue_s=0.1,
        cpu_service_s=0.2,
        cpu_margin_s=1.0,
        now=1_000.0,
        slot_id="slot_chat",
    )
    base.update(overrides)
    return CapacityView(**base)


def _req(**overrides) -> CapacityRequest:
    base = dict(
        prompt_uncached=100,
        out_est=20,
        priority="normal",
        role="chat",
        slot_id="slot_chat",
    )
    base.update(overrides)
    return CapacityRequest(**base)


def test_kv_margin_is_five_percent_or_4096():
    assert kv_margin(200_000) == 10_000
    assert kv_margin(100_000) == 5_000
    assert kv_margin(80_000) == 4_096
    assert kv_margin(10_000) == 4_096


def test_can_admit_parallel_enforces_each_gate():
    assert can_admit_parallel(_req(), _view())[0] is True

    ok, failures = can_admit_parallel(_req(), _view(active=4))
    assert ok is False and "slot_ceiling" in failures

    ok, failures = can_admit_parallel(_req(), _view(total_slots=None))
    assert "slot_ceiling" in failures

    ok, failures = can_admit_parallel(_req(), _view(is_sleeping=True))
    assert "sleeping" in failures

    # P=100_000, M=5_000, U=90_000, need=6_000 -> free 5_000.
    tight = _view(used_tokens=90_000)
    ok, failures = can_admit_parallel(_req(prompt_uncached=4_000, out_est=2_000), tight)
    assert "kv_budget" in failures

    room = _view(prefill_tok_s={1: 100_000.0})
    assert (
        can_admit_parallel(_req(prompt_uncached=80_000, out_est=10_000), room)[0]
        is True
    )

    # 5% of 80_000 is 4_000, so the floor 4_096 is the margin.
    small_pool = _view(pool_tokens=80_000, used_tokens=70_000)
    ok, failures = can_admit_parallel(
        _req(prompt_uncached=5_000, out_est=1_000), small_pool
    )
    assert "kv_budget" in failures

    # Speed gates protect a slot that is already working (k = 1 -> rate at 2).
    slow = _view(active=1, decode_tok_s={2: 30.0}, prefill_tok_s={2: 4_000.0})
    ok, failures = can_admit_parallel(_req(priority="high"), slow)
    assert "decode_floor" in failures
    assert (
        can_admit_parallel(
            _req(priority="normal"),
            _view(active=1, decode_tok_s={2: 20.0}, prefill_tok_s={2: 4_000.0}),
        )[0]
        is True
    )
    assert can_admit_parallel(_req(priority="low"), _view(decode_tok_s={}))[0] is True

    running = _view(
        decode_tok_s={2: 30.0},
        active=1,
        prefill_tok_s={2: 4_000.0},
        running_floors=(40.0,),
    )
    ok, failures = can_admit_parallel(_req(priority="low"), running)
    assert "decode_floor" in failures

    high_ttft = _view(active=1, decode_tok_s={2: 80.0}, prefill_tok_s={2: 1_000.0})
    ok, failures = can_admit_parallel(
        _req(priority="high", prompt_uncached=8_000), high_ttft
    )
    assert "ttft" in failures
    assert (
        can_admit_parallel(_req(priority="normal", prompt_uncached=8_000), high_ttft)[0]
        is True
    )
    assert (
        can_admit_parallel(
            _req(priority="low", prompt_uncached=8_000), _view(prefill_tok_s={})
        )[0]
        is True
    )
    assert (
        can_admit_parallel(
            _req(priority="high", prompt_uncached=0), _view(prefill_tok_s={})
        )[0]
        is True
    )


def test_idle_slot_admits_without_speed_evidence_but_keeps_hard_limits():
    for priority in ("high", "normal", "low"):
        for rates in ({}, {1: 2.0}):  # never measured, and measured slow (CPU only)
            idle = _view(decode_tok_s=rates, prefill_tok_s=rates)
            assert can_admit_parallel(_req(priority=priority), idle) == (True, ())

    # Next to running work, only a measured rate can refuse.
    busy = _view(active=1, decode_tok_s={}, prefill_tok_s={})
    assert can_admit_parallel(_req(priority="high"), busy) == (True, ())
    measured = _view(active=1, decode_tok_s={2: 5.0}, prefill_tok_s={2: 1.0})
    assert can_admit_parallel(_req(), measured) == (False, ("decode_floor", "ttft"))

    # The packaged default window equals the KV margin, so the margin cannot apply.
    packaged = _view(total_slots=1, pool_tokens=4_096)
    assert can_admit_parallel(_req(out_est=512), packaged) == (True, ())
    # An oversized prompt gets llama-server's own error, not an endless "retry".
    assert can_admit_parallel(_req(prompt_uncached=99_000), _view())[0] is True

    # These limits are real even when idle.
    assert "sleeping" in can_admit_parallel(_req(), _view(is_sleeping=True))[1]
    fanout = _view(n_eff=3)
    assert "kv_budget" in can_admit_parallel(_req(prompt_uncached=50_000), fanout)[1]


def test_census_ignores_the_last_task_id_of_an_idle_slot():
    """Row shape from a live llama-server b13034: idle slots keep ``id_task``."""
    idle = {"id": 0, "id_task": 87786, "is_processing": False, "next_token": [{}]}
    busy = {**idle, "id": 1, "is_processing": True}
    assert parse_slot_census([idle, idle, idle]) == {"active": 0, "decoding": 0}
    assert parse_slot_census([idle, busy]) == {"active": 1, "decoding": 1}


def test_unmeasured_single_slot_serves_sequential_and_queued_requests():
    """The live path: nothing feeds the rates, and the census is up to 15s old."""

    async def scenario():
        monitor = _monitor([])
        seed = dict(total_slots=1, n_ctx=65_536, role="chat")

        # Admitted before the first probe, then seen as busy by the poller.
        first = await monitor.pick_local(_req())
        assert first.deny_status is None
        monitor.seed_slot("slot_chat", active=1, **seed)

        # A second request waits its turn instead of getting a 429.
        waiting = asyncio.create_task(monitor.pick_local(_req()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not waiting.done()
        monitor.release(first.hold_id)
        await first.queue.release()
        second = await asyncio.wait_for(waiting, 1)
        assert second.deny_status is None

        # The next poll has not run, so only our own release clears the count.
        monitor.release(second.hold_id)
        await second.queue.release()
        third = await asyncio.wait_for(monitor.pick_local(_req()), 1)
        assert third.deny_status is None
        assert "capacity:wait" not in monitor.reasons

    asyncio.run(scenario())


def test_unmeasured_server_fills_its_slots_then_queues():
    async def scenario():
        monitor = _monitor([])
        monitor.seed_slot("slot_chat", total_slots=3, n_ctx=131_072, role="chat")
        picks = [await monitor.pick_local(_req()) for _ in range(3)]
        assert [pick.deny_status for pick in picks] == [None, None, None]

        fourth = asyncio.create_task(monitor.pick_local(_req()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not fourth.done()
        monitor.release(picks[0].hold_id)
        await picks[0].queue.release()
        assert (await asyncio.wait_for(fourth, 1)).deny_status is None

    asyncio.run(scenario())


async def _idle_server(url, timeout):
    if url.endswith("/props"):
        return {"total_slots": 1, "n_ctx": 100_000, "model_path": "m.gguf"}
    return [{"id": 0, "id_task": 7, "is_processing": False}]


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def _done(monitor, pick):
    """The order ``finish`` uses in the chat route."""
    monitor.release(pick.hold_id)
    await pick.queue.release()


def test_request_waits_for_token_budget_and_never_overbooks():
    async def scenario():
        monitor = _monitor([])
        monitor.seed_slot("slot_chat", total_slots=3, n_ctx=100_000, role="chat")
        running = await monitor.pick_local(_req(prompt_uncached=50_000))
        waiting = [
            asyncio.create_task(monitor.pick_local(_req(prompt_uncached=50_000)))
            for _ in range(2)
        ]
        await _settle()
        assert not any(task.done() for task in waiting)

        # Both wake on the release, but only the first one fits.
        await _done(monitor, running)
        first = await asyncio.wait_for(waiting[0], 1)
        await _settle()
        assert first.deny_status is None
        assert not waiting[1].done()

        await _done(monitor, first)
        second = await asyncio.wait_for(waiting[1], 1)
        assert second.deny_status is None
        await _done(monitor, second)
        assert monitor.used_tokens == 0
        assert second.queue.snapshot()["active"] == 0
        assert "capacity:wait" not in monitor.reasons

    asyncio.run(scenario())


def test_finished_request_triggers_a_live_probe():
    """Outside work ended too, and only the server knows that."""

    async def scenario():
        slot = {"id": "slot_chat", "role": "chat", "base_url": "http://127.0.0.1:9/v1"}
        # The timer is 30 seconds. A slow GPU query must not delay the waiting request.
        monitor = _monitor([slot], _idle_server, gpus=lambda: time.sleep(0.3))
        loop = asyncio.create_task(monitor.run())
        await _settle()
        assert monitor._polls == 0

        monitor.seed_slot(
            "slot_chat", total_slots=3, n_ctx=100_000, active=0, role="chat"
        )
        ours = await monitor.pick_local(_req())
        monitor.seed_slot("slot_chat", active=3)
        waiting = asyncio.create_task(monitor.pick_local(_req(prompt_uncached=99_000)))
        await _settle()
        assert not waiting.done()
        await _done(monitor, ours)
        assert (await asyncio.wait_for(waiting, 5)).deny_status is None
        # Only the server reports one slot; the seeded reading said three.
        assert monitor._obs["slot_chat"].total_slots == 1
        loop.cancel()

    asyncio.run(scenario())


def test_capacity_wait_is_bounded_and_cancellable():
    async def scenario():
        monitor = _monitor([])
        monitor.wait_s = 0.05
        monitor.seed_slot("slot_chat", total_slots=3, n_ctx=100_000, role="chat")
        running = await monitor.pick_local(_req(prompt_uncached=50_000))

        refused = await monitor.pick_local(_req(prompt_uncached=50_000))
        assert (refused.deny_status, refused.deny_code) == (429, "capacity:wait")
        assert refused.admission.queued_ms >= 40
        assert monitor.reasons["capacity:wait"] == 1

        monitor.wait_s = 60
        gone = asyncio.create_task(monitor.pick_local(_req(prompt_uncached=50_000)))
        await _settle()
        gone.cancel()
        await asyncio.wait([gone])
        assert gone.cancelled()

        # Neither one kept a place in the queue or a token booking.
        assert running.queue.snapshot()["active"] == 1
        await _done(monitor, running)
        assert monitor.used_tokens == 0

    asyncio.run(scenario())


def test_request_over_its_fanout_share_is_refused_at_once():
    """ADR-0026: only a reservation change clears this, not a finished request."""

    async def scenario():
        monitor = _monitor([])
        monitor.seed_slot("slot_chat", total_slots=3, n_ctx=100_000, role="chat")
        monitor.reservations.reserve("pi", ["a", "b", "c"], 600)
        big = monitor.pick_local(_req(prompt_uncached=50_000))
        assert (await asyncio.wait_for(big, 1)).deny_status == 429

    asyncio.run(scenario())


def test_busy_slot_does_not_block_an_idle_one():
    async def scenario():
        monitor = _monitor([])
        monitor.seed_slot("slot_chat", total_slots=1, n_ctx=100_000, role="chat")
        monitor.seed_slot("utility_cpu", total_slots=1, n_ctx=16_384, role="utility")
        chat = await monitor.pick_local(_req(prompt_uncached=40_000))
        assert chat.deny_status is None
        utility = await monitor.pick_local(
            _req(slot_id="utility_cpu", role="utility", pinned=True)
        )
        assert utility.deny_status is None
        assert monitor.used_tokens == 40_140

    asyncio.run(scenario())


def test_ewma_seeds_then_smooths_and_keys_by_concurrency():
    tracker = Ewma(alpha=0.2)
    assert tracker.update(10) == 10
    assert tracker.update(20) == 12

    monitor = _monitor([])
    series = EwmaSeries()
    assert series.update(1, 40) == 40
    assert series.update(2, 10) == 10
    assert series.update(1, 50) == 42
    assert series.get(2) == 10
    assert monitor.observe_swap(40, at=10) == 40
    assert monitor.last_swap_at == 10
    assert monitor.observe_swap(60, at=20) == 44
    monitor.observe_cpu(queue_s=1, service_s=2)
    assert monitor.cpu_queue.value == 1
    assert monitor.cpu_service.value == 2
    hold = monitor.hold(30, "high")
    assert monitor.used_tokens == 30
    assert monitor.running_floors == (40.0,)
    monitor.release(hold)
    assert monitor.used_tokens == 0
    assert monitor.running_floors == ()


def test_poller_parses_live_props_and_survives_bad_probes():
    seen = {}

    async def fetch(url, timeout):
        seen["timeout"] = timeout
        if url.endswith("/props"):
            return {
                "total_slots": 3,
                "model_path": "model.gguf",
                "is_sleeping": False,
                "default_generation_settings": {"n_ctx": 8192},
                "prompt": "do not keep",
            }
        return [
            {
                "id": 0,
                "is_processing": True,
                "state": "generating",
                "prompt": "secret text",
            },
            {"id": 1, "is_processing": False, "state": 0},
        ]

    slots = [
        {
            "id": "slot_chat",
            "role": "chat",
            "enabled": True,
            "base_url": "http://127.0.0.1:8080/v1",
            "context_size": 8192,
        },
        {
            "id": "utility_cpu",
            "role": "utility",
            "enabled": True,
            "base_url": "http://127.0.0.1:8089/v1",
            "supports_tools": True,
            "supports_json_mode": True,
            "context_size": 4096,
        },
    ]
    monitor = _monitor(
        slots, fetch, gpus=lambda: (GPUStats(0, "gpu", 1000, 100, 900, 1.0, 40.0),)
    )
    asyncio.run(monitor.poll_once())

    chat = monitor._obs["slot_chat"]
    assert chat.reachable is True
    assert chat.total_slots == 3
    assert chat.n_ctx == 8192
    assert chat.active == 1
    assert chat.decoding == 1
    assert monitor.slot_queues.queue_for("slot_chat").max_active == 3
    body = str(monitor.snapshot())
    assert "secret text" not in body
    assert "do not keep" not in body

    async def boom(url, timeout):
        raise TimeoutError("slow")

    monitor._fetch = boom
    asyncio.run(monitor.poll_once())
    assert monitor._obs["slot_chat"].error == "unreachable"
    assert monitor._poll_error == "unreachable"

    async def malformed(url, timeout):
        return "not-json"

    monitor._fetch = malformed
    asyncio.run(monitor.poll_once())
    assert monitor._obs["slot_chat"].error == "malformed"

    assert parse_props(["nope"]) is None
    assert parse_slot_census({"slots": "nope"}) is None


def test_poller_records_vram_alarms_without_raising():
    async def fetch(url, timeout):
        if url.endswith("/props"):
            return {
                "total_slots": 1,
                "n_ctx": 2048,
                "model_path": "m.gguf",
                "is_sleeping": True,
            }
        return []

    def broken():
        raise OSError("nvidia-smi missing")

    monitor = _monitor(
        [
            {
                "id": "slot_chat",
                "role": "chat",
                "enabled": True,
                "base_url": "http://127.0.0.1:9/v1",
            }
        ],
        fetch,
        gpus=broken,
    )
    asyncio.run(monitor.poll_once())
    assert monitor.snapshot()["alarms"] == ["gpu_query_failed"]

    monitor._gpu_query = lambda: (GPUStats(0, "gpu", 100, 150, -1, 1.0, None),)
    asyncio.run(monitor.poll_once())
    alarms = monitor.snapshot()["alarms"]
    assert "vram_overcommit" in alarms
    assert "vram_negative_free" in alarms
    assert "vram_sleep_residual" in alarms


def test_choose_lane_three_ways_and_the_guards():
    parallel = choose_lane(_req(), _view())
    assert (parallel.lane, parallel.reason, parallel.queue) == (
        "parallel",
        REASON_PARALLEL,
        "local:slot_chat",
    )

    full = _view(active=4, total_slots=4)
    assert choose_lane(_req(priority="low"), full).reason == "capacity:wait"
    assert choose_lane(_req(role="chat", priority="low"), full).lane != "cpu_overflow"

    cpu = choose_lane(
        _req(
            role="utility",
            priority="high",
            t_cpu_s=1,
            t_gpu_s=5,
            prompt_uncached=100,
            out_est=20,
        ),
        full,
    )
    assert cpu.reason == REASON_CPU
    assert cpu.queue == "local:utility_cpu"

    low = choose_lane(
        _req(role="embed", priority="low", t_cpu_s=1, t_gpu_s=5),
        full,
    )
    assert low.reason == REASON_CPU

    pinned = choose_lane(
        _req(role="utility", priority="low", pinned=True, t_cpu_s=1, t_gpu_s=5),
        full,
    )
    assert pinned.lane != "cpu_overflow"

    assert (
        choose_lane(
            _req(role="utility", needs_vision=True, t_cpu_s=1, t_gpu_s=5), full
        ).lane
        != "cpu_overflow"
    )
    assert (
        choose_lane(
            _req(role="utility", needs_tools=True, t_cpu_s=1, t_gpu_s=5),
            _view(active=4, total_slots=4, cpu_supports_tools=False),
        ).lane
        != "cpu_overflow"
    )
    assert (
        choose_lane(
            _req(role="utility", needs_json=True, t_cpu_s=1, t_gpu_s=5),
            _view(active=4, total_slots=4, cpu_supports_json=False),
        ).lane
        != "cpu_overflow"
    )
    assert (
        choose_lane(
            _req(
                role="utility", prompt_uncached=7_001, out_est=0, t_cpu_s=1, t_gpu_s=5
            ),
            full,
        ).lane
        != "cpu_overflow"
    )
    assert (
        choose_lane(
            _req(
                role="utility", prompt_uncached=7_000, out_est=0, t_cpu_s=1, t_gpu_s=5
            ),
            full,
        ).reason
        == REASON_CPU
    )
    assert (
        choose_lane(
            _req(role="utility", t_cpu_s=4, t_gpu_s=5),
            full,
        ).lane
        != "cpu_overflow"
    )

    scribe = choose_lane(_req(role="scribe"), _view())
    assert scribe.queue == "local:scribe"
    assert choose_lane(_req(harness_id="a0_scribe"), _view()).queue == "local:scribe"

    swap_view = _view(
        t_swap_s=10,
        last_swap_at=None,
    )
    swap = choose_lane(
        _req(
            requires_other_gpu_profile=True,
            role="utility",
            priority="low",
            t_drain_s=5,
            t_run_new_s=5,
            t_wait_cur_s=30,
            t_run_alt_s=5,
            t_cpu_s=1,
            t_gpu_s=5,
        ),
        swap_view,
    )
    assert swap.reason == REASON_SWAP

    held = choose_lane(
        _req(
            requires_other_gpu_profile=True,
            t_drain_s=5,
            t_run_new_s=5,
            t_wait_cur_s=30,
            t_run_alt_s=5,
        ),
        _view(t_swap_s=10, last_swap_at=800, now=1_000),
    )
    assert held.reason == "capacity:swap_held"
    assert swap_hold_seconds(100) == 500
    assert swap_hold_seconds(10) == 300
    assert swap_hold_seconds(None) == 300
    released = choose_lane(
        _req(
            requires_other_gpu_profile=True,
            t_drain_s=5,
            t_run_new_s=5,
            t_wait_cur_s=30,
            t_run_alt_s=5,
        ),
        _view(t_swap_s=10, last_swap_at=400, now=1_000),
    )
    assert released.reason == REASON_SWAP
    assert (
        choose_lane(
            _req(
                requires_other_gpu_profile=True,
                t_drain_s=5,
                t_run_new_s=5,
                t_wait_cur_s=10,
                t_run_alt_s=5,
            ),
            _view(t_swap_s=10),
        ).reason
        == "capacity:wait"
    )


def _sized(body, *, pool=131_072, members=(), default=16_384):
    """The request size that the chat route books for ``body``."""
    from types import SimpleNamespace

    from local_model_router.service.routes_openai import _capacity_request

    monitor = _monitor([])
    monitor.seed_slot("slot_chat", total_slots=3, n_ctx=pool, role="chat")
    if members:
        monitor.reservations.reserve("pi", list(members), 600)
    gpu = SimpleNamespace(
        slot_id="slot_chat",
        default_max_tokens=lambda model: default,
        profile_for_model=lambda model: None,
    )
    ctx = SimpleNamespace(capacity=monitor, gpu_cfg=gpu, hermes_watcher=None)
    body = {"messages": [{"role": "user", "content": "hi"}], **body}
    return _capacity_request(
        ctx,
        body,
        priority="normal",
        role="chat",
        pinned=True,
        harness_id="hermes",
        slot_id="slot_chat",
        model="local",
    )


def test_output_estimate_follows_the_limit_that_is_forwarded():
    assert _sized({"max_tokens": 700}).out_est == 700
    assert _sized({"max_completion_tokens": 900, "max_tokens": 5}).out_est == 900
    # No usable limit: the router forwards the profile default, so book that.
    for body in ({}, {"max_tokens": None}, {"max_completion_tokens": None}):
        assert _sized(body).out_est == 16_384
    assert _sized({"max_tokens": -1}).out_est == 2_048
    assert _sized({}, default=None).out_est == 2_048


def test_default_output_estimate_never_causes_a_refusal_by_itself():
    # 8 workers share the window: 16,384 would be over every worker's share.
    shared = _sized({}, members="abcdefgh")
    need = shared.prompt_uncached + shared.out_est
    assert need <= context_budget(131_072, 8)
    # The packaged 4096-token window has no budget after the margin.
    assert _sized({}, pool=4_096).out_est == 256


def test_prompt_estimate_counts_tools_and_hebrew():
    from local_model_router.service.context import _estimate_prompt_tokens as count

    def body(text, **extra):
        return {"messages": [{"role": "user", "content": text}], **extra}

    english = count(body("a" * 600))
    assert english == 200
    # Measured on Qwen4: Hebrew is about 2.1 characters per token.
    assert count(body("\u05d0" * 600)) == 300
    tool = {"type": "function", "function": {"name": "f", "description": "d" * 3000}}
    assert count(body("a" * 600, tools=[tool])) > english + 1000
    call = {"id": "1", "function": {"name": "f", "arguments": "x" * 3000}}
    history = {"messages": [{"role": "assistant", "content": None, "tool_calls": [call]}]}
    assert count(history) > 1000


def test_capacity_request_has_no_task_or_agent_state():
    assert set(CapacityRequest.__dataclass_fields__) == {
        "prompt_uncached",
        "out_est",
        "priority",
        "role",
        "pinned",
        "harness_id",
        "slot_id",
        "needs_tools",
        "needs_json",
        "needs_vision",
        "requires_other_gpu_profile",
        "t_drain_s",
        "t_run_new_s",
        "t_wait_cur_s",
        "t_run_alt_s",
        "t_cpu_s",
        "t_gpu_s",
    }


def test_per_slot_queues_follow_live_ceilings():
    async def scenario():
        queue = FleetQueue(max_active=1, max_queue=4)
        await queue.acquire("normal")
        waiter = asyncio.create_task(queue.acquire("high"))
        await asyncio.sleep(0)
        assert queue.snapshot()["queued"] == 1
        await queue.apply_max_active(2)
        await waiter
        assert queue.snapshot()["active"] == 2
        await queue.release()
        await queue.release()

        slots = SlotQueues(4)
        chat = slots.queue_for("slot_chat")
        cpu = slots.queue_for("utility_cpu")
        await chat.apply_max_active(2)
        await cpu.apply_max_active(1)
        assert chat.max_active == 2
        assert cpu.max_active == 1
        assert set(dict(slots.items())) == {"local:slot_chat", "local:utility_cpu"}

    asyncio.run(scenario())


def test_pick_local_books_kv_and_waits_for_outside_work():
    async def scenario():
        slot = {"id": "slot_chat", "role": "chat", "base_url": "http://127.0.0.1:9/v1"}
        monitor = _monitor([slot], _idle_server)
        monitor.seed_slot(
            "slot_chat",
            total_slots=2,
            n_ctx=100_000,
            active=0,
            role="chat",
            model_path="m.gguf",
        )
        pick = await monitor.pick_local(_req(priority="high"))
        assert pick.decision.reason == REASON_PARALLEL
        assert pick.hold_id is not None
        assert monitor.used_tokens == 120
        assert monitor.slot_queues.queue_for("slot_chat").snapshot()["max_active"] == 2
        monitor.release(pick.hold_id)
        await pick.queue.release()

        monitor.seed_slot(
            "slot_chat", total_slots=1, n_ctx=100_000, active=1, role="chat"
        )
        # Another program is using the server: wait for the poller to see it end.
        waiting = asyncio.create_task(
            monitor.pick_local(_req(priority="low", role="chat"))
        )
        await _settle()
        assert not waiting.done()
        await monitor.poll_once()
        assert (await asyncio.wait_for(waiting, 1)).deny_status is None

    asyncio.run(scenario())


def test_fleet_capacity_endpoint_reports_snapshot_and_reasons(tmp_path, monkeypatch):
    from local_model_router.helpers.llama_cpp_manager import BackendManager
    from local_model_router.service.app import create_app
    from local_model_router.service.fleet_manager import FleetStore

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(
        "active_slots:\n  - id: slot_chat\n    port: 8080\n    host: 127.0.0.1\n    role: chat\n    enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "local_model_router.helpers.smart_router.health._aiohttp_probe",
        lambda url, timeout: _async_ok(),
    )
    app = create_app(str(cfg), fleet_store=FleetStore(str(tmp_path / "fleet.sqlite3")))
    with TestClient(app) as client:
        monitor = app.state.context.capacity
        monitor.seed_slot(
            "slot_chat",
            total_slots=4,
            n_ctx=8192,
            active=1,
            role="chat",
            model_path="model.gguf",
        )
        monitor.record(REASON_PARALLEL)
        monitor._shadow(_req(priority="high"), monitor.view_for("slot_chat"))
        response = client.get("/fleet/capacity")
        assert response.status_code == 200
        body = response.json()
        assert body["slots"]["slot_chat"]["total_slots"] == 4
        assert body["slots"]["slot_chat"]["pool_tokens"] == 8192
        assert body["kv"]["margin_tokens"] == kv_margin(8192)
        for code in REASON_CODES:
            assert code in body["reasons"]
        assert body["reasons"][REASON_PARALLEL] == 1
        assert body["shadow"]["high"]["attempts"] == 1
        assert body["shadow"]["normal"]["attempts"] == 0
        assert body["shadow"]["high"]["decode_unknown"] == 1
        assert "local:scribe" in body["queues"]
        assert "prompt" not in body
    BackendManager._instance = None


def test_removed_cap_is_gone_and_ignored(monkeypatch):
    monkeypatch.setenv(REMOVED_CAP, "3")
    assert FleetQueue().max_active is None
    assert REMOVED_CAP not in FleetQueue.__init__.__code__.co_names

    skip = {ROOT / "docs" / "adr" / "0025-live-capacity-admission.md"}
    hits = []
    for path in ROOT.rglob("*"):
        if (
            not path.is_file()
            or path in skip
            or ".git" in path.parts
            or "__pycache__" in path.parts
        ):
            continue
        if path.suffix not in {
            ".py",
            ".md",
            ".yml",
            ".yaml",
            ".example",
        } and path.name not in {
            "docker-compose.yml",
            ".env.example",
        }:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if REMOVED_CAP in text:
            hits.append(str(path.relative_to(ROOT)))
    assert hits == []


def _monitor(slots, fetch=None, gpus=None) -> CapacityMonitor:
    async def empty(url, timeout):
        return {}

    return CapacityMonitor(
        SlotQueues(4),
        lambda: slots,
        fetch=fetch or empty,
        gpu_query=gpus or (lambda: ()),
        interval_s=30,
        timeout_s=0.2,
    )


def test_reply_speed_is_measured_per_slot_and_not_enforced():
    monitor = _monitor([])
    monitor.seed_slot("slot_chat", total_slots=3, n_ctx=131_072, role="chat")
    first = monitor.hold(1000, "normal", "slot_chat")
    monitor.hold(1000, "normal", "slot_chat")
    timings = {"prompt_n": 3000, "prompt_per_second": 3400.0, "predicted_n": 200, "predicted_per_second": 110.0}
    monitor.observe_timings("slot_chat", timings)
    monitor.release(first)
    # Too few tokens to be a fair sample: a 13-token prompt read at 37 tok/s.
    monitor.observe_timings("slot_chat", {"prompt_n": 13, "prompt_per_second": 37.0, "predicted_n": 5, "predicted_per_second": 9.0})
    monitor.observe_timings("utility_cpu", {"prompt_n": 3000, "prompt_per_second": 100.0, "predicted_n": 64, "predicted_per_second": 11.0})
    monitor.observe_timings("slot_chat", {"prompt_n": "x", "predicted_per_second": None})

    speed = monitor.snapshot()["speed"]
    assert speed["slot_chat"] == {"decode_tok_s": {"2": 110.0}, "prefill_tok_s": {"2": 3400.0}}
    assert speed["utility_cpu"] == {"decode_tok_s": {"1": 11.0}, "prefill_tok_s": {"1": 100.0}}
    # Measuring must not turn on the speed checks (work plan step 3).
    view = monitor.view_for("slot_chat")
    assert view.decode_tok_s == {2: 110.0} and view.prefill_tok_s == {2: 3400.0}


async def _async_ok():
    return {"ok": True}


def _busy_monitor():
    monitor = _monitor([])
    monitor.seed_slot("slot_chat", total_slots=3, n_ctx=100_000, active=1, role="chat")
    monitor.seed_slot("utility_cpu", total_slots=2, n_ctx=32_000, role="utility")
    holds = [monitor.hold(10, "normal", "slot_chat") for _ in range(2)]
    monitor.observe_timings("slot_chat", {
        "prompt_n": 400, "prompt_per_second": 100.0,
        "predicted_n": 200, "predicted_per_second": 10.0,
    })
    for hold in holds:
        monitor.release(hold)
    monitor.seed_slot("slot_chat", active=1)
    return monitor


def test_shadow_slow_rates_do_not_wait_divert_or_reduce_kv():
    async def run():
        monitor = _busy_monitor()
        cpu = monitor.hold(1, "normal", "utility_cpu")
        monitor.observe_completion("utility_cpu", cpu, {}, 100, 100, 200)
        assert monitor.cpu_queue.value == monitor.cpu_service.value == 0.1
        monitor.release(cpu)
        req = _req(role="utility", prompt_uncached=2000)
        assert choose_lane(req, monitor.view_for("slot_chat")).reason == REASON_CPU
        monitor.wait_s = 0
        pick = await monitor.pick_local(req)
        assert pick.decision.reason == REASON_PARALLEL
        assert monitor.used_tokens == 2020
        assert not monitor.view_for("utility_cpu").decode_tok_s
        counts = monitor.snapshot()["shadow"]["normal"]
        for reason in ("shadow:decode_floor", "shadow:ttft", "shadow:cpu_overflow"):
            assert counts[reason] == 1
        assert counts["cache_guess"] == 1
        assert monitor.reasons[REASON_CPU] == 0
        monitor.observe_completion("utility_cpu", pick.hold_id, {"cache_n": 0}, 2000, 0, 500)
        assert monitor.shadow["normal"]["cache_measured"] == 0
        monitor.observe_completion("slot_chat", pick.hold_id, {"cache_n": 1800}, 2000, 0, 500)
        monitor.observe_cache(pick.hold_id, {"cache_n": 0}, 2000)
        after = monitor.snapshot()["shadow"]["normal"]
        assert after["cache_measured"] == after["shadow:ttft_saved_by_cache"] == 1
        assert after["shadow:ttft_measured"] == 0
        assert counts["cache_measured"] == 0
        monitor.release(pick.hold_id)
        await pick.queue.release()
        assert monitor.used_tokens == 0

    asyncio.run(run())


def test_shadow_ignores_unmatched_cache_and_preserves_pins_and_kv():
    async def run():
        monitor = _busy_monitor()
        for cached in (True, -1, "unknown", None, 3000, 0):
            monitor.seed_slot("slot_chat", active=1)
            pick = await monitor.pick_local(_req(pinned=True, role="utility", prompt_uncached=2000))
            assert pick.decision.reason == REASON_PARALLEL
            monitor.observe_cache(pick.hold_id, {"cache_n": cached}, 2000)
            monitor.release(pick.hold_id)
            await pick.queue.release()
        counts = monitor.snapshot()["shadow"]["normal"]
        assert counts["shadow:cpu_overflow"] == counts["cpu_unknown"] == 0
        assert counts["cache_measured"] == counts["shadow:ttft_measured"] == 1
        assert not monitor._ttft_samples
        monitor.seed_slot("slot_chat", active=1)
        monitor.wait_s = 0
        refused = await monitor.pick_local(_req(prompt_uncached=110_000, role="utility"))
        assert refused.deny_status == 429
        assert monitor.shadow["normal"]["cpu_unknown"] == 1

    asyncio.run(run())


def test_shadow_cache_from_sse_uses_only_its_own_admission():
    from local_model_router.service.sse_usage import SseUsageExtractor

    async def run():
        monitor = _busy_monitor()
        pick = await monitor.pick_local(_req(priority="high", prompt_uncached=2000))
        stream = SseUsageExtractor()
        stream.feed(b'data: {"timings":{"cache_n":1900,"prompt_n":100}}\n\n')
        monitor.observe_cache(pick.hold_id, stream.timings(), None)
        counts = monitor.shadow["high"]
        assert counts["shadow:ttft_saved_by_cache"] == 1
        assert monitor.shadow["normal"]["cache_measured"] == 0
        monitor.release(pick.hold_id)
        await pick.queue.release()
        monitor.seed_slot("slot_chat", active=1)
        second = await monitor.pick_local(_req(priority="high", prompt_uncached=2000))
        monitor.release(second.hold_id)
        await second.queue.release()
        monitor.observe_cache(second.hold_id, {"cache_n": 1900}, 2000)
        assert counts["cache_measured"] == 1
        assert not monitor._ttft_samples

    asyncio.run(run())
