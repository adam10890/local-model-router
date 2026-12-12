"""Pi fanout reservations move Hermes to the CPU slot and back."""

from __future__ import annotations

import aiohttp
from starlette.testclient import TestClient

from local_model_router.service.capacity import context_budget

POOL = 1_048_576


def _app(tmp_path, monkeypatch, *, cpu_up=True, context_size=32768, on_upstream=None):
    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot
    from local_model_router.helpers.llama_cpp_manager import BackendManager
    from local_model_router.service.app import create_app

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(
        f"""\
active_slots:
  - id: slot_chat
    port: 18080
    host: 127.0.0.1
    role: chat
    enabled: true
    model_id: gpu-chat
    context_size: 65536
  - id: utility_cpu
    port: 18089
    host: 127.0.0.1
    role: utility
    enabled: true
    model_id: spark-cpu
    context_size: {int(context_size)}
global:
  backend: subprocess
""",
        encoding="utf-8",
    )
    harnesses = tmp_path / "harnesses.yaml"
    harnesses.write_text(
        """\
harnesses:
  hermes:
    kind: hermes
    protocol: openai
    location: host
    connections:
      default: {model: slot_chat}
  pi:
    kind: pi
    protocol: openai
    location: host
    connections:
      default: {model: slot_chat}
""",
        encoding="utf-8",
    )
    (tmp_path / "triggers.yaml").write_text(
        "triggers:\n  enabled: true\n  studio_lease_hermes_cpu: true\n",
        encoding="utf-8",
    )
    disk_before = harnesses.read_text(encoding="utf-8")
    forwarded: list[str] = []
    bodies: list[dict] = []

    async def health_probe(url, timeout):
        if "18089" in url and not cpu_up:
            return {"ok": False}
        return {"ok": True}

    class _FakeResp:
        status = 200
        headers = {"content-type": "application/json"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self, content_type=None):
            if on_upstream is not None:
                await on_upstream()
            return {
                "id": "cmpl-1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ok"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 4,
                    "completion_tokens": 2,
                    "total_tokens": 6,
                },
            }

        def release(self):
            return None

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, url, **kwargs):
            forwarded.append(url)
            body = kwargs.get("json")
            bodies.append(body if isinstance(body, dict) else {})
            return _FakeResp()

        async def close(self):
            return None

    monkeypatch.setenv("IMPERIUM_HOME", str(tmp_path / "imperium"))
    monkeypatch.setattr(
        "local_model_router.helpers.smart_router.health._aiohttp_probe",
        health_probe,
    )
    monkeypatch.setattr(aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(
        "local_model_router.service.app.scan_hardware",
        lambda: ComputeSnapshot(
            1_750_000_000.25, (), CPUStats(25.0, 32768, 12288, 20480)
        ),
    )
    app = create_app(str(cfg), harnesses_path=harnesses)
    now = [0.0]
    app.state.context.capacity.reservations._clock = lambda: now[0]
    app.state.context.capacity.seed_slot(
        "slot_chat", total_slots=3, n_ctx=POOL, role="chat", active=0
    )
    return app, forwarded, bodies, now, harnesses, disk_before


def _chat(client, content="ping", **extra):
    body = {"model": "local", "messages": [{"role": "user", "content": content}]}
    body.update(extra)
    return client.post("/harnesses/hermes/v1/chat/completions", json=body)


def _reserve(client, members, ttl=600):
    return client.post(
        "/fleet/capacity/reservations",
        headers={"x-agent-id": "pi-fanout", "x-parallel-group": "job"},
        json={"group": "job", "members": members, "ttl_seconds": ttl},
    )


def _reasons(client):
    rows = client.get("/fleet/triggers").json()["recent_transitions"]
    return [row["reason_code"] for row in rows]


def test_fanout_moves_hermes_to_cpu_and_keeps_pi_on_the_gpu(tmp_path, monkeypatch):
    app, forwarded, _bodies, _now, harnesses, disk_before = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "slot_chat"
        solo = client.get("/fleet/capacity").json()["context_budget"]
        assert solo["budget_tokens"] == context_budget(POOL, 1)
        assert solo["fanout_shifts_hermes"] is False

        created = _reserve(client, ["a", "b"])
        assert created.status_code == 200
        assert created.json()["n_eff"] == 2
        assert created.json()["fanout_shifts_hermes"] is True
        assert created.json()["context_budget"] == context_budget(POOL, 2)

        triggers = client.get("/fleet/triggers").json()
        assert triggers["hermes_pin"] == "utility_cpu"
        assert "pi_fanout" in triggers["active_holds"]
        assert triggers["fanout_shifts_hermes"] is True
        assert (
            app.state.context.harness_profiles.resolve("pi", "default").model
            == "slot_chat"
        )
        assert harnesses.read_text(encoding="utf-8") == disk_before

        moved = _chat(client)
        assert moved.status_code == 200
        assert moved.json()["choices"][0]["message"]["content"] == "ok"
        assert "18089" in forwarded[-1]
        assert "pi_fanout" in moved.headers.get("x-a0-router-trigger-holds", "")
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None


def test_last_release_waits_out_cooldown_then_restores_full_window(
    tmp_path, monkeypatch
):
    app, forwarded, _bodies, now, _harnesses, _disk = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        _reserve(client, ["a", "b"])
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        client.delete("/fleet/capacity/reservations/job/a")
        now[0] = 0
        client.delete("/fleet/capacity/reservations/job/b")
        mid = client.get("/fleet/capacity").json()["context_budget"]
        assert mid["active_reservations"] == 0
        assert mid["budget_tokens"] == context_budget(POOL, 1)
        assert mid["fanout_shifts_hermes"] is True
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        assert "hermes_restored_to_gpu_after_pi_fanout" not in _reasons(client)

        now[0] = 29
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        now[0] = 30
        restored = _chat(client)
        assert restored.status_code == 200
        assert "18080" in forwarded[-1]
        after = client.get("/fleet/triggers").json()
        assert after["hermes_pin"] == "slot_chat"
        assert "pi_fanout" not in after["active_holds"]
        assert after["fanout_shifts_hermes"] is False
        budget = client.get("/fleet/capacity").json()["context_budget"]
        assert budget["n_eff"] == 1
        assert budget["budget_tokens"] == context_budget(POOL, 1)
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None


def test_rapid_reserve_and_release_does_not_flap_the_pin(tmp_path, monkeypatch):
    app, _forwarded, _bodies, now, _harnesses, _disk = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        _reserve(client, ["a"])
        client.delete("/fleet/capacity/reservations/job/a")
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        now[0] = 1
        again = _reserve(client, ["a"])
        assert again.json()["fanout_shifts_hermes"] is True
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        assert _reasons(client).count("hermes_shifted_to_cpu_for_pi_fanout") == 1
        assert "hermes_restored_to_gpu_after_pi_fanout" not in _reasons(client)
        client.delete("/fleet/capacity/reservations/job/a")
        now[0] = 1 + 30
        _chat(client)
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "slot_chat"
        assert _reasons(client).count("hermes_restored_to_gpu_after_pi_fanout") == 1
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None


def test_expired_reservation_restores_hermes_after_cooldown(tmp_path, monkeypatch):
    app, forwarded, _bodies, now, _harnesses, _disk = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = _reserve(client, ["a"], ttl=10)
        assert created.status_code == 200
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        now[0] = 10
        expired = client.get("/fleet/capacity").json()["context_budget"]
        assert expired["active_reservations"] == 0
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        now[0] = 40
        _chat(client)
        assert "18080" in forwarded[-1]
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "slot_chat"
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None


def test_inflight_hermes_reply_finishes_on_the_gpu_slot(tmp_path, monkeypatch):
    state = {}

    async def shift_during_reply():
        if state.get("done"):
            return
        state["done"] = True
        ctx = state["app"].state.context
        ctx.capacity.reservations.reserve("job", ["a", "b"], 600, now=0)
        await ctx.triggers.reconcile_fanout(ctx)

    app, forwarded, _bodies, _now, _harnesses, _disk = _app(
        tmp_path, monkeypatch, on_upstream=shift_during_reply
    )
    state["app"] = app
    with TestClient(app) as client:
        first = _chat(client, "in flight")
        assert first.status_code == 200
        assert first.json()["choices"][0]["message"]["content"] == "ok"
        assert "18080" in forwarded[0]
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
        second = _chat(client, "next")
        assert second.status_code == 200
        assert "18089" in forwarded[1]
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None


def test_cpu_window_is_published_and_overflow_is_rejected_or_capped(
    tmp_path, monkeypatch
):
    app, forwarded, bodies, _now, _harnesses, _disk = _app(
        tmp_path, monkeypatch, context_size=300
    )
    with TestClient(app) as client:
        _reserve(client, ["a"])
        app.state.context.capacity.seed_slot(
            "utility_cpu", n_ctx=256, role="utility", context_size=300
        )
        listed = client.get("/harnesses/hermes/v1/models").json()["data"]
        local = next(row for row in listed if row["id"] == "local")
        assert local["context_size"] == 256
        assert local["meta"]["effective_n_ctx"] == 256
        assert local["meta"]["context_source"] == "cpu_slot"

        before = len(forwarded)
        rejected = _chat(client, "a" * 768)
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "cpu_context_exceeded"
        assert "a" * 20 not in rejected.text
        assert len(forwarded) == before

        capped = _chat(client, "hello", max_tokens=10000)
        assert capped.status_code == 200
        assert capped.headers.get("x-a0-router-cpu-context-capped") == "1"
        assert bodies[-1]["max_tokens"] == 256 - (len("hello") // 3)
        assert "18089" in forwarded[-1]
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None


def test_unhealthy_cpu_keeps_hermes_on_gpu_and_counts_the_seat(tmp_path, monkeypatch):
    app, forwarded, _bodies, _now, _harnesses, _disk = _app(
        tmp_path, monkeypatch, cpu_up=False
    )
    with TestClient(app) as client:
        created = _reserve(client, ["a", "b"])
        assert created.status_code == 200
        assert created.json()["n_eff"] == 3
        assert created.json()["context_budget"] == context_budget(POOL, 3)
        assert created.json()["fanout_shifts_hermes"] is False
        triggers = client.get("/fleet/triggers").json()
        assert triggers["hermes_pin"] == "slot_chat"
        assert "pi_fanout" in triggers["active_holds"]
        assert triggers["last_warning"] == "trigger_cpu_standby_unavailable"
        stayed = _chat(client)
        assert stayed.status_code == 200
        assert "18080" in forwarded[-1]
        solo = client.get("/fleet/capacity").json()["context_budget"]
        assert solo["budget_tokens"] == context_budget(POOL, 3)
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None
