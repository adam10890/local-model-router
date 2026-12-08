"""Hermetic regression for Hermes-to-Imperium generic profile flags and reasoning_effort handling."""
from __future__ import annotations

import json
import textwrap
from typing import Any

import aiohttp
import pytest
import yaml
from starlette.testclient import TestClient

from local_model_router.helpers.llama_cpp_manager import BackendManager
from local_model_router.service.app import create_app
from local_model_router.service.fleet_manager import FleetQueue, FleetStore

BONSAI_SUPPORTED_EFFORTS = ("xhigh", "medium", "low")

TOOLS_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "ping_check",
            "description": "Synthetic tool call probe.",
            "parameters": {
                "type": "object",
                "properties": {"status": {"type": "string"}},
                "required": ["status"],
            },
        },
    }
]


def _write(path, text: str) -> str:
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return str(path)


def _bonsai_jinja_error(effort: str) -> dict[str, Any]:
    return {
        "error": {
            "code": 500,
            "type": "server_error",
            "message": (
                "\n------------\n"
                "While executing CallExpression at line 49, column 28 in source:\n"
                "...', 'low') %}\n"
                "        {{- raise_exception('Unexpected reasoning effort ' ~ reason...\n"
                "                                           ^\n"
                f"Error: Jinja Exception: Unexpected reasoning effort {effort}. "
                "Supported types are xhigh (default), medium, and low."
            ),
        }
    }


class _FakeContent:
    async def iter_chunked(self, _size: int):
        yield b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":null}]}\n\n'
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        yield b"data: [DONE]\n\n"


class _FakeResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._body = body
        self.content = _FakeContent()

    def __await__(self):
        async def _coro():
            return self

        return _coro().__await__()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, content_type=None) -> dict[str, Any]:
        return self._body

    async def text(self) -> str:
        return json.dumps(self._body)

    def release(self) -> None:
        return None


def _patch_backends(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    class Session:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def post(self, url: str, *_args, **kwargs):
            payload = dict(kwargs.get("json") or {})
            calls.append((url, payload))
            if url == "http://localhost:18888/v1/chat/completions":
                effort = payload.get("reasoning_effort", "medium")
                if effort != "none" and effort not in BONSAI_SUPPORTED_EFFORTS:
                    return _FakeResponse(500, _bonsai_jinja_error(str(effort)))
                if payload.get("tools"):
                    message: dict[str, Any] = {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "checked",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "ping_check", "arguments": '{"status":"ok"}'},
                            }
                        ],
                    }
                    finish_reason = "tool_calls"
                else:
                    message = {"role": "assistant", "content": "OK", "reasoning_content": "checked"}
                    finish_reason = "stop"
                return _FakeResponse(
                    200,
                    {
                        "id": "chatcmpl-bonsai",
                        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                        "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
                    },
                )
            if url == "http://cloud.invalid/v1/chat/completions":
                return _FakeResponse(
                    200,
                    {
                        "id": "chatcmpl-cloud",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                    },
                )
            raise AssertionError(f"Unexpected fallback POST to {url}")

        async def close(self) -> None:
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    return calls


