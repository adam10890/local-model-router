"""Tests for GET /v1/models aggregation."""
from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path

from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import yaml  # noqa: E402

from local_model_router.service.app import create_app  # noqa: E402
from local_model_router.service.hermes_model_watcher import (  # noqa: E402
    DEFAULT_COMPACTION_THRESHOLD_RATIO,
    DEFAULT_REASONING_DEFAULT,
    DEFAULT_REASONING_EFFORTS,
    describe_hermes_profile,
    load_hermes_gpu_config,
)
from local_model_router.service.models_listing import list_models  # noqa: E402

_CONFIG = textwrap.dedent("""
    active_slots:
      - id: slot_router
        host: localhost
        port: 8080
        role: chat
        enabled: true
        router_mode: true
      - id: slot_disabled
        host: localhost
        port: 8099
        role: utility
        enabled: false
    global:
      backend: remote
      lmm_hosts:
        chat: localhost:8080
""")


def _write_config(tmp_path):
    config = tmp_path / "llama_cpp_servers.yaml"
    config.write_text(_CONFIG, encoding="utf-8")
    return str(config)


async def _fake_fetch(base_url: str):
    return [
        {"id": "chat", "created": 123, "meta": {"n_ctx": 131072}},
        {"id": "gemma-4-12b-it-Q4_K_M", "meta": {"n_ctx": 65536}},
        {"id": ""},  # ignored
        "not-a-dict",  # ignored
    ]


async def _failing_fetch(base_url: str):
    return None


