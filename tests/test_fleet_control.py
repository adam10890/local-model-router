"""Tests for the opt-in fleet lifecycle control endpoints.

Hermetic: no Docker daemon, no llama.cpp processes. BackendManager
lifecycle methods are stubbed; only the gating, auth, and payload
mapping are exercised for real.
"""
from __future__ import annotations

from starlette.testclient import TestClient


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


def _make_app(tmp_path, monkeypatch, *, control=False, api_key=None, backend="remote"):
    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot
    from local_model_router.helpers.llama_cpp_manager import BackendManager
    from local_model_router.service.app import create_app

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(_ROUTING_CONFIG.replace("backend: remote", f"backend: {backend}"), encoding="utf-8")

    async def health_probe(url, timeout):
        return {"ok": True}

    monkeypatch.setattr(
        "local_model_router.helpers.smart_router.health._aiohttp_probe",
        health_probe,
    )
    monkeypatch.setattr(
        "local_model_router.service.app.scan_hardware",
        lambda: ComputeSnapshot(1_750_000_000.25, (), CPUStats(25.0, 32768, 12288, 20480)),
    )

    if control:
        monkeypatch.setenv("A0_LMM_ROUTER_ENABLE_FLEET_CONTROL", "1")
    else:
        monkeypatch.delenv("A0_LMM_ROUTER_ENABLE_FLEET_CONTROL", raising=False)
    if api_key is not None:
        monkeypatch.setenv("A0_LMM_ROUTER_API_KEY", api_key)
    else:
        monkeypatch.delenv("A0_LMM_ROUTER_API_KEY", raising=False)

    return TestClient(create_app(str(cfg))), BackendManager


def test_fleet_control_disabled_by_default(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=False)

    for path in ("/fleet/slots/chat/start", "/fleet/slots/chat/stop", "/fleet/start", "/fleet/stop"):
        resp = client.post(path)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "fleet_control_disabled"
    manager_cls._instance = None


def test_fleet_status_reports_control_block(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=False)
    body = client.get("/fleet/status").json()
    assert body["fleet_control"] == {
        "enabled": False,
        "backend": "remote",
        "supports_start_stop": False,
    }
    assert body["docker_socket_enabled"] is False
    manager_cls._instance = None

    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True)
    body = client.get("/fleet/status").json()
    assert body["fleet_control"] == {
        "enabled": True,
        "backend": "remote",
        "supports_start_stop": False,
    }
    # remote backend never touches the docker socket, even with control on
    assert body["docker_socket_enabled"] is False
    manager_cls._instance = None