def _bonsai_app(tmp_path, monkeypatch, *, declare_efforts: bool = True, loaded_profile: str = "local"):
    BackendManager._instance = None
    monkeypatch.setenv("A0_LMM_ROUTER_ENABLE_FLEET_CONTROL", "1")
    monkeypatch.setenv("CLOUD_API_KEY", "test-cloud-key")
    monkeypatch.delenv("A0_LMM_ROUTER_API_KEY", raising=False)

    bonsai_gguf = tmp_path / "Ternary-Bonsai-2.5-27B-Q2_0.gguf"
    bonsai_gguf.touch()
    qwen_gguf = tmp_path / "Qwen3.8-27B-OBLITERATED-Q4_K_M.gguf"
    qwen_gguf.touch()
    live_model_id = (
        "Ternary-Bonsai-2.5-27B-Q2_0"
        if loaded_profile == "local"
        else "Qwen3.8-27B-OBLITERATED-Q4_K_M"
    )
    active_gguf = bonsai_gguf if loaded_profile == "local" else qwen_gguf
    fleet = _write(
        tmp_path / "llama_cpp_servers.yaml",
        f"""
        active_slots:
          - id: slot_chat
            host: localhost
            port: 18888
            role: chat
            enabled: true
            hermes_gpu_profile: local
            model_id: {live_model_id}
            model_path: {active_gguf.as_posix()}
            context_size: 131072
            supports_tools: true
            supports_vision: false
            supports_json_mode: true
          - id: utility_cpu
            host: localhost
            port: 18889
            role: utility
            enabled: true
            model_id: qwen3.5-9b
            gpu_layers: 0
            supports_tools: true
        global:
          backend: subprocess
          auto_restart: false
        """,
    )
    local_profile: dict[str, Any] = {
        "model_path": str(bonsai_gguf),
        "context_size": 131072,
        "default_max_tokens": 16384,
        "supports_tools": True,
        "supports_vision": False,
        "supports_json_mode": True,
        "extra_args": ["--chat-template-kwargs", '{"reasoning_effort":"medium"}'],
    }
    uncensored_profile: dict[str, Any] = {
        "model_path": str(qwen_gguf),
        "context_size": 131072,
        "supports_tools": True,
        "supports_vision": False,
        "supports_json_mode": True,
        "extra_args": ["--reasoning", "off"],
    }
    if declare_efforts:
        local_profile["supported_reasoning_efforts"] = ["low", "medium", "xhigh"]
        uncensored_profile["supported_reasoning_efforts"] = ["none"]
    (tmp_path / "hermes_gpu_profiles.yaml").write_text(
        yaml.safe_dump(
            {
                "slot_id": "slot_chat",
                "default_profile": "local",
                "hermes_home": str(tmp_path / "hermes"),
                "profiles": {
                    "local": local_profile,
                    "uncensored": uncensored_profile,
                },
            }
        ),
        encoding="utf-8",
    )
    harnesses = _write(
        tmp_path / "harnesses.yaml",
        """
        harnesses:
          hermes:
            display_name: Hermes
            kind: hermes
            protocol: openai
            location: host
            connections:
              default: {model: slot_chat}
        """,
    )
    upstreams = _write(
        tmp_path / "upstreams.yaml",
        """
        upstreams:
          - name: cloud
            type: openai_compatible
            base_url: http://cloud.invalid/v1
            api_key_env: CLOUD_API_KEY
            enabled: true
            capabilities: [chat, tools]
            models: [remote-chat]
        """,
    )

    async def health_probe(_url, _timeout):
        return {"ok": True}

    monkeypatch.setattr("local_model_router.helpers.smart_router.health._aiohttp_probe", health_probe)
    queue = FleetQueue(max_active=1, max_queue=2)
    store = FleetStore(":memory:")
    app = create_app(
        fleet,
        upstreams_path=upstreams,
        harnesses_path=harnesses,
        setup_home=str(tmp_path / "imperium"),
        fleet_queue=queue,
        fleet_store=store,
    )
    watcher = app.state.hermes_watcher

    async def no_refresh(**_kwargs):
        return "idle"

    watcher.refresh_desired = no_refresh
    watcher.desired = loaded_profile
    watcher.loaded = loaded_profile
    watcher.pin(live_model_id)
    return app, BackendManager._instance, queue, store


def test_hermes_models_endpoint_exposes_generic_flags_and_running_models_without_ornith(
    tmp_path, monkeypatch
):
    app, _manager, _queue, _store = _bonsai_app(tmp_path, monkeypatch)
    response = TestClient(app).get("/harnesses/hermes/v1/models")
    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert "ornith" not in ids
    assert ids == ["local", "uncensored", "Ternary-Bonsai-2.5-27B-Q2_0", "qwen3.5-9b"]


