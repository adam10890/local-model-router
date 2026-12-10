"""Hermetic unit and HTTP/CLI contract tests for the deterministic compute calculator."""
from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from local_model_router import cli
from local_model_router.helpers import compute_calculator as calc
from local_model_router.service.app import create_app

_T_U32 = 4
_T_STR = 8
GIB = 1024 ** 3


def _enc_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def _enc_kv(key: str, vtype: int, value) -> bytes:
    out = _enc_str(key) + struct.pack("<I", vtype)
    if vtype == _T_U32:
        out += struct.pack("<I", value)
    elif vtype == _T_STR:
        out += _enc_str(value)
    else:
        raise ValueError(vtype)
    return out


def _write_gguf(path: Path, kvs_dict: dict[str, tuple[int, object]]) -> None:
    kvs = [_enc_kv(k, vt, val) for k, (vt, val) in kvs_dict.items()]
    kvs.append(_enc_str("tokenizer.ggml.tokens") + b"\xff\xff\xff\xff")
    header = b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0) + struct.pack("<Q", len(kvs))
    path.write_bytes(header + b"".join(kvs))


def _make_hybrid_moe_shards(tmp_path: Path) -> Path:
    s1 = tmp_path / "Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf"
    s2 = tmp_path / "Qwen4-35B-A3B-UD-IQ3_XXS-00002-of-00002.gguf"
    _write_gguf(
        s1,
        {
            "general.architecture": (_T_STR, "qwen4exp"),
            "general.name": (_T_STR, "Qwen4-35B-A3B"),
            "general.file_type": (_T_U32, 23),  # IQ3_XXS
            "qwen4exp.block_count": (_T_U32, 41),
            "qwen4exp.nextn_predict_layers": (_T_U32, 1),
            "qwen4exp.full_attention_interval": (_T_U32, 4),
            "qwen4exp.embedding_length": (_T_U32, 2048),
            "qwen4exp.attention.head_count": (_T_U32, 16),
            "qwen4exp.attention.head_count_kv": (_T_U32, 2),
            "qwen4exp.attention.key_length": (_T_U32, 256),
            "qwen4exp.attention.value_length": (_T_U32, 256),
            "qwen4exp.attention.indexer.head_count": (_T_U32, 4),
            "qwen4exp.attention.indexer.key_length": (_T_U32, 128),
            "qwen4exp.expert_count": (_T_U32, 256),
            "qwen4exp.expert_used_count": (_T_U32, 8),
            "qwen4exp.ssm.inner_size": (_T_U32, 4096),
            "qwen4exp.ssm.state_size": (_T_U32, 128),
            "qwen4exp.ssm.conv_kernel": (_T_U32, 4),
            "qwen4exp.context_length": (_T_U32, 262144),
        },
    )
    s2.write_bytes(b"GGUF_SHARD2")
    return s1


def _make_swa_cpu_gguf(tmp_path: Path) -> Path:
    p = tmp_path / "Spark-X2.6-4B-Q8_0.gguf"
    _write_gguf(
        p,
        {
            "general.architecture": (_T_STR, "spark2_5"),
            "general.name": (_T_STR, "Spark-X2.6-4B"),
            "general.file_type": (_T_U32, 7),  # Q8_0
            "spark2_5.block_count": (_T_U32, 36),
            "spark2_5.embedding_length": (_T_U32, 2560),
            "spark2_5.attention.head_count": (_T_U32, 16),
            "spark2_5.attention.head_count_kv": (_T_U32, 4),
            "spark2_5.attention.key_length": (_T_U32, 256),
            "spark2_5.attention.value_length": (_T_U32, 256),
            "spark2_5.attention.sliding_window": (_T_U32, 512),
            "spark2_5.context_length": (_T_U32, 131072),
        },
    )
    return p


