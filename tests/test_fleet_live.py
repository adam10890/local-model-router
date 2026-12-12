"""GET /fleet/live composes capacity, pins, and job files. No fleet and no network."""

from __future__ import annotations

import json

from starlette.testclient import TestClient

from local_model_router.service.app import create_app
from local_model_router.service.capacity import (
    context_budget,
    kv_margin,
    parse_parallel_slots,
)
from local_model_router.service.fleet_manager import AgentIdentity, FleetStore


def _async_ok():
    async def _ok(*_args, **_kwargs):
        return {"ok": True}

    return _ok()


def _app(tmp_path, monkeypatch, *, hermes_model="slot_chat", jobs=None):
    monkeypatch.delenv("A0_LMM_ROUTER_API_KEY", raising=False)
    if jobs is None:
        monkeypatch.delenv("WORKER_JOBS_DIR", raising=False)
    else:
        monkeypatch.setenv("WORKER_JOBS_DIR", str(jobs))
    monkeypatch.setattr(
        "local_model_router.helpers.smart_router.health._aiohttp_probe",
        lambda url, timeout: _async_ok(),
    )
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(
        "\n".join(
            [
                "active_slots:",
                "  - id: slot_chat",
                "    port: 8080",
                "    host: 127.0.0.1",
                "    role: chat",
                "    enabled: true",
                "  - id: utility_cpu",
                "    port: 8089",
                "    host: 127.0.0.1",
                "    role: utility",
                "    model_id: utility_cpu",
                "    enabled: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    harnesses = tmp_path / "harnesses.yaml"
    harnesses.write_text(
        "\n".join(
            [
                "harnesses:",
                "  hermes:",
                "    display_name: Hermes",
                "    kind: hermes",
                "    connections:",
                "      default:",
                f"        model: {hermes_model}",
                "  pi:",
                "    display_name: Pi",
                "    kind: pi",
                "    connections:",
                "      default:",
                "        model: slot_chat",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    store = FleetStore(str(tmp_path / "fleet.sqlite3"))
    app = create_app(
        str(cfg),
        fleet_store=store,
        harnesses_path=str(harnesses),
        upstreams_path=str(tmp_path / "upstreams.yaml"),
        apps_path=str(tmp_path / "apps.yaml"),
    )
    return app


def test_parallel_slots_drop_prompt_text():
    rows = parse_parallel_slots(
        [
            {
                "id": 0,
                "is_processing": True,
                "state": "generating",
                "prompt": "do-not-keep",
                "id_task": 9,
            },
            {"id": 1, "is_processing": False},
        ]
    )
    assert rows == [
        {"index": 0, "processing": True, "decoding": True},
        {"index": 1, "processing": False, "decoding": False},
    ]
    assert "prompt" not in json.dumps(rows)
    assert parse_parallel_slots({"slots": "nope"}) is None


def test_live_view_reports_tasks_budget_and_hermes_pin(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    member = jobs / "fanout" / "chapter" / "scene-a"
    member.mkdir(parents=True)
    (member / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "chapter-scene-a",
                "group": "chapter",
                "member": "scene-a",
                "executor": "pi",
                "state": "running",
                "created_at": "2026-12-12T12:00:00+00:00",
                "notify": "notify-field-must-not-leak",
            }
        ),
        encoding="utf-8",
    )
    (member / "brief.md").write_text(
        "# Scene A\n\nbrief-body-must-not-leak\n", encoding="utf-8"
    )
    (member / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "imperium": {
                        "apiKey": "${ROUTER_API_KEY}",
                        "models": [{"id": "local"}],
                        "headers": {"x-agent-id": "pi-scene-a"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    app = _app(tmp_path, monkeypatch, jobs=jobs)
    with TestClient(app) as client:
        monitor = app.state.context.capacity
        monitor.seed_slot(
            "slot_chat",
            total_slots=3,
            n_ctx=32768,
            active=1,
            role="chat",
            model_path="/hidden-model-dir/Qwen3.gguf",
            parallel=[
                {
                    "index": 0,
                    "processing": True,
                    "decoding": False,
                    "prompt": "do-not-keep",
                }
            ],
        )
        monitor.seed_slot(
            "utility_cpu",
            total_slots=1,
            n_ctx=8192,
            active=0,
            role="utility",
            model_path="/hidden-model-dir/utility.gguf",
        )
        monitor.reservations.reserve(
            "chapter", ["scene-a", "scene-b"], 120, agent_id="hermes"
        )
        request_id = app.state.context.store.create_request(
            AgentIdentity(agent_id="pi-scene-a", agent_type="pi")
        )
        app.state.context.store.update_request(
            request_id,
            status="running",
            slot_id="slot_chat",
            model="local",
            admission_lane="local:slot_chat",
        )
        response = client.get("/fleet/live")
        assert response.status_code == 200
        body = response.json()
        encoded = json.dumps(body)
        assert "notify-field-must-not-leak" not in encoded
        assert "brief-body-must-not-leak" not in encoded
        assert "ROUTER_API_KEY" not in encoded
        assert "hidden-model-dir" not in encoded
        assert "do-not-keep" not in encoded
        assert body["routing"]["fanout_shifts_hermes"] is False
        assert body["routing"]["reason_code"] == "hermes_not_shifted"
        hermes = body["models"]["hermes"]
        assert hermes["placement"] == "gpu"
        assert hermes["pin"] == "slot_chat"
        assert hermes["port"] == 8080
        assert hermes["model"] == "Qwen3.gguf"
        assert hermes["lane"] == "local:slot_chat"
        budget = body["allocation"]["budget"]
        assert budget["pool_tokens"] == 32768
        assert budget["margin_tokens"] == int(kv_margin(32768))
        assert budget["n_eff"] == 2
        assert budget["budget_tokens"] == context_budget(32768, 2)
        assert budget["active_reservations"] == 2
        assert {row["member"] for row in body["allocation"]["reservations"]} == {
            "scene-a",
            "scene-b",
        }
        chat = next(
            row for row in body["allocation"]["servers"] if row["id"] == "slot_chat"
        )
        assert chat["parallel_slots"] == 3
        assert chat["parallel"][0]["occupant"] == "unknown"
        assert chat["parallel"][0]["processing"] is True
        assert "prompt" not in chat["parallel"][0]
        served = {row["who"] for row in chat["serves"]}
        assert "hermes" in served
        assert "pi" in served
        worker = body["models"]["workers"][0]
        assert worker["model"] == "local"
        assert worker["lane"] == "local:slot_chat"
        assert worker["placement"] == "gpu"
        assert worker["title"] == "Scene A"
        cpu = next(
            row for row in body["allocation"]["servers"] if row["id"] == "utility_cpu"
        )
        assert cpu["port"] == 8089
        assert cpu["serves"] == []


def test_unreachable_capacity_is_not_zero(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        monitor = app.state.context.capacity
        monitor.seed_slot(
            "slot_chat",
            total_slots=3,
            n_ctx=32768,
            active=0,
            role="chat",
            model_path="Qwen3.gguf",
        )
        monitor._obs["slot_chat"].reachable = False
        monitor._obs["slot_chat"].error = "unreachable"
        body = client.get("/fleet/live").json()
        budget = body["allocation"]["budget"]
        assert budget["status"] == "unavailable"
        assert budget["pool_tokens"] is None
        assert budget["budget_tokens"] is None
        assert budget["kv_used_tokens"] is None
        assert budget["n_eff"] == 1
        chat = next(
            row for row in body["allocation"]["servers"] if row["id"] == "slot_chat"
        )
        assert chat["reachable"] is False
        assert chat["parallel_slots"] is None
        assert chat["active"] is None
        assert chat["model"] is None
        assert body["tasks"]["status"] == "missing"
        assert body["tasks"]["groups"] is None
        assert body["tasks"]["unreadable"] is None


def test_hermes_cpu_pin_is_the_utility_slot(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, hermes_model="utility_cpu")
    with TestClient(app) as client:
        monitor = app.state.context.capacity
        monitor.seed_slot(
            "utility_cpu",
            total_slots=1,
            n_ctx=8192,
            active=0,
            role="utility",
            model_path="utility.gguf",
        )
        monitor.seed_slot(
            "slot_chat",
            total_slots=3,
            n_ctx=32768,
            active=0,
            role="chat",
            model_path="Qwen3.gguf",
        )
        hermes = client.get("/fleet/live").json()["models"]["hermes"]
        assert hermes["placement"] == "cpu_utility"
        assert hermes["pin"] == "utility_cpu"
        assert hermes["port"] == 8089
        assert hermes["model"] == "utility.gguf"
        assert hermes["lane"] == "local:utility_cpu"


def test_live_requires_the_bearer_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("A0_LMM_ROUTER_API_KEY", "local-secret")
    monkeypatch.setattr(
        "local_model_router.helpers.smart_router.health._aiohttp_probe",
        lambda url, timeout: _async_ok(),
    )
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text("active_slots: []\n", encoding="utf-8")
    app = create_app(str(cfg), fleet_store=FleetStore(str(tmp_path / "auth.sqlite3")))
    with TestClient(app) as client:
        assert client.get("/fleet/live").status_code == 401
        allowed = client.get(
            "/fleet/live", headers={"Authorization": "Bearer local-secret"}
        )
        assert allowed.status_code == 200


def test_routing_reads_the_capacity_fanout_flag():
    from local_model_router.service import live_view

    for flag, code in ((True, "hermes_shifted_to_cpu_for_pi_fanout"), (False, "hermes_not_shifted")):
        budget = live_view._budget({"fanout_shifts_hermes": flag}, {})
        routing = live_view._routing(object(), {"placement": "cpu_utility"}, {"budget": budget})
        assert routing["fanout_shifts_hermes"] is flag
        assert routing["reason_code"] == code
    assert live_view._budget(None, None)["fanout_shifts_hermes"] is None