@pytest.mark.parametrize("with_tools", [False, True], ids=["chat", "tool-call"])
def test_hermes_bonsai_route_clamps_unsupported_max_to_xhigh_and_preserves_other_providers(
    tmp_path, monkeypatch, with_tools: bool
):
    app, manager, queue, _store = _bonsai_app(tmp_path, monkeypatch, declare_efforts=True)
    calls = _patch_backends(monkeypatch)
    client = TestClient(app)

    body: dict[str, Any] = {
        "model": "local",
        "messages": [{"role": "user", "content": "Check status."}],
        "reasoning_effort": "max",
    }
    if with_tools:
        body["tools"] = TOOLS_SPEC
        body["tool_choice"] = "auto"

    response = client.post("/harnesses/hermes/v1/chat/completions", json=body)
    cloud_resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "cloud/remote-chat",
            "messages": [{"role": "user", "content": "Reply OK."}],
            "reasoning_effort": "max",
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["x-a0-router-resolved-model"] == "Ternary-Bonsai-2.5-27B-Q2_0"
    assert response.headers["x-a0-router-reasoning-effort-clamped"] == "max->xhigh"
    if with_tools:
        assert response.json()["choices"][0]["finish_reason"] == "tool_calls"
    assert cloud_resp.status_code == 200, cloud_resp.text
    assert calls[0][0] == "http://localhost:18888/v1/chat/completions"
    assert calls[0][1]["reasoning_effort"] == "xhigh"
    assert calls[1][0] == "http://cloud.invalid/v1/chat/completions"
    assert calls[1][1]["reasoning_effort"] == "max"
    assert manager.slot_operation_snapshot("slot_chat")["active_requests"] == 0
    assert queue.snapshot()["active"] == 0