def test_geometry_extraction_hybrid_moe_and_cpu_swa(tmp_path, monkeypatch):
    s1 = _make_hybrid_moe_shards(tmp_path)
    cpu_p = _make_swa_cpu_gguf(tmp_path)

    def fake_shards(path: Path):
        if "Qwen4-35B" in path.name:
            return (int(28.77 * GIB), [int(18.04 * GIB), int(10.73 * GIB)])
        return (int(4.07 * GIB), [int(4.07 * GIB)])

    monkeypatch.setattr(calc, "_shard_sizes", fake_shards)

    moe_geom = calc.extract_slot_geometry(
        {
            "id": "slot_chat",
            "model_path": str(s1),
            "context_size": 131072,
            "parallel_slots": 4,
            "gpu_layers": -1,
            "extra_args": [
                "--kv-unified",
                "--kv-unified-per-slot",
                "65536",
                "--cache-type-k",
                "q8_0",
                "--cache-type-v",
                "q8_0",
                "--override-tensor",
                "per_layer_token_embd=CPU",
            ],
        }
    )
    assert moe_geom.device == "gpu"
    assert moe_geom.is_moe is True
    assert moe_geom.params_total_b == 35.0
    assert moe_geom.params_active_b == 3.0
    assert moe_geom.layers_total == 40
    assert moe_geom.layers_full_attn == 10
    assert moe_geom.layers_linear == 30
    assert moe_geom.offloaded_cpu_weight_bytes == int(10.73 * GIB)
    assert moe_geom.device_weight_bytes == int(28.77 * GIB) - int(10.73 * GIB)
    assert moe_geom.per_slot_ctx_cap == 131072
    assert moe_geom.kv_bytes_per_token == 21120.0
    assert moe_geom.fixed_state_bytes_per_seq == 30 * 4096 * (128 + 4) * 4

    # MoE union scaling: active bytes grow sub-linearly with concurrency N
    b1 = calc.active_bytes_per_step(moe_geom, 1)
    b4 = calc.active_bytes_per_step(moe_geom, 4)
    assert b1 < b4 < 4 * b1

    cpu_geom = calc.extract_slot_geometry(
        {
            "id": "utility_cpu",
            "model_id": "spark-x2.6-4b",
            "model_path": str(cpu_p),
            "context_size": 32768,
            "parallel_slots": 2,
            "gpu_layers": 0,
            "cache_type_k": "q8_0",
            "cache_type_v": "q8_0",
            "extra_args": ["--device", "none", "--reasoning", "off"],
        }
    )
    assert cpu_geom.device == "cpu"
    assert cpu_geom.is_moe is False
    assert cpu_geom.layers_full_attn == 9
    assert cpu_geom.layers_swa == 27
    assert cpu_geom.thinking_disabled is True
    assert cpu_geom.quality_tier == "small"


