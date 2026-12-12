"""Tests for the standalone Fleet Manager control-plane layer."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "local_model_router"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from starlette.testclient import TestClient  # noqa: E402


_ROUTING_CONFIG = """\
active_slots:
  - id: chat
    port: 8080
    host: localhost
    role: chat
    enabled: true
    model_id: chat-model
    context_size: 65536
  - id: utility
    port: 8088
    host: localhost
    role: utility
    enabled: true
    model_id: utility-model
    context_size: 32768
global:
  backend: remote
"""


def _hardware_snapshot():
    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot, GPUStats

    return ComputeSnapshot(
        timestamp=1_750_000_000.25,
        gpus=(GPUStats(0, "Test GPU", 24576, 6144, 18432, 37.0, 49.0),),
        cpu=CPUStats(25.0, 32768, 12288, 20480),
        console_input_age_ms=0,
    )


def _make_client(tmp_path, monkeypatch, queue=None, hardware_scan=None):
    from local_model_router.service.app import create_app
    from local_model_router.service.fleet_manager import FleetQueue, FleetStore
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(_ROUTING_CONFIG, encoding="utf-8")

    async def health_probe(url, timeout):
        return {"ok": True}

    monkeypatch.setattr(
        "local_model_router.helpers.smart_router.health._aiohttp_probe",
        health_probe,
    )
    monkeypatch.setattr(
        "local_model_router.service.app.scan_hardware",
        hardware_scan or _hardware_snapshot,
    )
    store = FleetStore(str(tmp_path / "fleet.sqlite3"))
    app = create_app(str(cfg), fleet_store=store, fleet_queue=queue or FleetQueue(max_active=1, max_queue=4))
    return TestClient(app), store, BackendManager


def _patch_forward(monkeypatch, status=200, payload=None):
    import aiohttp

    calls = []
    response_payload = payload or {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
    }

    class FakeResponse:
        def __init__(self):
            self.status = status

        async def json(self, content_type=None):
            return response_payload

        async def text(self):
            return "not-json"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class FakeSession:
        def post(self, *args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return FakeResponse()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(aiohttp, "ClientSession", lambda: FakeSession())
    return calls


def test_identity_headers_override_body_metadata():
    from local_model_router.service.fleet_manager import identity_from_headers

    agent = identity_from_headers(
        {
            "x-agent-id": "hermes-1",
            "x-agent-type": "hermes",
            "x-priority": "high",
        },
        {
            "metadata": {
                "agent_id": "body-agent",
                "agent_type": "custom",
                "priority": "low",
            }
        },
    )

    assert agent.agent_id == "hermes-1"
    assert agent.agent_type == "hermes"
    assert agent.priority == "high"


def test_invalid_priority_is_rejected():
    from local_model_router.service.fleet_manager import identity_from_headers

    try:
        identity_from_headers({"x-priority": "urgent"})
        assert False, "invalid priority should raise"
    except ValueError as exc:
        assert "invalid priority" in str(exc)


def test_fleet_agents_register_and_list(tmp_path, monkeypatch):
    client, _store, manager_cls = _make_client(tmp_path, monkeypatch)

    resp = client.post(
        "/fleet/agents/register",
        json={
            "agent_id": "a0-main",
            "agent_type": "agent-zero",
            "priority": "normal",
            "metadata": {"container": "agent-zero-1"},
        },
    )

    assert resp.status_code == 200
    assert resp.json()["agent"]["agent_id"] == "a0-main"
    agents = client.get("/fleet/agents").json()["agents"]
    assert agents[0]["metadata"]["container"] == "agent-zero-1"
    manager_cls._instance = None


def test_fleet_status_reports_queue_agents_and_slots(tmp_path, monkeypatch):
    client, _store, manager_cls = _make_client(tmp_path, monkeypatch)
    client.post("/fleet/agents/register", json={"agent_id": "hermes-1", "agent_type": "hermes"})

    resp = client.get("/fleet/status")

    assert resp.status_code == 200
    body = resp.json()
    assert body["service"] == "a0-fleet-manager"
    assert body["docker_socket_enabled"] is False
    assert body["queue"]["max_active"] == 1
    assert body["queues"]["local"] == {"mode": "bounded", **body["queue"]}
    assert body["agents"]["count"] == 1
    assert body["vram"] == {
        "total_gb": 24.0,
        "used_gb": 6.0,
        "available_gb": 18.0,
        "source": "nvidia-smi",
    }
    assert body["compute"]["available"] is True
    assert body["compute"]["cpu"]["utilization_pct"] == 25.0
    assert body["compute"]["ram"]["available_mb"] == 20480
    assert body["compute"]["console_input_age_ms"] == 0
    assert body["tier_proposal"] == {
        "action": "hold",
        "from_tier": "unknown",
        "to_tier": "unknown",
        "reason": "stale_reading",
        "mode": "observe",
    }
    assert body["observation_sources"] == {
        "compute_tier": "absent",
        "ready_demand": "absent",
        "studio_reservation": "absent",
        "workload_signal": "absent",
    }
    assert body["workload_forecast"]["action"] == "hold"
    assert body["workload_forecast"]["reason"] == "forecast_unknown"
    assert body["workload_forecast"]["mode"] == "observe"
    assert body["model_residency"][0]["slot_id"] == "chat"
    assert body["context_windows"][0]["hard_ctx"] == 65536
    assert body["context_windows"][0]["effective_ctx"] == 45875
    manager_cls._instance = None


def test_health_still_reports_service_identity(tmp_path, monkeypatch):
    client, _store, manager_cls = _make_client(tmp_path, monkeypatch)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["service"] == "lmm-router-observer"
    manager_cls._instance = None


def test_fleet_status_reuses_recent_hardware_snapshot(tmp_path, monkeypatch):
    calls = 0

    def scan():
        nonlocal calls
        calls += 1
        return _hardware_snapshot()

    client, _store, manager_cls = _make_client(
        tmp_path,
        monkeypatch,
        hardware_scan=scan,
    )

    assert client.get("/fleet/status").status_code == 200
    assert client.get("/fleet/status").status_code == 200
    assert calls == 1
    manager_cls._instance = None


def test_fleet_status_survives_hardware_probe_failure(tmp_path, monkeypatch):
    def failing_scan():
        raise RuntimeError("probe failed")

    client, _store, manager_cls = _make_client(
        tmp_path,
        monkeypatch,
        hardware_scan=failing_scan,
    )

    response = client.get("/fleet/status")

    assert response.status_code == 200
    assert response.json()["vram"] == {
        "total_gb": None,
        "used_gb": None,
        "available_gb": None,
        "source": "not_configured",
    }
    assert response.json()["compute"] == {
        "available": False,
        "timestamp": None,
        "gpus": [],
        "cpu": None,
        "ram": None,
        "console_input_age_ms": None,
    }
    assert response.json()["tier_proposal"]["action"] == "hold"
    assert response.json()["tier_proposal"]["reason"] == "stale_reading"
    assert response.json()["tier_proposal"]["mode"] == "observe"
    manager_cls._instance = None


def test_chat_completions_records_agent_and_adds_fleet_headers(tmp_path, monkeypatch):
    client, store, manager_cls = _make_client(tmp_path, monkeypatch)
    calls = _patch_forward(monkeypatch)

    resp = client.post(
        "/v1/chat/completions",
        headers={
            "X-Agent-ID": "hermes-1",
            "X-Agent-Type": "hermes",
            "X-Priority": "high",
        },
        json={"model": "local-chat", "messages": [{"role": "user", "content": "hello"}]},
    )

    assert resp.status_code == 200
    assert resp.headers["x-a0-agent-id"] == "hermes-1"
    assert resp.headers["x-a0-agent-type"] == "hermes"
    assert resp.headers["x-a0-fleet-queue-depth"] == "0"
    assert resp.headers["x-a0-router-slot-id"] == "chat"
    assert resp.headers["x-selected-model"] == "chat-model"
    assert resp.headers["x-hard-ctx"] == "65536"
    assert resp.headers["x-effective-ctx"] == "45875"
    assert calls[0]["args"][0] == "http://localhost:8080/v1/chat/completions"
    # explicit non-alias model id passes through verbatim
    assert calls[0]["kwargs"]["json"]["model"] == "local-chat"
    assert store.get_agent("hermes-1")["request_count"] == 1
    assert store.request_summary()["by_status"]["completed"] == 1
    manager_cls._instance = None


def test_chat_completions_queue_full_returns_429(tmp_path, monkeypatch):
    from local_model_router.service.fleet_manager import FleetQueue

    client, store, manager_cls = _make_client(tmp_path, monkeypatch, queue=FleetQueue(max_active=0, max_queue=0))

    resp = client.post(
        "/v1/chat/completions",
        headers={"X-Agent-ID": "a0-main"},
        json={"messages": [{"role": "user", "content": "hello"}]},
    )

    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "queue_full"
    assert store.request_summary()["by_status"]["rejected"] == 1
    manager_cls._instance = None


def test_fleet_store_creates_sqlite_tables(tmp_path):
    from local_model_router.service.fleet_manager import AgentIdentity, FleetStore

    db = tmp_path / "fleet.sqlite3"
    store = FleetStore(str(db))
    request_id = store.create_request(AgentIdentity(agent_id="agent-1", agent_type="custom", priority="low"))
    store.update_request(request_id, status="completed", duration_ms=12)

    with sqlite3.connect(db) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }

    assert {"agents", "requests", "queue_events", "model_residency_snapshots"}.issubset(tables)
    assert store.request_summary()["by_status"]["completed"] == 1


def test_fleet_store_migrates_lane_fields_and_returns_latest_snapshot(tmp_path):
    from local_model_router.service.fleet_manager import AgentIdentity, FleetStore

    store = FleetStore(str(tmp_path / "fleet.sqlite3"))
    request_id = store.create_request(AgentIdentity(agent_id="agent-1"))
    store.update_request(
        request_id,
        status="completed",
        upstream_name="dmr",
        admission_lane="upstream:dmr",
    )
    store.record_model_snapshot("model_evaluation", {"schema_version": 1})

    analytics = store.routing_analytics()
    assert analytics["recent"][0]["admission_lane"] == "upstream:dmr"
    assert analytics["by_upstream"] == {"dmr": 1}
    assert store.latest_model_snapshot("model_evaluation")["payload"]["schema_version"] == 1


def test_fleet_queue_prioritizes_waiters():
    from local_model_router.service.fleet_manager import FleetQueue

    async def scenario():
        queue = FleetQueue(max_active=1, max_queue=2)
        first = await queue.acquire("normal")
        assert first.active_at_admit == 1

        order = []

        async def wait(priority, label):
            await queue.acquire(priority)
            order.append(label)
            await queue.release()

        low = asyncio.create_task(wait("low", "low"))
        await asyncio.sleep(0)
        high = asyncio.create_task(wait("high", "high"))
        await asyncio.sleep(0)
        await queue.release()
        await asyncio.gather(low, high)
        return order

    assert asyncio.run(scenario()) == ["high", "low"]


def test_fleet_queue_cancel_after_wakeup_releases_granted_lane():
    from local_model_router.service.fleet_manager import FleetQueue

    async def scenario():
        queue = FleetQueue(max_active=1, max_queue=1)
        await queue.acquire("normal")
        waiter = asyncio.create_task(queue.acquire("normal"))
        await asyncio.sleep(0)

        await queue.release()
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        else:  # pragma: no cover - regression guard
            raise AssertionError("cancelled waiter unexpectedly completed")
        return queue.snapshot()

    assert asyncio.run(scenario()) == {
        "active": 0,
        "queued": 0,
        "max_active": 1,
        "max_queue": 1,
    }


def test_fleet_status_unknown_console_input_stays_null_beside_hardware(tmp_path, monkeypatch):
    import time

    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot, GPUStats

    client, _store, manager_cls = _make_client(
        tmp_path,
        monkeypatch,
        hardware_scan=lambda: ComputeSnapshot(
            timestamp=time.time(),
            gpus=(GPUStats(0, "Test GPU", 1024, 0, 1024, 0.0, None),),
            cpu=CPUStats(5.0, 2048, 1024, 1024),
            console_input_age_ms=None,
        ),
    )

    body = client.get("/fleet/status").json()
    compute = body["compute"]

    assert compute["cpu"]["utilization_pct"] == 5.0
    assert compute["ram"]["total_mb"] == 2048
    assert compute["gpus"][0]["free_vram_mb"] == 1024
    assert compute["console_input_age_ms"] is None
    assert body["tier_proposal"]["reason"] == "input_unknown"
    assert body["tier_proposal"]["action"] == "hold"
    manager_cls._instance = None


def test_isolated_windows_fleet_status_smoke(tmp_path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("active Windows console session is required")
    from local_model_router.helpers import compute_monitor as monitor

    monkeypatch.setenv("A0_LMM_ROUTER_API_KEY", "smoke-key")
    try:
        console_session, process_session = monitor._read_windows_console_sessions()
        session_verified = monitor._sessions_verified(console_session, process_session)
    except (OSError, OverflowError, TypeError, ValueError):
        session_verified = False

    def scan():
        return monitor.ComputeSnapshot(
            timestamp=1_750_000_000.0,
            gpus=(),
            cpu=monitor.CPUStats(1.0, 1024, 512, 512),
            console_input_age_ms=monitor.query_console_input_age(),
        )

    client, _store, manager_cls = _make_client(tmp_path, monkeypatch, hardware_scan=scan)
    denied = client.get("/fleet/status")
    allowed = client.get("/fleet/status", headers={"Authorization": "Bearer smoke-key"})
    health = client.get("/health")

    assert denied.status_code == 401
    assert allowed.status_code == 200
    compute = allowed.json()["compute"]
    age = compute["console_input_age_ms"]
    assert set(compute) == {
        "available",
        "timestamp",
        "gpus",
        "cpu",
        "ram",
        "console_input_age_ms",
    }
    assert compute["cpu"]["utilization_pct"] == 1.0
    assert compute["ram"]["total_mb"] == 1024
    if session_verified:
        assert type(age) is int and age >= 0
    else:
        assert age is None
    assert "console_input_age_ms" not in health.text
    assert allowed.json()["tier_proposal"]["mode"] == "observe"
    assert allowed.json()["tier_proposal"]["action"] == "hold"
    manager_cls._instance = None


def test_fleet_status_studio_reservation_stays_a_proposal(tmp_path, monkeypatch):
    import time

    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot, GPUStats
    from local_model_router.helpers.tier_observation import Reservation

    monkeypatch.setattr(
        "local_model_router.service.routes_fleet.reservations_from_manager",
        lambda manager, slot_ids: (Reservation("studio_lease"),),
    )
    client, _store, manager_cls = _make_client(
        tmp_path,
        monkeypatch,
        hardware_scan=lambda: ComputeSnapshot(
            timestamp=time.time(),
            gpus=(GPUStats(0, "Test GPU", 24576, 1024, 20000, 5.0, 40.0),),
            cpu=CPUStats(5.0, 32768, 4096, 28672),
            console_input_age_ms=120_000,
        ),
    )

    body = client.get("/fleet/status").json()

    assert body["tier_proposal"] == {
        "action": "hold",
        "from_tier": "unknown",
        "to_tier": "unknown",
        "reason": "studio_reservation",
        "mode": "observe",
    }
    assert body["slots"][0]["model_id"] == "chat-model"
    assert body["workload_forecast"]["reason"] == "forecast_unknown"
    assert body["observation_sources"]["workload_signal"] == "absent"
    manager_cls._instance = None


def _protected_client(tmp_path, monkeypatch, hardware_scan):
    monkeypatch.setenv("A0_LMM_ROUTER_API_KEY", "tier-key")
    return _make_client(tmp_path, monkeypatch, hardware_scan=hardware_scan)


def _calm_snapshot(timestamp, age):
    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot, GPUStats

    return ComputeSnapshot(
        timestamp=timestamp,
        gpus=(GPUStats(0, "Test GPU", 24576, 1024, 20000, 5.0, 40.0),),
        cpu=CPUStats(5.0, 32768, 4096, 28672),
        console_input_age_ms=age,
    )


def test_cached_fleet_status_does_not_advance_promotion_stability(tmp_path, monkeypatch):
    import time

    from local_model_router.helpers.tier_observation import ReadyDemand

    calls = []

    def scan():
        calls.append(1)
        return _calm_snapshot(time.time(), 120_000)

    client, _store, manager_cls = _protected_client(tmp_path, monkeypatch, scan)
    ctx = client.app.state.context
    ctx.observer.set_runtime_slot("chat", model_id="chat-model", compute_tier="warm_weak")
    ctx.ready_demand_source = lambda: ReadyDemand(ready_steps=1, needs_strong=True)
    headers = {"Authorization": "Bearer tier-key"}

    assert client.get("/fleet/status").status_code == 401
    reasons = [
        client.get("/fleet/status", headers=headers).json()["tier_proposal"]["reason"]
        for _ in range(3)
    ]

    assert calls == [1]
    assert reasons == ["samples_unconfirmed", "samples_unconfirmed", "samples_unconfirmed"]
    manager_cls._instance = None


def test_protected_status_yields_for_verified_strong_foreground(tmp_path, monkeypatch):
    import time

    client, _store, manager_cls = _protected_client(
        tmp_path,
        monkeypatch,
        lambda: _calm_snapshot(time.time(), 0),
    )
    client.app.state.context.observer.set_runtime_slot(
        "chat",
        model_id="chat-model",
        compute_tier="hot_strong",
    )

    body = client.get("/fleet/status", headers={"Authorization": "Bearer tier-key"}).json()

    assert body["tier_proposal"] == {
        "action": "yield",
        "from_tier": "hot_strong",
        "to_tier": "warm_weak",
        "reason": "foreground_input",
        "mode": "observe",
    }
    assert body["slots"][0]["model_id"] == "chat-model"
    assert body["observation_sources"]["compute_tier"] == "runtime_slot"
    assert body["observation_sources"]["ready_demand"] == "absent"
    assert body["observation_sources"]["workload_signal"] == "absent"
    assert body["workload_forecast"]["reason"] == "forecast_unknown"
    manager_cls._instance = None


def test_protected_status_promotes_only_with_distinct_samples_and_demand(tmp_path, monkeypatch):
    import time

    from local_model_router.helpers.tier_observation import ReadyDemand

    monkeypatch.setattr("local_model_router.service.context._COMPUTE_CACHE_TTL_SECONDS", 0)
    calls = {"n": 0}

    def scan():
        calls["n"] += 1
        return _calm_snapshot(time.time() - (0.2 * calls["n"]), 120_000)

    client, _store, manager_cls = _protected_client(tmp_path, monkeypatch, scan)
    ctx = client.app.state.context
    ctx.observer.set_runtime_slot("chat", model_id="chat-model", compute_tier="warm_weak")
    headers = {"Authorization": "Bearer tier-key"}

    unknown = [client.get("/fleet/status", headers=headers).json()["tier_proposal"] for _ in range(3)]
    assert {item["action"] for item in unknown} == {"hold"}
    assert unknown[-1]["reason"] == "demand_unknown"

    ctx.ready_demand_source = lambda: ReadyDemand(ready_steps=1, needs_strong=True)
    promoted = client.get("/fleet/status", headers=headers).json()

    assert promoted["tier_proposal"] == {
        "action": "promote",
        "from_tier": "warm_weak",
        "to_tier": "hot_strong",
        "reason": "idle_ready",
        "mode": "observe",
    }
    assert promoted["slots"][0]["model_id"] == "chat-model"
    assert promoted["observation_sources"]["ready_demand"] == "ready_demand_source"
    assert promoted["observation_sources"]["workload_signal"] == "absent"
    assert promoted["workload_forecast"]["reason"] == "forecast_unknown"
    assert calls["n"] == 4
    manager_cls._instance = None


def test_wired_forecast_stays_a_proposal_and_absent_sources_stay_unknown(tmp_path, monkeypatch):
    import time

    from local_model_router.helpers.workload_forecast import WorkloadSample, WorkloadSignal, WorkloadStats

    now = time.time()
    client, _store, manager_cls = _protected_client(
        tmp_path,
        monkeypatch,
        lambda: _calm_snapshot(now, 120_000),
    )
    stats = WorkloadStats()
    for offset, vram in ((30, 12_000), (20, 15_000), (10, 18_000)):
        assert stats.record(
            WorkloadSample("studio", "startup", now - offset, 20, 4_000, 70, vram)
        )
    ctx = client.app.state.context
    ctx.workload_stats = stats
    ctx.workload_signal_source = lambda: WorkloadSignal(
        "studio",
        "startup",
        now,
        "intent",
        advance_notice_s=15,
    )
    headers = {"Authorization": "Bearer tier-key"}

    body = client.get("/fleet/status", headers=headers).json()

    assert body["workload_forecast"]["action"] == "prepare"
    assert body["workload_forecast"]["step"] == "stage_scoped_inputs"
    assert body["workload_forecast"]["reason"] == "headroom_drop"
    assert body["workload_forecast"]["mode"] == "observe"
    assert body["workload_forecast"]["evidence"] == "intent"
    assert body["observation_sources"] == {
        "compute_tier": "absent",
        "ready_demand": "absent",
        "studio_reservation": "absent",
        "workload_signal": "workload_signal_source",
    }
    assert body["tier_proposal"]["action"] == "hold"
    assert body["slots"][0]["model_id"] == "chat-model"
    manager_cls._instance = None


def test_protected_status_uses_simulated_studio_renderer_history(tmp_path, monkeypatch):
    import time

    from local_model_router.helpers.studio_lifecycle import StudioLifecycle, follow_renderer_lifecycle

    base = time.time()
    lifecycle = StudioLifecycle()
    for index, vram in enumerate((12_000, 15_000, 18_000)):
        prompt_id = f"prompt-{index}"
        completed_at = base - 30 + index

        def renderer(job_id, prompt_id=prompt_id, completed_at=completed_at, vram=vram):
            return {
                "prompt_id": prompt_id,
                "status_str": "success",
                "completed": True,
                "isolated": True,
                "completed_at": completed_at,
                "cpu_pct": 20,
                "ram_mb": 4_000,
                "gpu_pct": 70,
                "vram_mb": vram,
            }

        learned = follow_renderer_lifecycle(
            lifecycle,
            f"attempt-{index}",
            at=base - 40 + index,
            renderer=renderer,
        )
        assert learned["learned"] is True

    assert lifecycle.note_completion(
        "attempt-0",
        prompt_id="prompt-0",
        at=base,
        isolated=True,
        demand={"cpu_pct": 20, "ram_mb": 4_000, "gpu_pct": 70, "vram_mb": 12_000},
    ) is False
    lifecycle.note_intent("attempt-noisy", at=base - 5)
    assert lifecycle.note_completion(
        "attempt-noisy",
        prompt_id="prompt-noisy",
        at=base - 4,
        isolated=False,
        demand={"free_vram_mb": 5_000},
    ) is False
    assert lifecycle.note_intent("attempt-next", at=time.time(), advance_notice_s=15) is not None

    client, _store, manager_cls = _protected_client(
        tmp_path,
        monkeypatch,
        lambda: _calm_snapshot(time.time(), 120_000),
    )
    ctx = client.app.state.context
    ctx.workload_signal_source = lifecycle
    ctx.workload_stats = lifecycle.stats
    headers = {"Authorization": "Bearer tier-key"}

    assert client.get("/fleet/status").status_code == 401
    body = client.get("/fleet/status", headers=headers).json()

    assert body["observation_sources"]["workload_signal"] == "studio_lifecycle"
    assert body["workload_forecast"]["mode"] == "observe"
    assert body["workload_forecast"]["evidence"] == "intent"
    assert body["workload_forecast"]["phase"] == "render"
    assert body["workload_forecast"]["basis"] == "phase_history"
    assert body["workload_forecast"]["runs"] == 3
    assert body["workload_forecast"]["action"] == "prepare"
    assert body["slots"][0]["model_id"] == "chat-model"
    assert lifecycle.attribution("attempt-noisy") == "unknown"
    manager_cls._instance = None


def test_old_completion_leaves_the_newer_job_upcoming(tmp_path, monkeypatch):
    import time

    from local_model_router.helpers.studio_lifecycle import StudioLifecycle

    now = time.time()
    lifecycle = StudioLifecycle()
    lifecycle.note_intent("job-old", at=now - 5)
    lifecycle.note_intent("job-new", at=now, advance_notice_s=15)
    assert lifecycle.note_completion(
        "job-old",
        prompt_id="prompt-old",
        at=now - 4,
        isolated=True,
        demand={"cpu_pct": 20, "ram_mb": 4_000, "gpu_pct": 70, "vram_mb": 12_000},
    ) is True
    assert lifecycle() is not None
    assert lifecycle().observed_at == now

    client, _store, manager_cls = _protected_client(
        tmp_path,
        monkeypatch,
        lambda: _calm_snapshot(time.time(), 120_000),
    )
    ctx = client.app.state.context
    ctx.workload_signal_source = lifecycle
    ctx.workload_stats = lifecycle.stats
    headers = {"Authorization": "Bearer tier-key"}

    upcoming = client.get("/fleet/status", headers=headers).json()
    assert upcoming["observation_sources"]["workload_signal"] == "studio_lifecycle"
    assert upcoming["workload_forecast"]["evidence"] == "intent"
    assert upcoming["workload_forecast"]["phase"] == "render"
    assert upcoming["slots"][0]["model_id"] == "chat-model"

    assert lifecycle.note_completion(
        "job-new",
        prompt_id="prompt-new",
        at=now - 1,
        isolated=True,
        demand={"cpu_pct": 20, "ram_mb": 4_000, "gpu_pct": 70, "vram_mb": 15_000},
    ) is True
    closed = client.get("/fleet/status", headers=headers).json()
    assert closed["workload_forecast"]["reason"] == "forecast_unknown"
    assert closed["workload_forecast"]["evidence"] is None
    assert closed["observation_sources"]["workload_signal"] == "studio_lifecycle"
    manager_cls._instance = None


_STUDIO_PY = Path(
    os.environ.get("IMPERIUM_STUDIO_PY")
    or Path.home() / "ImperiumStudio" / "skill" / "imperium-studio" / "scripts" / "studio.py"
)


def test_cmd_run_boundaries_feed_isolated_fleet_status(tmp_path, monkeypatch):
    import os
    import time
    from types import SimpleNamespace

    if os.environ.get("IMPERIUM_STUDIO_CMD_RUN") != "1":
        pytest.skip("optional local Studio cmd_run integration")

    from local_model_router.helpers.studio_lifecycle import StudioLifecycle
    from local_model_router.helpers.studio_runner import load_studio_module, run_observed_template

    if not _STUDIO_PY.is_file():
        pytest.skip("active Studio checkout is not on this machine")

    studio = load_studio_module(_STUDIO_PY)
    lifecycle = StudioLifecycle()
    client, _store, manager_cls = _protected_client(
        tmp_path,
        monkeypatch,
        lambda: _calm_snapshot(time.time(), 120_000),
    )
    ctx = client.app.state.context
    ctx.workload_signal_source = lifecycle
    ctx.workload_stats = lifecycle.stats
    headers = {"Authorization": "Bearer tier-key"}
    seen: dict[str, dict] = {}
    base = time.time()

    def demand(vram: int) -> dict:
        return {"cpu_pct": 20, "ram_mb": 4_000, "gpu_pct": 70, "vram_mb": vram}

    def run(job_id: str, prompt_id: str, completed_at: float, vram: int, on_lease=None):
        return run_observed_template(
            lifecycle,
            studio,
            SimpleNamespace(name="stub", set=["prompt=hello"], image=[], timeout=1),
            job_id=job_id,
            intent_at=time.time(),
            prompt_id=prompt_id,
            completed_at=completed_at,
            isolated=True,
            demand=demand(vram),
            on_lease=on_lease,
        )

    def on_first_lease():
        seen["during"] = client.get("/fleet/status", headers=headers).json()

    first = run("attempt-0", "prompt-0", base - 30, 12_000, on_first_lease)
    assert first["intent_before_lease"] is True
    assert first["learned"] is True
    assert first["result"]["template"] == "stub"
    assert first["result"]["outputs"] == []
    during = seen["during"]
    assert during["observation_sources"]["workload_signal"] == "studio_lifecycle"
    assert during["workload_forecast"]["evidence"] == "intent"
    assert during["workload_forecast"]["phase"] == "render"
    assert during["workload_forecast"]["reason"] == "stats_unknown"
    assert during["slots"][0]["model_id"] == "chat-model"

    closed = client.get("/fleet/status", headers=headers).json()
    assert closed["workload_forecast"]["reason"] == "forecast_unknown"
    assert closed["workload_forecast"]["evidence"] is None
    assert lifecycle.stats.phase_summary("studio", "render", time.time())["runs"] == 1

    replay = run("attempt-0", "prompt-0", base - 30, 12_000)
    assert replay["learned"] is False
    assert lifecycle.stats.phase_summary("studio", "render", time.time())["runs"] == 1

    assert run("attempt-1", "prompt-1", base - 29, 15_000)["learned"] is True
    assert run("attempt-2", "prompt-2", base - 28, 18_000)["learned"] is True

    def on_later_lease():
        seen["later"] = client.get("/fleet/status", headers=headers).json()

    later_run = run("attempt-3", "prompt-3", base - 27, 18_000, on_later_lease)
    assert later_run["learned"] is True
    later = seen["later"]
    assert later["workload_forecast"]["evidence"] == "intent"
    assert later["workload_forecast"]["runs"] == 3
    assert later["workload_forecast"]["basis"] == "phase_history"
    assert later["workload_forecast"]["action"] == "prepare"
    assert later["slots"][0]["model_id"] == "chat-model"
    finished = client.get("/fleet/status", headers=headers).json()
    assert finished["workload_forecast"]["reason"] == "forecast_unknown"
    assert client.get("/fleet/status").status_code == 401
    manager_cls._instance = None


def test_cmd_run_failure_closes_that_attempt_without_an_aggregate(tmp_path, monkeypatch):
    import os
    import time
    from types import SimpleNamespace

    if os.environ.get("IMPERIUM_STUDIO_CMD_RUN") != "1":
        pytest.skip("optional local Studio cmd_run integration")

    from local_model_router.helpers.studio_lifecycle import StudioLifecycle
    from local_model_router.helpers.studio_runner import load_studio_module, run_observed_template

    if not _STUDIO_PY.is_file():
        pytest.skip("active Studio checkout is not on this machine")

    studio = load_studio_module(_STUDIO_PY)
    lifecycle = StudioLifecycle()

    def boom(_workflow, _timeout):
        raise studio.StudioError("stub renderer failed")

    raised = False
    try:
        run_observed_template(
            lifecycle,
            studio,
            SimpleNamespace(name="stub", set=["prompt=hello"], image=[], timeout=1),
            job_id="job-fail",
            intent_at=time.time(),
            prompt_id="prompt-fail",
            completed_at=time.time(),
            isolated=True,
            demand={"cpu_pct": 20, "ram_mb": 4_000, "gpu_pct": 70, "vram_mb": 12_000},
            renderer=boom,
        )
    except studio.StudioError:
        raised = True

    assert raised is True
    assert lifecycle() is None
    assert lifecycle.stats.phase_summary("studio", "render", time.time()) is None

    client, _store, manager_cls = _protected_client(
        tmp_path,
        monkeypatch,
        lambda: _calm_snapshot(time.time(), 120_000),
    )
    ctx = client.app.state.context
    ctx.workload_signal_source = lifecycle
    ctx.workload_stats = lifecycle.stats
    body = client.get("/fleet/status", headers={"Authorization": "Bearer tier-key"}).json()
    assert body["workload_forecast"]["reason"] == "forecast_unknown"
    assert body["observation_sources"]["workload_signal"] == "studio_lifecycle"
    manager_cls._instance = None


def test_workload_events_require_configured_bearer_and_reject_bad_types(tmp_path, monkeypatch):
    monkeypatch.delenv("A0_LMM_ROUTER_API_KEY", raising=False)
    open_client, _store, manager_cls = _make_client(tmp_path, monkeypatch)
    assert open_client.get("/fleet/status").status_code == 200
    denied = open_client.post(
        "/fleet/workload-events",
        json={"kind": "intent", "job_id": "job-1", "at": 1_000_000},
    )
    assert denied.status_code == 401
    assert open_client.get("/fleet/status").json()["workload_events"]["accepted"] == 0
    manager_cls._instance = None

    monkeypatch.setenv("A0_LMM_ROUTER_API_KEY", "tier-key")
    client, _store, manager_cls = _make_client(tmp_path, monkeypatch)
    headers = {"Authorization": "Bearer tier-key"}
    assert client.get("/fleet/status").status_code == 401
    missing = client.post(
        "/fleet/workload-events",
        json={"kind": "intent", "job_id": "job-1", "at": 1_000_000},
    )
    assert missing.status_code == 401
    bad_type = client.post(
        "/fleet/workload-events",
        headers=headers,
        json={"kind": "intent", "job_id": "job-1", "at": "now"},
    )
    assert bad_type.status_code == 400
    assert bad_type.json()["delivered"] is False
    assert client.get("/fleet/status", headers=headers).json()["workload_events"]["accepted"] == 0

    assert client.post(
        "/fleet/workload-events",
        headers=headers,
        json={"kind": "intent", "job_id": "job-1", "at": 1_000_000},
    ).status_code == 200
    assert client.post(
        "/fleet/workload-events",
        headers=headers,
        json={"kind": "failure", "job_id": "job-1", "at": 1_000_001},
    ).status_code == 200
    completion = client.post(
        "/fleet/workload-events",
        headers=headers,
        json={
            "kind": "completion",
            "job_id": "job-1",
            "prompt_id": "prompt-1",
            "at": 1_000_002,
            "isolated": True,
            "cpu_pct": 20,
            "ram_mb": 4000,
            "gpu_pct": 70,
            "vram_mb": 12000,
        },
    )
    assert completion.status_code == 200
    assert completion.json()["learned"] is False
    assert completion.json()["duplicate"] is True
    status = client.get("/fleet/status", headers=headers).json()
    assert status["workload_events"]["learned"] == 0
    assert status["workload_forecast"]["reason"] == "forecast_unknown"
    manager_cls._instance = None


def test_workload_events_cross_two_processes(tmp_path):
    import json
    import socket
    import subprocess
    import time
    import urllib.error
    import urllib.request

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    assert port != 9000

    script = tmp_path / "event_server.py"
    script.write_text(
        "\n".join(
            [
                "import os, sys, time",
                "repo, port, cfg, store_path, home = sys.argv[1:]",
                "sys.path.insert(0, repo)",
                "os.environ['A0_LMM_ROUTER_API_KEY'] = 'tier-key'",
                "os.environ['A0_LMM_ROUTER_ENABLE_FLEET_CONTROL'] = '0'",
                "os.environ['A0_LMM_ROUTER_HERMES_WATCHER'] = '0'",
                "from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot, GPUStats",
                "import local_model_router.service.app as appmod",
                "from local_model_router.service.fleet_manager import FleetQueue, FleetStore",
                "def scan():",
                "    return ComputeSnapshot(",
                "        timestamp=time.time(),",
                "        gpus=(GPUStats(0, 'Test GPU', 24576, 1024, 20000, 5.0, 40.0),),",
                "        cpu=CPUStats(5.0, 32768, 4096, 28672),",
                "        console_input_age_ms=120_000,",
                "    )",
                "appmod.scan_hardware = scan",
                "app = appmod.create_app(cfg, fleet_store=FleetStore(store_path), fleet_queue=FleetQueue(max_active=1, max_queue=4), setup_home=home)",
                "import uvicorn",
                "uvicorn.run(app, host='127.0.0.1', port=int(port), log_level='warning')",
                "",
            ]
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(_ROUTING_CONFIG, encoding="utf-8")
    log = tmp_path / "server.err"
    with log.open("w", encoding="utf-8") as err:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(script),
                str(REPO_ROOT),
                str(port),
                str(cfg),
                str(tmp_path / "fleet.sqlite3"),
                str(tmp_path / "home"),
            ],
            stdout=err,
            stderr=err,
        )
    base = f"http://127.0.0.1:{port}"

    def call(method: str, path: str, payload: dict | None = None, auth: bool = True):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = "Bearer tier-key"
        request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), 0.2):
                    break
            except OSError:
                if proc.poll() is not None:
                    raise AssertionError(log.read_text(encoding="utf-8"))
                time.sleep(0.1)
        else:
            raise AssertionError(log.read_text(encoding="utf-8"))

        secret = "do not store this prompt"
        denied, _ = call("POST", "/fleet/workload-events", {"kind": "intent", "job_id": "job-a"}, auth=False)
        assert denied == 401

        now = time.time()
        intent, intent_body = call(
            "POST",
            "/fleet/workload-events",
            {"kind": "intent", "job_id": "job-a", "phase": "render", "at": now, "prompt": secret},
        )
        assert intent == 200
        assert intent_body == {"ok": True, "delivered": True, "learned": False, "duplicate": False, "reason": "intent"}
        status, status_body = call("GET", "/fleet/status")
        assert status == 200
        assert status_body["observation_sources"]["workload_signal"] == "studio_lifecycle"
        assert status_body["workload_forecast"]["evidence"] == "intent"
        assert status_body["workload_events"] == {"accepted": 1, "learned": 0, "duplicates": 0}
        assert secret not in json.dumps(status_body)

        duplicate, duplicate_body = call(
            "POST",
            "/fleet/workload-events",
            {"kind": "intent", "job_id": "job-a", "at": time.time()},
        )
        assert duplicate == 200 and duplicate_body["duplicate"] is True and duplicate_body["learned"] is False

        unknown, unknown_body = call(
            "POST",
            "/fleet/workload-events",
            {
                "kind": "completion",
                "job_id": "job-a",
                "prompt_id": "prompt-a",
                "at": time.time(),
                "isolated": False,
                "prompt": secret,
            },
        )
        assert unknown == 200
        assert unknown_body["delivered"] is True and unknown_body["learned"] is False
        assert unknown_body["reason"] == "attribution_unknown"
        _status, closed = call("GET", "/fleet/status")
        assert closed["workload_forecast"]["reason"] == "forecast_unknown"
        assert closed["workload_events"]["learned"] == 0
        assert secret not in json.dumps(closed)

        measured_again, measured_again_body = call(
            "POST",
            "/fleet/workload-events",
            {
                "kind": "completion",
                "job_id": "job-a",
                "prompt_id": "prompt-a",
                "at": time.time(),
                "isolated": True,
                "cpu_pct": 20,
                "ram_mb": 4000,
                "gpu_pct": 70,
                "vram_mb": 12000,
            },
        )
        assert measured_again == 200
        assert measured_again_body["duplicate"] is True and measured_again_body["learned"] is False

        opened, opened_body = call(
            "POST",
            "/fleet/workload-events",
            {"kind": "intent", "job_id": "job-b", "at": time.time()},
        )
        assert opened == 200 and opened_body["delivered"] is True and opened_body["learned"] is False
        failed, failed_body = call(
            "POST",
            "/fleet/workload-events",
            {"kind": "failure", "job_id": "job-b", "at": time.time()},
        )
        assert failed == 200
        assert failed_body == {"ok": True, "delivered": True, "learned": False, "duplicate": False, "reason": "failure"}
        replay, replay_body = call(
            "POST",
            "/fleet/workload-events",
            {"kind": "failure", "job_id": "job-b", "at": time.time()},
        )
        assert replay == 200 and replay_body["duplicate"] is True and replay_body["learned"] is False
        _status, after_failure = call("GET", "/fleet/status")
        assert after_failure["workload_forecast"]["reason"] == "forecast_unknown"
        assert after_failure["workload_events"]["learned"] == 0

        assert call(
            "POST",
            "/fleet/workload-events",
            {"kind": "intent", "job_id": "job-c", "at": time.time()},
        )[0] == 200
        learned, learned_body = call(
            "POST",
            "/fleet/workload-events",
            {
                "kind": "completion",
                "job_id": "job-c",
                "prompt_id": "prompt-c",
                "at": time.time(),
                "isolated": True,
                "cpu_pct": 20,
                "ram_mb": 4000,
                "gpu_pct": 70,
                "vram_mb": 12000,
                "prompt": secret,
            },
        )
        assert learned == 200
        assert learned_body["delivered"] is True and learned_body["learned"] is True and learned_body["reason"] == "measured"
        repeated, repeated_body = call(
            "POST",
            "/fleet/workload-events",
            {
                "kind": "completion",
                "job_id": "job-c",
                "prompt_id": "prompt-c",
                "at": time.time(),
                "isolated": True,
                "cpu_pct": 20,
                "ram_mb": 4000,
                "gpu_pct": 70,
                "vram_mb": 18000,
            },
        )
        assert repeated == 200 and repeated_body["duplicate"] is True and repeated_body["learned"] is False

        later, later_body = call(
            "POST",
            "/fleet/workload-events",
            {"kind": "intent", "job_id": "job-d", "at": time.time()},
        )
        assert later == 200 and later_body["learned"] is False
        _status, history = call("GET", "/fleet/status")
        assert history["workload_forecast"]["evidence"] == "intent"
        assert history["workload_forecast"]["runs"] == 1
        assert history["workload_events"]["learned"] == 1
        assert history["slots"][0]["model_id"] == "chat-model"
        assert secret not in json.dumps(history)
        rejected, rejected_body = call(
            "POST",
            "/fleet/workload-events",
            {"kind": "failure", "job_id": "missing-job"},
        )
        assert rejected == 400 and rejected_body["delivered"] is False
    finally:
        proc.terminate()
        proc.wait(timeout=10)