def test_fleet_status_includes_safe_managed_runtime(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    async def fake_status(self):
        return {
            "chat": {
                "running": False,
                "healthy": False,
                "failure_code": "process_exited",
                "exit_code": 17,
                "restart_count": 1,
                "uptime_s": 3.5,
                "pid": 1234,
                "error": "not exposed",
            }
        }

    monkeypatch.setattr(manager_cls, "status", fake_status)
    manager_cls._instance = object.__new__(manager_cls)

    runtime = client.get("/fleet/status").json()["slots"][0]["runtime"]

    assert runtime == {
        "running": False,
        "healthy": False,
        "failure_code": "process_exited",
        "exit_code": 17,
        "restart_count": 1,
        "uptime_s": 3.5,
    }
    manager_cls._instance = None


def test_start_slot_delegates_to_backend_manager(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    calls = []

    async def fake_start(self, name):
        calls.append(name)
        return {
            "name": name,
            "running": True,
            "healthy": True,
            "port": 8080,
            "host": "localhost",
            "container_id": None,
            "pid": None,
            "error": None,
        }

    monkeypatch.setattr(manager_cls, "start_slot", fake_start)

    resp = client.post("/fleet/slots/chat/start")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["action"] == "start"
    assert body["slot"] == "chat"
    assert body["backend"] == "subprocess"
    assert calls == ["chat"]
    manager_cls._instance = None


def test_start_unknown_slot_returns_404(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    resp = client.post("/fleet/slots/no-such-slot/start")

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "unknown_slot"
    manager_cls._instance = None


def test_stop_slot_delegates_and_reports(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    async def fake_stop(self, name):
        return True

    monkeypatch.setattr(manager_cls, "stop_slot", fake_stop)

    resp = client.post("/fleet/slots/utility/stop")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["action"] == "stop"
    assert body["slot"] == "utility"

    resp = client.post("/fleet/slots/no-such-slot/stop")
    assert resp.status_code == 404
    manager_cls._instance = None


def test_auto_backend_uses_one_resolved_manager_for_routing_and_control(
    tmp_path, monkeypatch
):
    client, manager_cls = _make_app(
        tmp_path, monkeypatch, control=True, backend="auto"
    )

    status = client.get("/fleet/status").json()["fleet_control"]

    assert client.app.state.backend_manager is manager_cls._instance
    assert client.app.state.backend_manager.backend_type == "subprocess"
    assert status == {
        "enabled": True,
        "backend": "subprocess",
        "supports_start_stop": True,
    }
    manager_cls._instance = None


def test_start_slot_failure_returns_backend_code(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    async def fake_start(self, name):
        return {
            "name": name,
            "running": False,
            "healthy": False,
            "error": "occupied",
            "failure_code": "port_in_use",
        }

    monkeypatch.setattr(manager_cls, "start_slot", fake_start)

    resp = client.post("/fleet/slots/chat/start")

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "port_in_use"
    manager_cls._instance = None


def test_stop_slot_failure_returns_stable_error(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    async def fake_stop(self, name):
        return False

    monkeypatch.setattr(manager_cls, "stop_slot", fake_stop)

    resp = client.post("/fleet/slots/utility/stop")

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "slot_stop_failed"
    manager_cls._instance = None
def test_start_all_delegates_to_backend_manager(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    async def fake_start_all(self):
        return {
            "chat": {"running": True, "healthy": True, "port": 8080, "error": None},
            "utility": {"running": True, "healthy": True, "port": 8088, "error": None},
        }

    monkeypatch.setattr(manager_cls, "start_all", fake_start_all)

    resp = client.post("/fleet/start")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["action"] == "start_all"
    assert set(body["results"]) == {"chat", "utility"}
    assert body["failures"] == {}
    manager_cls._instance = None


def test_start_all_preserves_per_slot_results_when_one_slot_fails(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    async def fake_start_all(self):
        return {
            "chat": {"running": True, "healthy": True, "error": None},
            "utility": {
                "running": False,
                "healthy": False,
                "error": "busy",
                "failure_code": "slot_operation_in_progress",
            },
        }

    monkeypatch.setattr(manager_cls, "start_all", fake_start_all)

    response = client.post("/fleet/start")

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert set(response.json()["results"]) == {"chat", "utility"}
    assert response.json()["failures"] == {
        "utility": "slot_operation_in_progress"
    }
    manager_cls._instance = None


def test_stop_all_preserves_per_slot_results_when_one_slot_is_busy(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True, backend="subprocess")

    async def fake_stop_all(self):
        return {"chat": True, "utility": False}

    monkeypatch.setattr(manager_cls, "stop_all", fake_stop_all)
    monkeypatch.setattr(
        manager_cls,
        "slot_operation_snapshot",
        lambda _self, name: {"phase": "loading" if name == "utility" else "idle"},
    )

    response = client.post("/fleet/stop")

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert response.json()["results"] == {"chat": True, "utility": False}
    assert response.json()["failures"] == {
        "utility": "slot_operation_in_progress"
    }
    manager_cls._instance = None


def test_control_requires_bearer_token_when_api_key_configured(tmp_path, monkeypatch):
    client, manager_cls = _make_app(
        tmp_path,
        monkeypatch,
        control=True,
        api_key="local-secret",
        backend="subprocess",
    )

    resp = client.post("/fleet/slots/chat/start")
    assert resp.status_code == 401

    async def fake_start(self, name):
        return {"name": name, "running": True, "healthy": True, "port": 8080,
                "host": "localhost", "container_id": None, "pid": None, "error": None}

    monkeypatch.setattr(manager_cls, "start_slot", fake_start)
    resp = client.post(
        "/fleet/slots/chat/start",
        headers={"Authorization": "Bearer local-secret"},
    )
    assert resp.status_code == 200
    manager_cls._instance = None


def test_remote_backend_rejects_lifecycle_actions_without_startup_probe(tmp_path, monkeypatch):
    client, manager_cls = _make_app(tmp_path, monkeypatch, control=True)

    for path in ("/fleet/slots/chat/start", "/fleet/slots/chat/stop", "/fleet/start", "/fleet/stop"):
        resp = client.post(path)
        assert resp.status_code == 409, path
        assert resp.json()["error"]["code"] == "remote_backend_unmanaged"
    assert manager_cls._instance is None


def test_fleet_mode_keeps_agent_zero_main_and_utility_on_gpu_and_hermes_on_cpu_standby(
    tmp_path, monkeypatch
):
    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot
    from local_model_router.helpers.llama_cpp_manager import BackendManager
    from local_model_router.service.app import create_app

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(
        """\
active_slots:
  - id: slot_chat
    port: 8080
    host: 127.0.0.1
    role: chat
    enabled: true
    model_id: gpu-chat
    context_size: 65536
  - id: utility_cpu
    port: 8089
    host: 127.0.0.1
    role: utility
    enabled: true
    model_id: spark-cpu
    context_size: 32768
global:
  backend: subprocess
""",
        encoding="utf-8",
    )
    harnesses_path = tmp_path / "harnesses.yaml"
    harnesses_path.write_text(
        """\
harnesses:
  hermes:
    kind: hermes
    protocol: openai
    location: host
    connections:
      default: {model: slot_chat}
  agent_zero:
    kind: agent_zero
    protocol: openai
    location: docker
    connections:
      chat: {model: slot_chat}
      utility: {model: utility_cpu}
      uncensored_strong: {model: slot_chat}
""",
        encoding="utf-8",
    )

    started_slots: list[str] = []

    async def fake_start(self, name):
        started_slots.append(name)
        return {
            "name": name,
            "running": True,
            "healthy": True,
            "port": 8089,
            "host": "127.0.0.1",
            "container_id": None,
            "pid": 1234,
            "error": None,
        }

    monkeypatch.setenv("A0_LMM_ROUTER_ENABLE_FLEET_CONTROL", "1")
    monkeypatch.setenv("IMPERIUM_HOME", str(tmp_path / "imperium"))
    monkeypatch.setattr(BackendManager, "start_slot", fake_start)
    monkeypatch.setattr(
        "local_model_router.service.app.scan_hardware",
        lambda: ComputeSnapshot(1_750_000_000.25, (), CPUStats(25.0, 32768, 12288, 20480)),
    )

    client = TestClient(create_app(str(cfg), harnesses_path=harnesses_path))
    try:
        swap = client.post("/fleet/mode", json={"mode": "a0_uncensored_strong"})
        assert swap.status_code == 200
        body = swap.json()
        assert "utility_cpu" in started_slots
        assert body["hermes_pin"] == "utility_cpu"
        assert body["agent_zero_pins"] == {
            "chat": "slot_chat",
            "utility": "slot_chat",
            "uncensored_strong": "slot_chat",
        }

        back = client.post("/fleet/mode", json={"mode": "balanced"})
        assert back.status_code == 200
        back_body = back.json()
        assert back_body["hermes_pin"] == "slot_chat"
        assert back_body["agent_zero_pins"] == {
            "chat": "slot_chat",
            "utility": "slot_chat",
            "uncensored_strong": "slot_chat",
        }
    finally:
        BackendManager._instance = None


def test_agent_zero_inference_triggers_hermes_cpu_shift_and_idle_restore(tmp_path, monkeypatch):
    import aiohttp
    from local_model_router.helpers.compute_monitor import CPUStats, ComputeSnapshot
    from local_model_router.helpers.llama_cpp_manager import BackendManager
    from local_model_router.service.app import create_app

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(
        """\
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
    context_size: 32768
global:
  backend: subprocess
""",
        encoding="utf-8",
    )
    (tmp_path / "triggers.yaml").write_text(
        """\
triggers:
  enabled: true
  agent_zero_auto_shift: true
  agent_zero_idle_ttl_seconds: 5
  studio_lease_hermes_cpu: true
""",
        encoding="utf-8",
    )
    harnesses_path = tmp_path / "harnesses.yaml"
    harnesses_path.write_text(
        """\
harnesses:
  hermes:
    kind: hermes
    protocol: openai
    location: host
    connections:
      default: {model: slot_chat}
  agent_zero:
    kind: agent_zero
    protocol: openai
    location: docker
    connections:
      chat: {model: slot_chat}
      utility: {model: slot_chat}
""",
        encoding="utf-8",
    )

    cpu_healthy = {"ok": True}
    forwarded_urls: list[str] = []

    async def health_probe(url, timeout):
        if "18089" in url and not cpu_healthy["ok"]:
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
            return {
                "id": "cmpl-1",
                "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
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
            forwarded_urls.append(url)
            return _FakeResp()

        async def close(self):
            return None

    stopped_slots: list[tuple[str, str | None]] = []

    async def fake_start(self, name):
        if name == "utility_cpu" and not cpu_healthy["ok"]:
            return {"name": name, "running": False, "healthy": False, "error": "cpu down"}
        return {"name": name, "running": True, "healthy": True, "port": 18089, "host": "127.0.0.1", "error": None}

    async def fake_stop(self, name, reason=None):
        stopped_slots.append((name, reason))
        return True

    monkeypatch.setenv("A0_LMM_ROUTER_ENABLE_FLEET_CONTROL", "1")
    monkeypatch.setenv("IMPERIUM_HOME", str(tmp_path / "imperium"))
    monkeypatch.setattr("local_model_router.helpers.smart_router.health._aiohttp_probe", health_probe)
    monkeypatch.setattr(aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(BackendManager, "start_slot", fake_start)
    monkeypatch.setattr(BackendManager, "stop_slot", fake_stop)
    monkeypatch.setattr(
        "local_model_router.service.app.scan_hardware",
        lambda: ComputeSnapshot(1_750_000_000.25, (), CPUStats(25.0, 32768, 12288, 20480)),
    )

    app = create_app(str(cfg), harnesses_path=harnesses_path)
    client = TestClient(app)
    try:
        # 1. Polling /models on Agent Zero must NOT falsely shift Hermes off GPU
        assert client.get("/harnesses/agent_zero/chat/v1/models").status_code == 200
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "slot_chat"

        # 2. Real Agent Zero inference triggers Hermes -> utility_cpu immediately
        a0_resp = client.post(
            "/harnesses/agent_zero/utility/v1/chat/completions",
            json={"model": "local", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert a0_resp.status_code == 200
        assert "18080" in forwarded_urls[-1]
        snap = client.get("/fleet/triggers").json()
        assert snap["hermes_pin"] == "utility_cpu"
        assert "agent_zero_active" in snap["active_holds"]
        assert snap["active_agent_zero_requests"] == 0

        # 3. Hermes turn while A0 hold is active routes to CPU standby (18089)
        h_resp = client.post(
            "/harnesses/hermes/v1/chat/completions",
            json={"model": "local", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert h_resp.status_code == 200
        assert "18089" in forwarded_urls[-1]
        assert "agent_zero_active" in h_resp.headers.get("x-a0-router-trigger-holds", "")

        # 4. In-flight A0 request prevents premature idle expiry even past TTL
        triggers = app.state.context.triggers
        triggers._active_a0_requests = 1
        triggers._last_a0_activity_mono -= 60.0
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"

        # 5. Once in-flight A0 request completes and TTL elapses, Hermes snaps back to GPU
        triggers._active_a0_requests = 0
        triggers._last_a0_activity_mono -= 60.0
        h_restored = client.post(
            "/harnesses/hermes/v1/chat/completions",
            json={"model": "local", "messages": [{"role": "user", "content": "back"}]},
        )
        assert h_restored.status_code == 200
        assert "18080" in forwarded_urls[-1]
        assert client.get("/fleet/triggers").json()["hermes_pin"] == "slot_chat"

        # 6. Edge case: if utility_cpu is unhealthy, fail-safe keeps Hermes on GPU
        cpu_healthy["ok"] = False
        a0_fail_safe = client.post(
            "/harnesses/agent_zero/chat/v1/chat/completions",
            json={"model": "local", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert a0_fail_safe.status_code == 200
        snap_fs = client.get("/fleet/triggers").json()
        assert snap_fs["hermes_pin"] == "slot_chat"
        assert snap_fs["last_warning"] is not None
        cpu_healthy["ok"] = True
        client.post("/fleet/triggers/event", json={"event": "harness_deactivate", "harness": "agent_zero"})

        # 7. Explicit gaming trigger stops GPU slot and shifts Hermes -> CPU; deactivate restores
        game_on = client.post("/fleet/triggers/event", json={"event": "harness_activate", "harness": "gaming"})
        assert game_on.status_code == 200
        assert game_on.json()["hermes_pin"] == "utility_cpu"
        assert ("slot_chat", "gaming_mode") in stopped_slots

        game_off = client.post("/fleet/triggers/event", json={"event": "harness_deactivate", "harness": "gaming"})
        assert game_off.status_code == 200
        assert game_off.json()["hermes_pin"] == "slot_chat"
    finally:
        BackendManager._instance = None