def test_solve_fleet_allocation_spills_to_cpu_and_flags_overload(tmp_path, monkeypatch):
    s1 = _make_hybrid_moe_shards(tmp_path)
    cpu_p = _make_swa_cpu_gguf(tmp_path)

    def fake_shards(path: Path):
        if "Qwen4-35B" in path.name:
            return (int(28.77 * GIB), [int(18.04 * GIB), int(10.73 * GIB)])
        return (int(4.07 * GIB), [int(4.07 * GIB)])

    monkeypatch.setattr(calc, "_shard_sizes", fake_shards)

    slots = [
        {"id": "slot_chat", "enabled": True, "hermes_gpu_profile": "local"},
        {
            "id": "utility_cpu",
            "enabled": True,
            "model_id": "spark-x2.6-4b",
            "model_path": str(cpu_p),
            "context_size": 32768,
            "parallel_slots": 2,
            "gpu_layers": 0,
            "extra_args": ["--device", "none", "--kv-unified", "--reasoning", "off"],
        },
    ]
    gpu_profiles = {
        "local": {
            "model_path": str(s1),
            "context_size": 131072,
            "parallel_slots": 4,
            "gpu_layers": -1,
            "extra_args": [
                "--kv-unified",
                "--kv-unified-per-slot",
                "65536",
                "--cache-type-k",
                "q8_0",
                "--cache-type-v",
                "q8_0",
                "--override-tensor",
                "per_layer_token_embd=CPU",
            ],
        }
    }
    hw_cfg = {"gpus": [{"name": "NVIDIA RTX 4090", "vram_gb": 24}], "ram": {"total_gb": 64, "available_gb": 48}}
    live_hw = {
        "gpus": [{"name": "NVIDIA RTX 4090", "total_vram_mb": 24564, "free_vram_mb": 3880}],
        "ram": {"total_mb": 64512, "available_mb": 38000},
    }

    res = calc.solve_fleet_allocation(
        slots=slots,
        slot_defaults={"cache_type_k": "q8_0", "cache_type_v": "q8_0"},
        gpu_profiles=gpu_profiles,
        loaded_gpu_profile="local",
        healthy_slot_ids=["slot_chat", "utility_cpu"],
        hardware_cfg=hw_cfg,
        context_policy={"vram_safety_margin_gb": 2.5},
        live_hardware=live_hw,
        workloads=calc.parse_workloads_spec("coding:2,sub_agent_task:2,utility:2"),
    )
    assert res["ok"] is True
    assert res["feasible"] is True
    assert res["unallocated_terminals"] == 0
    by_id = {w["workload_id"]: w for w in res["workloads"]}
    assert by_id["coding_1"]["placements"][0]["slot_id"] == "slot_chat"
    assert by_id["utility_3"]["placements"][0]["slot_id"] == "utility_cpu"

    # Now overload with 12 heavy coding terminals (36K ctx each > 131K GPU + 32K CPU pools)
    over = calc.solve_fleet_allocation(
        slots=slots,
        slot_defaults={"cache_type_k": "q8_0", "cache_type_v": "q8_0"},
        gpu_profiles=gpu_profiles,
        loaded_gpu_profile="local",
        healthy_slot_ids=["slot_chat", "utility_cpu"],
        hardware_cfg=hw_cfg,
        context_policy={"vram_safety_margin_gb": 2.5},
        live_hardware=live_hw,
        workloads=[{"id": "massive_swarm", "task": "coding", "terminals": 12}],
    )
    assert over["feasible"] is False
    assert over["unallocated_terminals"] > 0
    assert over["workloads"][0]["reason_code"] in {"allocated_partial", "insufficient_capacity"}


def test_parse_workloads_validation():
    parsed = calc.parse_workloads_spec("coding:1:40960,utility:3")
    assert len(parsed) == 2
    assert parsed[0]["prompt_tokens"] == 40960
    assert parsed[1]["terminals"] == 3

    with pytest.raises(ValueError):
        calc.parse_workloads_spec([{"task": "chat", "terminals": 0}])
    with pytest.raises(ValueError):
        calc.parse_workloads_spec("bad:1:2:3")