def test_v1_models_lists_aliases_and_slot_models(tmp_path, monkeypatch):
    monkeypatch.delenv("A0_LMM_ROUTER_API_KEY", raising=False)
    app = create_app(_write_config(tmp_path), models_fetch=_fake_fetch)
    client = TestClient(app)

    resp = client.get("/v1/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["object"] == "list"

    by_id = {row["id"]: row for row in payload["data"]}

    # stable aliases are always present
    assert by_id["auto"]["meta"]["kind"] == "alias"
    assert by_id["coder"]["meta"]["maps_to_role"] == "utility"
    assert by_id["fast"]["owned_by"] == "local-model-router"

    # live slot models come through with slot metadata
    assert by_id["gemma-4-12b-it-Q4_K_M"]["meta"]["kind"] == "slot_model"
    assert by_id["gemma-4-12b-it-Q4_K_M"]["meta"]["slot_id"] == "slot_router"
    assert by_id["gemma-4-12b-it-Q4_K_M"]["meta"]["n_ctx"] == 65536
    assert by_id["gemma-4-12b-it-Q4_K_M"]["context_size"] == 65536
    assert by_id["gemma-4-12b-it-Q4_K_M"]["capabilities"]["json_mode"] is True

    # an alias name reported by the slot does not duplicate the alias entry;
    # instead the alias gains live serving metadata
    assert by_id["chat"]["meta"]["kind"] == "alias"
    assert by_id["chat"]["meta"]["live"]["slot_id"] == "slot_router"
    assert by_id["chat"]["meta"]["live"]["n_ctx"] == 131072
    assert by_id["auto"]["capabilities"]["auto_route"] is True

    # disabled slots are not probed (only one slot model id present)
    slot_models = [r for r in payload["data"] if r["meta"].get("kind") == "slot_model"]
    assert {r["meta"]["slot_id"] for r in slot_models} == {"slot_router"}


def test_v1_models_survives_unreachable_slots(tmp_path, monkeypatch):
    monkeypatch.delenv("A0_LMM_ROUTER_API_KEY", raising=False)
    app = create_app(_write_config(tmp_path), models_fetch=_failing_fetch)
    client = TestClient(app)

    resp = client.get("/v1/models")
    assert resp.status_code == 200
    payload = resp.json()
    kinds = {row["meta"]["kind"] for row in payload["data"]}
    assert kinds == {"alias"}


def test_v1_models_requires_key_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("A0_LMM_ROUTER_API_KEY", "sekret")
    app = create_app(_write_config(tmp_path), models_fetch=_fake_fetch)
    client = TestClient(app)

    assert client.get("/v1/models").status_code == 401
    ok = client.get("/v1/models", headers={"Authorization": "Bearer sekret"})
    assert ok.status_code == 200


def test_model_listing_probes_slots_concurrently():
    class Observer:
        def get_slots(self):
            return [
                {"id": "one", "enabled": True, "base_url": "http://one/v1"},
                {"id": "two", "enabled": True, "base_url": "http://two/v1"},
            ]

    active = 0
    max_active = 0

    async def slow_fetch(base_url):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return []

    asyncio.run(list_models(Observer(), fetch=slow_fetch))

    assert max_active == 2


class _LoadedProfile:
    def __init__(self) -> None:
        self.loaded = None
        self.effective_n_ctx = None
        self.context_source = None

    def snapshot(self):
        return {
            "loaded": self.loaded,
            "effective_n_ctx": self.effective_n_ctx,
            "context_source": self.context_source,
        }


def _write_gpu_profiles(tmp_path, profiles: dict) -> None:
    fleet = tmp_path / "llama_cpp_servers.yaml"
    fleet.write_text("active_slots: []\nglobal:\n  backend: remote\n", encoding="utf-8")
    (tmp_path / "hermes_gpu_profiles.yaml").write_text(
        yaml.safe_dump({"slot_id": "slot_chat", "profiles": profiles}),
        encoding="utf-8",
    )


def test_v1_models_local_alias_follows_profile_swap(tmp_path, monkeypatch):
    monkeypatch.delenv("A0_LMM_ROUTER_API_KEY", raising=False)
    monkeypatch.setenv("A0_LMM_ROUTER_HERMES_WATCHER", "0")
    _write_gpu_profiles(
        tmp_path,
        {
            "ornith": {
                "model_id": "ornith",
                "model_path": "ornith.gguf",
                "context_size": 65536,
                "supports_tools": True,
                "supports_vision": False,
                "supports_json_mode": True,
                "reasoning_default": "medium",
                "compaction_threshold_ratio": 0.5,
            },
            "qwen38_27b": {
                "model_id": "qwen38_27b",
                "model_path": "qwen.gguf",
                "context_size": 32768,
                "supports_tools": False,
                "supports_vision": True,
                "supports_json_mode": False,
                "reasoning_default": "off",
                "compaction_threshold_ratio": 0.5,
            },
        },
    )
    app = create_app(
        str(tmp_path / "llama_cpp_servers.yaml"),
        harnesses_path=str(tmp_path / "missing-harnesses.yaml"),
    )
    watcher = _LoadedProfile()
    app.state.context.hermes_watcher = watcher
    client = TestClient(app)

    watcher.loaded = "ornith"
    watcher.effective_n_ctx = 65536
    watcher.context_source = "props"
    first = {row["id"]: row for row in client.get("/v1/models").json()["data"]}

    assert first["local"]["object"] == "model"
    assert first["local"]["context_size"] == 65536
    assert first["local"]["meta"]["hermes_profile"] == "ornith"
    assert first["local"]["meta"]["effective_n_ctx"] == 65536
    assert first["local"]["meta"]["configured_n_ctx"] == 65536
    assert first["local"]["capabilities"]["tools"] is True
    assert first["local"]["capabilities"]["vision"] is False
    assert first["local"]["capabilities"]["json_mode"] is True
    assert first["local"]["capabilities"]["reasoning"] is True
    assert first["local"]["meta"]["reasoning"] == {"supported": True, "default": "medium"}
    assert first["local"]["meta"]["compaction_threshold_ratio"] == 0.5
    assert first["local"]["meta"]["compaction_threshold_tokens"] == 32768
    assert first["ornith"]["meta"]["effective_n_ctx"] == 65536
    assert first["uncensored"]["context_size"] is None
    assert first["uncensored"]["capabilities"]["vision"] is True
    assert first["uncensored"]["meta"]["compaction_threshold_tokens"] == 16384
    assert first["auto"]["meta"]["kind"] == "alias"

    watcher.loaded = "qwen38_27b"
    watcher.effective_n_ctx = 32768
    second = {row["id"]: row for row in client.get("/v1/models").json()["data"]}

    assert second["local"]["context_size"] == 32768
    assert second["local"]["meta"]["hermes_profile"] == "qwen38_27b"
    assert second["local"]["meta"]["effective_n_ctx"] == 32768
    assert second["local"]["capabilities"]["tools"] is False
    assert second["local"]["capabilities"]["vision"] is True
    assert second["local"]["capabilities"]["json_mode"] is False
    assert second["local"]["capabilities"]["reasoning"] is False
    assert second["local"]["meta"]["reasoning"]["default"] == "off"
    assert second["local"]["meta"]["vision_note"] is None
    assert second["local"]["meta"]["compaction_threshold_tokens"] == 16384
    assert second["uncensored"]["context_size"] == 32768
    assert second["ornith"]["context_size"] is None
    assert second["ornith"]["capabilities"]["tools"] is True
    assert second["ornith"]["meta"]["effective_n_ctx"] is None


def test_gpu_profile_schema_defaults_and_old_files(tmp_path):
    path = tmp_path / "hermes_gpu_profiles.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "profiles": {
                    "ornith": {
                        "model_id": "ornith",
                        "model_path": "ornith.gguf",
                        "context_size": 4096,
                        "supports_tools": True,
                        "supports_vision": False,
                        "supports_json_mode": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    cfg = load_hermes_gpu_config(path, tmp_path / "fleet.yaml")

    assert cfg is not None
    profile = cfg.profiles["ornith"]
    assert profile["context_size"] == 4096
    assert profile["supports_tools"] is True
    assert profile["supports_vision"] is False
    assert profile["supports_json_mode"] is True
    assert profile["reasoning_default"] == DEFAULT_REASONING_DEFAULT == "off"
    assert profile["compaction_threshold_ratio"] == DEFAULT_COMPACTION_THRESHOLD_RATIO
    assert profile["reasoning_efforts"] == DEFAULT_REASONING_EFFORTS
    assert profile["model_path"] == "ornith.gguf"
    facts = describe_hermes_profile(profile, profile_id="ornith", live=False)
    assert facts["meta"]["compaction_threshold_tokens"] == 2867

    path.write_text(
        yaml.safe_dump(
            {
                "profiles": {
                    "ornith": {
                        "model_id": "ornith",
                        "reasoning_default": "turbo",
                        "compaction_threshold_ratio": "wide",
                        "supports_tools": "yes",
                        "reasoning_efforts": {
                            "low": "bad",
                            "high": {"chat_template_kwargs": {"enable_thinking": False}},
                            "custom": {"chat_template_kwargs": {"enable_thinking": True}},
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    repaired = load_hermes_gpu_config(path, tmp_path / "fleet.yaml")
    assert repaired is not None
    repaired_profile = repaired.profiles["ornith"]
    assert repaired_profile["reasoning_default"] == "off"
    assert repaired_profile["compaction_threshold_ratio"] == DEFAULT_COMPACTION_THRESHOLD_RATIO
    assert repaired_profile["supports_tools"] is False
    assert repaired_profile["reasoning_efforts"]["low"] == DEFAULT_REASONING_EFFORTS["low"]
    assert repaired_profile["reasoning_efforts"]["medium"] == DEFAULT_REASONING_EFFORTS["medium"]
    assert repaired_profile["reasoning_efforts"]["off"] == DEFAULT_REASONING_EFFORTS["off"]
    assert repaired_profile["reasoning_efforts"]["high"]["chat_template_kwargs"]["enable_thinking"] is False
    assert "custom" not in repaired_profile["reasoning_efforts"]