def test_hermes_uncensored_profile_infers_none_from_reasoning_off_without_yaml_override(
    tmp_path, monkeypatch
):
    app, _manager, _queue, _store = _bonsai_app(
        tmp_path, monkeypatch, declare_efforts=False, loaded_profile="uncensored"
    )
    calls = _patch_backends(monkeypatch)
    response = TestClient(app).post(
        "/harnesses/hermes/v1/chat/completions",
        json={
            "model": "uncensored",
            "messages": [{"role": "user", "content": "Check status."}],
            "reasoning_effort": "max",
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["x-a0-router-reasoning-effort-clamped"] == "max->none"
    assert calls[0][1]["reasoning_effort"] == "none"


def test_auto_infers_supported_efforts_from_jinja_template_without_yaml_list(tmp_path, monkeypatch):
    app, _manager, _queue, _store = _bonsai_app(tmp_path, monkeypatch, declare_efforts=False)
    jinja_file = tmp_path / "bonsai.jinja"
    jinja_file.write_text(
        "{% if reasoning_effort not in ('xhigh', 'medium', 'low') %}{{ raise_exception('bad') }}{% endif %}",
        encoding="utf-8",
    )
    app.state.context.gpu_cfg.profiles["local"]["chat_template_path"] = str(jinja_file)
    calls = _patch_backends(monkeypatch)
    response = TestClient(app).post(
        "/harnesses/hermes/v1/chat/completions",
        json={
            "model": "local",
            "messages": [{"role": "user", "content": "Check status."}],
            "reasoning_effort": "max",
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["x-a0-router-reasoning-effort-clamped"] == "max->xhigh"
    assert calls[0][1]["reasoning_effort"] == "xhigh"


@pytest.mark.parametrize(
    ("kind", "effort", "stream"),
    [
        pytest.param("chat", "max", False, id="chat-max"),
        pytest.param("tool", "max", False, id="tool-call-max"),
        pytest.param("chat", "max", True, id="stream-max"),
    ],
)
def test_unconfigured_profile_maps_jinja_effort_rejection_to_400_without_cross_model_fallback(
    tmp_path, monkeypatch, kind: str, effort: str, stream: bool
):
    app, manager, queue, store = _bonsai_app(tmp_path, monkeypatch, declare_efforts=False)
    calls = _patch_backends(monkeypatch)
    body: dict[str, Any] = {
        "model": "local",
        "messages": [{"role": "user", "content": "Check status."}],
        "reasoning_effort": effort,
        "stream": stream,
    }
    if kind == "tool":
        body["tools"] = TOOLS_SPEC
        body["tool_choice"] = "auto"

    response = TestClient(app).post("/harnesses/hermes/v1/chat/completions", json=body)

    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["type"] == "invalid_request_error"
    assert payload["error"]["code"] == "unsupported_reasoning_effort"
    assert payload["error"]["param"] == "reasoning_effort"
    assert len(calls) == 1
    assert calls[0][0] == "http://localhost:18888/v1/chat/completions"
    assert manager.slot_operation_snapshot("slot_chat")["active_requests"] == 0
    assert queue.snapshot()["active"] == 0
    assert store.request_summary()["by_status"] == {"failed": 1}


def test_uncensored_trust_tier_emits_tool_header_and_filters_allowlist_without_touching_messages(
    tmp_path, monkeypatch
):
    app, _manager, _queue, _store = _bonsai_app(
        tmp_path, monkeypatch, declare_efforts=True, loaded_profile="uncensored"
    )
    app.state.context.gpu_cfg.profiles["uncensored"]["trust_tier"] = "local_uncensored"
    _write(
        tmp_path / "harnesses.yaml",
        """
        harnesses:
          hermes:
            display_name: Hermes
            kind: hermes
            protocol: openai
            location: host
            connections:
              default:
                model: Qwen3.8-27B-OBLITERATED-Q4_K_M
                uncensored_tool_allowlist: [ping_check]
        """,
    )
    from local_model_router.harnesses import HarnessProfiles

    app.state.context.harness_profiles = HarnessProfiles.load(str(tmp_path / "harnesses.yaml"))
    calls = _patch_backends(monkeypatch)
    tools = [
        *TOOLS_SPEC,
        {
            "type": "function",
            "function": {"name": "terminal", "parameters": {"type": "object", "properties": {}}},
        },
    ]
    messages = [{"role": "user", "content": "Read notes."}]
    response = TestClient(app).post(
        "/harnesses/hermes/v1/chat/completions",
        json={"model": "uncensored", "messages": messages, "tools": tools},
    )
    assert response.status_code == 200, response.text
    assert response.headers["x-a0-router-trust-tier"] == "local_uncensored"
    assert response.headers["x-a0-router-uncensored-tool-call"] == "true"
    forwarded_tools = [t["function"]["name"] for t in calls[0][1]["tools"]]
    assert forwarded_tools == ["ping_check"]
    assert calls[0][1]["messages"] == messages


def test_readiness_detects_profile_alias_drift_and_tool_sampling_penalty_risk():
    from local_model_router.service.readiness import build_ui_status

    status = build_ui_status(
        setup_state={
            "platform_support": {"status": "supported"},
            "discovery": {
                "runtime_installed": True,
                "gguf_models": ["Ternary-Bonsai-2.5-27B-Q2_0.gguf"],
                "config_exists": True,
                "enabled_slots": 1,
            },
        },
        slots_health=[
            {
                "id": "utility_cpu",
                "enabled": True,
                "health": "healthy",
                "model_id": "qwen3.5-9b",
                "model_path": r"D:\models\Qwen3.5-9B-Q4_K_M.gguf",
                "backend_type": "subprocess",
            }
        ],
        compute={},
        base_url="http://127.0.0.1:9000",
        gpu_profiles={
            "ornith": {
                "model_id": "ornith",
                "model_path": r"D:\models\Ternary-Bonsai-2.5-27B-Q2_0.gguf",
                "supports_tools": True,
                "extra_args": ["--temp", "0.6"],
            },
            "uncensored": {
                "model_path": r"D:\models\Qwen3.8-27B-OBLITERATED-Q4_K_M.gguf",
                "supports_tools": True,
                "extra_args": ["--repeat-penalty", "1.15"],
            },
        },
    )
    by_code = {item["code"]: item for item in status["optional_issues"]}
    assert by_code["profile_alias_drift"]["affected_targets"] == ["ornith"]
    assert "Ternary-Bonsai" not in str(by_code["profile_alias_drift"])
    assert by_code["tool_sampling_penalty_risk"]["affected_targets"] == ["uncensored"]