def test_http_fleet_calculator_endpoints_and_cli(tmp_path, monkeypatch):
    s1 = _make_hybrid_moe_shards(tmp_path)
    cpu_p = _make_swa_cpu_gguf(tmp_path)

    conf = tmp_path / "llama_cpp_servers.yaml"
    conf.write_text(
        f"""active_slots:
  - id: slot_chat
    host: 127.0.0.1
    port: 18080
    role: chat
    hermes_gpu_profile: local
    enabled: true
  - id: utility_cpu
    host: 127.0.0.1
    port: 18089
    role: utility
    model_id: spark-x2.6-4b
    model_path: {str(cpu_p)}
    context_size: 32768
    parallel_slots: 2
    gpu_layers: 0
    extra_args: ["--device", "none", "--kv-unified", "--reasoning", "off"]
    enabled: true
slot_defaults:
  cache_type_k: q8_0
  cache_type_v: q8_0
global:
  backend: remote
hardware:
  gpus:
    - name: NVIDIA RTX 4090
      vram_gb: 24
  ram:
    total_gb: 64
    available_gb: 48
context_policy:
  vram_safety_margin_gb: 2.0
""",
        encoding="utf-8",
    )
    (tmp_path / "hermes_gpu_profiles.yaml").write_text(
        f"""slot_id: slot_chat
default_profile: local
profiles:
  local:
    model_path: {str(s1)}
    context_size: 131072
    parallel_slots: 4
    gpu_layers: -1
    extra_args: ["--kv-unified", "--kv-unified-per-slot", "65536", "--override-tensor", "per_layer_token_embd=CPU"]
""",
        encoding="utf-8",
    )
    (tmp_path / "apps.yaml").write_text("apps: {}\n", encoding="utf-8")
    (tmp_path / "upstreams.yaml").write_text("upstreams: {}\n", encoding="utf-8")
    harnesses = tmp_path / "harnesses.yaml"
    harnesses.write_text(
        """harnesses:
  hermes:
    display_name: Hermes
    kind: hermes
    protocol: openai
    location: host
    connections:
      default:
        model: local
""",
        encoding="utf-8",
    )
    setup_home = tmp_path / "setup"
    (setup_home / "bin").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("A0_LMM_ROUTER_API_KEY", "calc-secret")
    monkeypatch.setattr("local_model_router.service.app.inspect_running_llama_models", lambda: {})

    app = create_app(
        str(conf),
        harnesses_path=str(harnesses),
        setup_home=str(setup_home),
        setup_api_enabled=False,
    )
    headers = {"Authorization": "Bearer calc-secret"}
    with TestClient(app) as client:
        assert client.get("/fleet/calculator").status_code == 401
        r_get = client.get("/fleet/calculator?workloads=coding:1,utility:2&live=0", headers=headers)
        assert r_get.status_code == 200
        body = r_get.json()
        assert body["ok"] is True
        assert "equations" in body
        # Ensure zero filesystem paths leak in API output
        assert str(tmp_path).lower() not in r_get.text.lower()

        r_post = client.post(
            "/fleet/calculator",
            headers=headers,
            json={
                "use_live_hardware": False,
                "gpu_profile": "local",
                "workloads": [
                    {"id": "main_coder", "task": "coding", "terminals": 1},
                    {"id": "bg_util", "task": "utility", "terminals": 2},
                ],
            },
        )
        assert r_post.status_code == 200
        assert r_post.json()["feasible"] is True

        # Live hardware path: observer.get_slots_health() returns {"health": "healthy"}
        # and tight post-load free VRAM (3880 MiB) must treat resident slot_chat as already paid.
        async def fake_slots_health():
            return [
                {"id": "slot_chat", "health": "healthy"},
                {"id": "utility_cpu", "health": "healthy"},
            ]

        async def fake_compute_status():
            return (
                {"total_gb": 24.0, "available_gb": 3.79, "source": "nvidia-smi"},
                {
                    "available": True,
                    "gpus": [{"name": "NVIDIA RTX 4090", "total_vram_mb": 24564, "free_vram_mb": 3880}],
                    "ram": {"total_mb": 64512, "available_mb": 36000},
                },
            )

        monkeypatch.setattr(app.state.context.observer, "get_slots_health", fake_slots_health)
        monkeypatch.setattr(app.state.context, "compute_status", fake_compute_status)
        r_live = client.get("/fleet/calculator?workloads=coding:1,sub_agent_task:3,utility:2", headers=headers)
        assert r_live.status_code == 200
        live_body = r_live.json()
        assert live_body["feasible"] is True
        slot_res = {s["slot_id"]: s["resident"] for s in live_body["slots"]}
        assert slot_res == {"slot_chat": True, "utility_cpu": True}

        assert client.post("/fleet/calculator", headers=headers, content=b"{bad").status_code == 400
        assert (
            client.post(
                "/fleet/calculator",
                headers=headers,
                json={"workloads": [{"task": "chat", "terminals": -1}]},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/fleet/calculator",
                headers=headers,
                json={"gpu_profile": "nonexistent_profile"},
            ).status_code
            == 422
        )

    # CLI test (--no-live --json, human table, and validation error branches)
    monkeypatch.setattr(cli, "_resolve_config", lambda: str(conf))
    out_lines: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **_k: out_lines.append(" ".join(str(x) for x in a)))
    rc = cli.main(["calc", "--no-live", "--workloads", "coding:1,utility:2", "--json"])
    assert rc == 0
    cli_payload = json.loads("\n".join(out_lines))
    assert cli_payload["feasible"] is True
    assert len(cli_payload["slots"]) == 2

    out_lines.clear()
    assert cli.main(["calc", "--no-live", "--workloads", "coding:1,utility:2"]) == 0
    assert any("Imperium Compute Solver" in ln for ln in out_lines)

    out_lines.clear()
    assert cli.main(["calc", "--no-live", "--workloads", "bad:1:2:3"]) == 2
    out_lines.clear()
    assert cli.main(["calc", "--no-live", "--profile", "missing_prof"]) == 2
