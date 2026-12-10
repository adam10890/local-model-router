"""Deterministic real-time compute, memory, and terminal allocation calculator.

Solves closed-form equations for unknown compute demand C(M, T, N) across
hybrid/MoE/dense GGUF models, task profiles, and parallel terminals against
live or declared GPU VRAM and system RAM. Server-agnostic and stdlib-only.
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from local_model_router.cookbook.gguf import (
    GgufMeta,
    estimate_params,
    quant_from_filename,
    read_gguf_meta,
    shard_base,
    shard_info,
)

MIB = 1024 * 1024
GIB = 1024 ** 3

# Exact bytes per scalar element in ggml KV cache blocks
KV_ELEM_BYTES: Dict[str, float] = {
    "f32": 4.0,
    "f16": 2.0,
    "bf16": 2.0,
    "q8_0": 34.0 / 32.0,   # 2B fp16 scale + 32x int8 = 1.0625 B/elem
    "q5_1": 24.0 / 32.0,
    "q5_0": 22.0 / 32.0,
    "q4_1": 20.0 / 32.0,
    "q4_0": 18.0 / 32.0,   # 2B fp16 scale + 16B nibbles = 0.5625 B/elem
    "iq4_nl": 18.0 / 32.0,
}

# Known memory-bandwidth table (GB/s) matched case-insensitively by GPU name;
# overridable via hardware.gpus[0].bandwidth_gbps in fleet YAML or request body.
_GPU_BW_HINTS: Tuple[Tuple[str, float], ...] = (
    ("5090", 1792.0),
    ("4090", 1008.0),
    ("3090", 936.0),
    ("4080", 717.0),
    ("5080", 960.0),
    ("4070 ti", 504.0),
    ("4070", 504.0),
    ("a100", 1935.0),
    ("h100", 3350.0),
    ("l40", 864.0),
    ("a6000", 768.0),
)
DEFAULT_GPU_BW_GBPS = 500.0
DEFAULT_RAM_BW_GBPS = 64.0  # dual-channel DDR5 baseline
GPU_BW_EFFICIENCY = 0.72
CPU_BW_EFFICIENCY = 0.68
GPU_RUNTIME_OVERHEAD_BYTES = int(1.2 * GIB)
CPU_RUNTIME_OVERHEAD_BYTES = int(0.5 * GIB)

# Default task profiles: prompt_tokens, output_tokens, thinking_ratio, quality_floor, target_latency_s
TASK_PROFILES: Dict[str, Dict[str, Any]] = {
    "extraction": {
        "prompt_tokens": 2048,
        "output_tokens": 128,
        "thinking_ratio": 0.0,
        "quality_floor": "small",
        "target_latency_s": 10.0,
    },
    "classification": {
        "prompt_tokens": 1536,
        "output_tokens": 64,
        "thinking_ratio": 0.0,
        "quality_floor": "small",
        "target_latency_s": 8.0,
    },
    "utility": {
        "prompt_tokens": 2560,
        "output_tokens": 192,
        "thinking_ratio": 0.0,
        "quality_floor": "small",
        "target_latency_s": 40.0,
    },
    "scribe": {
        "prompt_tokens": 6144,
        "output_tokens": 512,
        "thinking_ratio": 0.0,
        "quality_floor": "small",
        "target_latency_s": 30.0,
    },
    "summarization": {
        "prompt_tokens": 12288,
        "output_tokens": 640,
        "thinking_ratio": 0.0,
        "quality_floor": "small",
        "target_latency_s": 30.0,
    },
    "sub_agent_task": {
        "prompt_tokens": 16384,
        "output_tokens": 768,
        "thinking_ratio": 0.35,
        "quality_floor": "medium",
        "target_latency_s": 45.0,
    },
    "tool_calling": {
        "prompt_tokens": 12288,
        "output_tokens": 512,
        "thinking_ratio": 0.25,
        "quality_floor": "medium",
        "target_latency_s": 35.0,
    },
    "chat": {
        "prompt_tokens": 16384,
        "output_tokens": 1024,
        "thinking_ratio": 0.50,
        "quality_floor": "strong",
        "target_latency_s": 60.0,
    },
    "coding": {
        "prompt_tokens": 32768,
        "output_tokens": 2048,
        "thinking_ratio": 0.75,
        "quality_floor": "strong",
        "target_latency_s": 90.0,
    },
    "review": {
        "prompt_tokens": 24576,
        "output_tokens": 1280,
        "thinking_ratio": 0.60,
        "quality_floor": "strong",
        "target_latency_s": 75.0,
    },
    "planning": {
        "prompt_tokens": 32768,
        "output_tokens": 3072,
        "thinking_ratio": 1.25,
        "quality_floor": "strong",
        "target_latency_s": 150.0,
    },
}

_QUALITY_RANK = {"small": 1, "medium": 2, "strong": 3}
_META_CACHE: Dict[Tuple[str, int], GgufMeta] = {}


def _cached_gguf_meta(path: Path) -> Optional[GgufMeta]:
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns)
    cached = _META_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        meta = read_gguf_meta(path)
    except Exception:
        return None
    if len(_META_CACHE) > 64:
        _META_CACHE.clear()
    _META_CACHE[key] = meta
    return meta


def _shard_sizes(primary_path: Path) -> Tuple[int, List[int]]:
    info = shard_info(primary_path.name)
    if not info:
        try:
            sz = primary_path.stat().st_size
            return sz, [sz]
        except OSError:
            return 0, []
    _idx, total = info
    base = shard_base(primary_path.name)
    sizes: List[int] = []
    for i in range(1, total + 1):
        candidate = primary_path.parent / f"{base}-{i:05d}-of-{total:05d}.gguf"
        try:
            sizes.append(candidate.stat().st_size)
        except OSError:
            pass
    return sum(sizes), sizes


def _extract_arg_value(extra_args: Iterable[Any], *flags: str) -> Optional[str]:
    items = [str(x) for x in (extra_args or ())]
    flag_set = set(flags)
    for idx, token in enumerate(items):
        for fl in flag_set:
            if token == fl and idx + 1 < len(items):
                return items[idx + 1]
            if token.startswith(fl + "="):
                return token.split("=", 1)[1]
    return None


def _has_flag(extra_args: Iterable[Any], *flags: str) -> bool:
    items = {str(x).strip() for x in (extra_args or ())}
    return bool(items & set(flags))


def _thinking_disabled(slot_cfg: Mapping[str, Any]) -> bool:
    extra = [str(x) for x in (slot_cfg.get("extra_args") or ())]
    if str(slot_cfg.get("reasoning_default") or "").strip().lower() == "off":
        # Still check if template allows thinking, unless --reasoning off is explicit
        pass
    rea = _extract_arg_value(extra, "--reasoning", "-rea")
    if rea and rea.strip().lower() == "off":
        return True
    kwargs = _extract_arg_value(extra, "--chat-template-kwargs") or ""
    if re.search(r'"enable_thinking"\s*:\s*false', kwargs, re.IGNORECASE):
        return True
    return False


@dataclass(frozen=True)
class ModelGeometry:
    slot_id: str
    model_id: str
    device: str  # "gpu" | "cpu"
    architecture: str
    total_weight_bytes: int
    device_weight_bytes: int
    offloaded_cpu_weight_bytes: int
    params_total_b: float
    params_active_b: float
    is_moe: bool
    expert_count: int
    expert_used_count: int
    layers_total: int
    layers_full_attn: int
    layers_linear: int
    layers_swa: int
    kv_bytes_per_token: float
    fixed_state_bytes_per_seq: int
    configured_ctx_pool: int
    per_slot_ctx_cap: int
    configured_parallel_slots: int
    kv_unified: bool
    thinking_disabled: bool
    quality_tier: str  # "small" | "medium" | "strong"
    confidence: str    # "high" | "medium"


def _positive_ctx(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _context_pool(
    slot_cfg: Mapping[str, Any],
    meta: Any,
    kv_per_tok: float,
    device_weights: int,
) -> int:
    """Live ``n_ctx``, then a fit estimate, then the GGUF train window.

    A missing ``context_size`` is not a zero pool and not a fixed fallback.
    """
    for key in ("context_size", "n_ctx", "effective_n_ctx", "live_n_ctx", "pool_tokens"):
        found = _positive_ctx(slot_cfg.get(key))
        if found:
            return found
    train = _positive_ctx(getattr(meta, "n_ctx_train", None)) if meta is not None else None
    if slot_cfg.get("fit") is True and kv_per_tok and kv_per_tok > 0:
        budget = _positive_ctx(slot_cfg.get("vram_budget_bytes"))
        if budget is None:
            mib = _positive_ctx(slot_cfg.get("vram_budget_mib"))
            budget = mib * 1024 * 1024 if mib else None
        if budget:
            target_mib = _positive_ctx(slot_cfg.get("fit_target_mib")) or 1024
            free = budget - max(0, int(device_weights)) - target_mib * 1024 * 1024
            if free > 0:
                derived = int(free // float(kv_per_tok))
                derived = (derived // 1024) * 1024
                if train:
                    derived = min(derived, train)
                if derived > 0:
                    return derived
    return train or 0


def extract_slot_geometry(slot_cfg: Mapping[str, Any], *, models_dir: Optional[str] = None) -> ModelGeometry:
    slot_id = str(slot_cfg.get("id") or "slot")
    extra_args = list(slot_cfg.get("extra_args") or [])
    gpu_layers = int(slot_cfg.get("gpu_layers", -1) if slot_cfg.get("gpu_layers") is not None else -1)
    dev_arg = (_extract_arg_value(extra_args, "--device") or "").strip().lower()
    ngl_arg = _extract_arg_value(extra_args, "-ngl", "--gpu-layers")
    if ngl_arg is not None:
        try:
            gpu_layers = int(ngl_arg)
        except ValueError:
            pass
    device = "cpu" if (gpu_layers == 0 or dev_arg == "none") else "gpu"

    raw_path = str(slot_cfg.get("model_path") or "").strip()
    path_obj: Optional[Path] = Path(raw_path) if raw_path else None
    if (path_obj is None or not path_obj.exists()) and models_dir and slot_cfg.get("model_id"):
        cand = Path(models_dir) / str(slot_cfg["model_id"])
        if cand.with_suffix(".gguf").exists():
            path_obj = cand.with_suffix(".gguf")

    total_bytes, shard_list = _shard_sizes(path_obj) if path_obj and path_obj.exists() else (0, [])
    meta = _cached_gguf_meta(path_obj) if path_obj and path_obj.exists() else None

    arch = meta.architecture if meta and meta.architecture else "transformer"
    raw = meta.raw if meta else {}
    quant = (meta.quant if meta and meta.quant else "") or (quant_from_filename(path_obj.name) if path_obj else "Q4_K_M")

    # Offloaded PLE / CPU tensor detection (e.g. -ot per_layer_token_embd=CPU on Qwen4 2-shard builds)
    ot_val = (_extract_arg_value(extra_args, "-ot", "--override-tensor") or "").lower()
    offloaded_cpu = 0
    if device == "gpu" and "per_layer_token_embd=cpu" in ot_val:
        if len(shard_list) >= 2:
            offloaded_cpu = shard_list[-1]
        elif total_bytes > int(24 * GIB):
            offloaded_cpu = int(total_bytes * 0.36)
    device_weights = total_bytes - offloaded_cpu if device == "gpu" else total_bytes

    # Layer decomposition (full attention vs linear/SSM vs sliding window)
    raw_blocks = int(raw.get(f"{arch}.block_count") or (meta.n_layers if meta and meta.n_layers else 32))
    mtp_layers = int(raw.get(f"{arch}.nextn_predict_layers") or 0)
    layers_total = max(1, raw_blocks - mtp_layers)
    full_interval = int(raw.get(f"{arch}.full_attention_interval") or 0)
    swa_window = int(raw.get(f"{arch}.attention.sliding_window") or 0)

    if full_interval > 1:
        layers_full = max(1, layers_total // full_interval)
        layers_linear = layers_total - layers_full
        layers_swa = 0
    elif swa_window > 0:
        layers_full = max(1, layers_total // 4)
        layers_swa = layers_total - layers_full
        layers_linear = 0
    else:
        layers_full = layers_total
        layers_linear = 0
        layers_swa = 0

    # KV cache geometry
    k_type = (_extract_arg_value(extra_args, "--cache-type-k", "-ctk") or str(slot_cfg.get("cache_type_k") or "f16")).lower()
    v_type = (_extract_arg_value(extra_args, "--cache-type-v", "-ctv") or str(slot_cfg.get("cache_type_v") or k_type)).lower()
    k_elem = KV_ELEM_BYTES.get(k_type, 2.0)
    v_elem = KV_ELEM_BYTES.get(v_type, k_elem)

    n_head = int(raw.get(f"{arch}.attention.head_count") or (meta.n_head if meta and meta.n_head else 32))
    n_head_kv = int(raw.get(f"{arch}.attention.head_count_kv") or (meta.n_head_kv if meta and meta.n_head_kv else n_head))
    n_embd = int(raw.get(f"{arch}.embedding_length") or (meta.n_embd if meta and meta.n_embd else 4096))
    default_dim = max(64, n_embd // max(1, n_head))
    key_len = int(raw.get(f"{arch}.attention.key_length") or default_dim)
    val_len = int(raw.get(f"{arch}.attention.value_length") or default_dim)

    kv_per_tok = layers_full * n_head_kv * (key_len * k_elem + val_len * v_elem)
    idx_heads = int(raw.get(f"{arch}.attention.indexer.head_count") or 0)
    idx_key = int(raw.get(f"{arch}.attention.indexer.key_length") or 0)
    if idx_heads and idx_key:
        kv_per_tok += layers_full * idx_heads * idx_key * 2.0

    # Fixed per-sequence recurrent / sliding-window state
    ssm_inner = int(raw.get(f"{arch}.ssm.inner_size") or 0)
    ssm_state = int(raw.get(f"{arch}.ssm.state_size") or 0)
    ssm_conv = int(raw.get(f"{arch}.ssm.conv_kernel") or 0)
    recurrent_bytes = layers_linear * ssm_inner * (ssm_state + ssm_conv) * 4 if (layers_linear and ssm_inner) else 0
    swa_bytes = int(layers_swa * swa_window * n_head_kv * (key_len * k_elem + val_len * v_elem)) if (layers_swa and swa_window) else 0
    fixed_state = recurrent_bytes + swa_bytes

    # MoE vs Dense parameter count & active compute fraction
    expert_count = int(raw.get(f"{arch}.expert_count") or 0)
    expert_used = int(raw.get(f"{arch}.expert_used_count") or 0)
    is_moe = expert_count > 1 and expert_used >= 1

    if meta and meta.parameter_count:
        params_b = meta.parameter_count / 1e9
    elif device_weights > 0:
        params_b = estimate_params(device_weights, quant) / 1e9
    else:
        params_b = 8.0

    # Name hint override when GGUF omits general.parameter_count on MoE shards
    stem_clean = re.sub(r"\.gguf$", "", shard_base(path_obj.name), flags=re.IGNORECASE) if path_obj else ""
    raw_model_id = str(slot_cfg.get("model_id") or "").strip()
    if raw_model_id and raw_model_id.lower() not in {"local", "uncensored", "ornith", "chat", "utility", "auto"}:
        model_label = raw_model_id
    else:
        model_label = stem_clean or raw_model_id or slot_id
    hint_text = f"{model_label} {stem_clean}".strip()
    m_total = re.search(r"(?<![aA])(\d+(?:\.\d+)?)\s*[bB]\b", hint_text)
    m_active = re.search(r"\b[aA](\d+(?:\.\d+)?)\s*[bB]\b", hint_text)
    if m_total and (not meta or not meta.parameter_count):
        params_b = float(m_total.group(1))
    if is_moe:
        params_active_b = (
            float(m_active.group(1))
            if m_active
            else round(params_b * (0.12 + 0.88 * (expert_used / expert_count)), 2)
        )
    else:
        params_active_b = round(params_b, 2)

    if params_b >= 20.0:
        quality_tier = "strong"
    elif params_b >= 8.0:
        quality_tier = "medium"
    else:
        quality_tier = "small"

    parallel = max(1, int(slot_cfg.get("parallel_slots") or 1))
    kv_unified = _has_flag(extra_args, "--kv-unified", "-kvu")
    ctx_pool = _context_pool(slot_cfg, meta, kv_per_tok, device_weights)
    # Unified KV is one pool. Without that flag llama.cpp divides the pool.
    if kv_unified or ctx_pool <= 0:
        per_slot_cap = ctx_pool
    else:
        per_slot_cap = max(1, ctx_pool // parallel)

    return ModelGeometry(
        slot_id=slot_id,
        model_id=model_label,
        device=device,
        architecture=arch,
        total_weight_bytes=total_bytes,
        device_weight_bytes=device_weights,
        offloaded_cpu_weight_bytes=offloaded_cpu,
        params_total_b=round(params_b, 2),
        params_active_b=round(params_active_b, 2),
        is_moe=is_moe,
        expert_count=expert_count,
        expert_used_count=expert_used,
        layers_total=layers_total,
        layers_full_attn=layers_full,
        layers_linear=layers_linear,
        layers_swa=layers_swa,
        kv_bytes_per_token=round(kv_per_tok, 2),
        fixed_state_bytes_per_seq=fixed_state,
        configured_ctx_pool=ctx_pool,
        per_slot_ctx_cap=per_slot_cap,
        configured_parallel_slots=parallel,
        kv_unified=kv_unified,
        thinking_disabled=_thinking_disabled(slot_cfg),
        quality_tier=quality_tier,
        confidence="high" if meta is not None else "medium",
    )


def active_bytes_per_step(geom: ModelGeometry, concurrent_terminals: int) -> float:
    """Bytes streamed from device memory per batched decode step at concurrency N."""
    n = max(1, int(concurrent_terminals))
    total_weights = float(geom.total_weight_bytes) if geom.total_weight_bytes > 0 else geom.params_total_b * 0.6 * GIB
    dev_weights = float(geom.device_weight_bytes) if geom.device_weight_bytes > 0 else total_weights
    if not geom.is_moe or geom.expert_count <= 1:
        return dev_weights
    # Active parameter ratio against full weight volume, capped by resident device weights.
    active_ratio_1 = min(1.0, max(0.04, geom.params_active_b / max(geom.params_total_b, 1.0)))
    p_single = min(1.0, geom.expert_used_count / float(geom.expert_count))
    # Shared backbone (attention/SSM/norms/head) vs routed expert bank
    shared_bytes = total_weights * max(0.025, active_ratio_1 * 0.38)
    routed_pool_bytes = max(0.0, dev_weights - shared_bytes)
    union_frac = 1.0 - ((1.0 - p_single) ** n)
    return min(dev_weights, shared_bytes + routed_pool_bytes * union_frac)


def _step_overhead_seconds(geom: ModelGeometry, concurrent_terminals: int) -> float:
    """Non-bandwidth per-step latency floor: kernel launches, MoE gather, and CPU-offload sync."""
    n = max(1, int(concurrent_terminals))
    if geom.device != "gpu":
        return 0.0002 * max(1, geom.layers_total // 16)
    # Dense GPU kernel launch ~10us/layer; sparse MoE non-contiguous gather ~42us/layer
    per_layer_s = 0.000042 if geom.is_moe else 0.000010
    overhead_s = geom.layers_total * per_layer_s
    if geom.offloaded_cpu_weight_bytes > 0:
        # Per-layer CPU tensor override (e.g. PLE on DDR5 over PCIe) adds sync + host lookup
        overhead_s += 0.0028 + (0.00035 * n)
    return overhead_s


def parse_workloads_spec(raw: Any) -> List[Dict[str, Any]]:
    """Parse workloads from a list of dicts, JSON string, or 'task[:terminals[:ctx]]' CSV."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            import json

            parsed = json.loads(text)
            if not isinstance(parsed, list):
                raise ValueError("workloads JSON must be a list")
            raw = parsed
        else:
            items: List[Dict[str, Any]] = []
            for idx, chunk in enumerate(text.split(",")):
                part = chunk.strip()
                if not part:
                    continue
                pieces = [p.strip() for p in part.split(":")]
                if len(pieces) > 3 or not pieces[0]:
                    raise ValueError(f"invalid workload token: {part!r}")
                entry: Dict[str, Any] = {"id": f"{pieces[0]}_{idx + 1}", "task": pieces[0]}
                if len(pieces) >= 2 and pieces[1]:
                    entry["terminals"] = int(pieces[1])
                if len(pieces) == 3 and pieces[2]:
                    entry["context_tokens"] = int(pieces[2])
                items.append(entry)
            return [resolve_task_spec(it) for it in items]
    if not isinstance(raw, list):
        raise ValueError("workloads must be a list or string")
    out: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("each workload item must be an object")
        out.append(resolve_task_spec(item))
    return out


def resolve_task_spec(raw: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("workload spec must be a mapping")
    task_name = str(raw.get("task") or raw.get("task_type") or "chat").strip().lower()
    if not task_name:
        raise ValueError("task name cannot be empty")
    base = dict(TASK_PROFILES.get(task_name, TASK_PROFILES["chat"]))
    raw_ctx = raw.get("context_tokens") if raw.get("context_tokens") is not None else raw.get("prompt_tokens")
    if raw_ctx is not None and int(raw_ctx) <= 0:
        raise ValueError("context_tokens must be positive")
    prompt_tokens = max(64, int(raw_ctx) if raw_ctx is not None else int(base["prompt_tokens"]))

    raw_out = raw.get("output_tokens")
    if raw_out is not None and int(raw_out) <= 0:
        raise ValueError("output_tokens must be positive")
    output_tokens = max(16, int(raw_out) if raw_out is not None else int(base["output_tokens"]))

    thinking_ratio = (
        float(raw["thinking_ratio"])
        if raw.get("thinking_ratio") is not None
        else float(base["thinking_ratio"])
    )
    if thinking_ratio < 0 or not math.isfinite(thinking_ratio):
        raise ValueError("thinking_ratio must be >= 0")
    target_latency_s = (
        float(raw["target_latency_s"])
        if raw.get("target_latency_s") is not None
        else float(base["target_latency_s"])
    )
    if target_latency_s <= 0 or not math.isfinite(target_latency_s):
        raise ValueError("target_latency_s must be > 0")
    quality_floor = str(raw.get("quality_floor") or base["quality_floor"]).strip().lower()
    if quality_floor not in _QUALITY_RANK:
        raise ValueError(f"invalid quality_floor: {quality_floor!r}")
    raw_terms = raw.get("terminals") if raw.get("terminals") is not None else raw.get("count")
    if raw_terms is not None and int(raw_terms) <= 0:
        raise ValueError("terminals must be >= 1")
    terminals = int(raw_terms) if raw_terms is not None else 1
    return {
        "id": str(raw.get("id") or task_name),
        "task": task_name,
        "terminals": terminals,
        "prompt_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "thinking_ratio": thinking_ratio,
        "quality_floor": quality_floor,
        "target_latency_s": target_latency_s,
    }


def _detect_bandwidths(hardware_cfg: Mapping[str, Any], live_hw: Optional[Mapping[str, Any]]) -> Tuple[float, float, str]:
    gpus_cfg = list((hardware_cfg or {}).get("gpus") or [])
    gpu_cfg = gpus_cfg[0] if gpus_cfg and isinstance(gpus_cfg[0], dict) else {}
    if gpu_cfg.get("bandwidth_gbps"):
        gpu_bw = float(gpu_cfg["bandwidth_gbps"])
        bw_source = "configured"
    else:
        live_gpus = list((live_hw or {}).get("gpus") or [])
        gpu_name = str(
            (live_gpus[0].get("name") if live_gpus and isinstance(live_gpus[0], dict) else "")
            or gpu_cfg.get("name")
            or ""
        ).lower()
        gpu_bw = DEFAULT_GPU_BW_GBPS
        bw_source = "default_fallback"
        for needle, bw in _GPU_BW_HINTS:
            if needle in gpu_name:
                gpu_bw = bw
                bw_source = f"matched:{needle}"
                break
    ram_cfg = (hardware_cfg or {}).get("ram") or {}
    ram_bw = float(ram_cfg.get("bandwidth_gbps") or DEFAULT_RAM_BW_GBPS)
    return gpu_bw, ram_bw, bw_source


def solve_slot_equation(
    geom: ModelGeometry,
    task: Mapping[str, Any],
    *,
    terminals: int,
    available_mem_bytes: int,
    resident: bool,
    bandwidth_gbps: float,
) -> Dict[str, Any]:
    """Solve unknown memory, throughput, latency, and max-terminal bounds for (geom, task, N)."""
    n = max(1, int(terminals))
    eff_think = 0.0 if geom.thinking_disabled else float(task["thinking_ratio"])
    gen_tokens = int(math.ceil(task["output_tokens"] * (1.0 + eff_think)))
    seq_ctx = int(task["prompt_tokens"]) + gen_tokens

    # Memory equation
    overhead = GPU_RUNTIME_OVERHEAD_BYTES if geom.device == "gpu" else CPU_RUNTIME_OVERHEAD_BYTES
    kv_tokens_needed = n * seq_ctx
    kv_pool_tokens = max(geom.configured_ctx_pool, kv_tokens_needed)
    kv_pool_bytes = int(kv_pool_tokens * geom.kv_bytes_per_token)
    base_cold_bytes = geom.device_weight_bytes + overhead + int(geom.configured_ctx_pool * geom.kv_bytes_per_token) + (
        geom.configured_parallel_slots * geom.fixed_state_bytes_per_seq
    )
    total_cold_bytes = geom.device_weight_bytes + overhead + kv_pool_bytes + (n * geom.fixed_state_bytes_per_seq)
    extra_slots = max(0, n - geom.configured_parallel_slots)
    extra_kv_tokens = max(0, kv_tokens_needed - geom.configured_ctx_pool)
    marginal_bytes = (
        (extra_slots * geom.fixed_state_bytes_per_seq) + int(extra_kv_tokens * geom.kv_bytes_per_token)
        if resident
        else total_cold_bytes
    )
    per_terminal_bytes = geom.fixed_state_bytes_per_seq + int(seq_ctx * geom.kv_bytes_per_token)

    # Throughput & wall-clock equation (memory-bandwidth roofline)
    eff = GPU_BW_EFFICIENCY if geom.device == "gpu" else CPU_BW_EFFICIENCY
    eff_bw_bytes_s = bandwidth_gbps * 1e9 * eff
    step_bytes_n = active_bytes_per_step(geom, n)
    step_bytes_1 = active_bytes_per_step(geom, 1)

    step_time_1 = (step_bytes_1 / eff_bw_bytes_s) + _step_overhead_seconds(geom, 1)
    tps_single = 1.0 / max(1e-6, step_time_1)
    # Batch decode step streams step_bytes_n + active KV read across n sequences + step sync floor
    kv_read_step = n * (task["prompt_tokens"] + gen_tokens * 0.5) * geom.kv_bytes_per_token
    step_time_n = ((step_bytes_n + kv_read_step) / eff_bw_bytes_s) + _step_overhead_seconds(geom, n)
    agg_tps = n / max(1e-6, step_time_n)
    per_term_tps = agg_tps / n

    # Prompt prefill rate scales over single-token decode by GEMM ubatch reuse factor
    prefill_reuse = 18.0 if geom.device == "gpu" else 22.0
    prefill_tps_total = tps_single * prefill_reuse
    prefill_s = (n * task["prompt_tokens"]) / max(1.0, prefill_tps_total)
    decode_s = gen_tokens / max(0.1, per_term_tps)
    wall_s = prefill_s + decode_s

    # Total memory-bandwidth gigabytes moved per terminal (the physical compute cost)
    bw_gb_per_terminal = (
        (task["prompt_tokens"] / prefill_reuse) * (step_bytes_1 / GIB)
        + gen_tokens * ((step_bytes_n / n) / GIB)
    )

    # Solve maximum feasible terminals N_max under memory, KV pool, and latency SLA
    budget_for_marginal = available_mem_bytes if resident else (available_mem_bytes - geom.device_weight_bytes - overhead)
    if resident:
        # Configured pool & slots are already paid inside resident footprint
        free_after_base = max(0, available_mem_bytes)
        max_extra_by_mem = int(free_after_base // max(1, per_terminal_bytes))
        max_by_mem = geom.configured_parallel_slots + max_extra_by_mem
    else:
        max_by_mem = int(max(0, budget_for_marginal) // max(1, per_terminal_bytes))

    max_by_kv = (
        int(geom.configured_ctx_pool // max(1, seq_ctx))
        if seq_ctx <= geom.per_slot_ctx_cap
        else 0
    )

    # Search N_sla (monotone wall_s(k) <= target_latency_s, bounded at 64)
    target_s = float(task["target_latency_s"])
    max_by_sla = 0
    for k in range(1, 65):
        sb_k = active_bytes_per_step(geom, k)
        kv_k = k * (task["prompt_tokens"] + gen_tokens * 0.5) * geom.kv_bytes_per_token
        st_k = ((sb_k + kv_k) / eff_bw_bytes_s) + _step_overhead_seconds(geom, k)
        tps_k = 1.0 / max(1e-6, st_k)
        w_k = ((k * task["prompt_tokens"]) / max(1.0, prefill_tps_total)) + (gen_tokens / max(0.1, tps_k))
        if w_k <= target_s:
            max_by_sla = k
        else:
            break

    caps = {
        "memory": max_by_mem,
        "configured_kv_pool": max_by_kv,
        "latency_sla": max_by_sla,
    }
    max_feasible = min(caps.values())
    bottleneck = min(caps, key=lambda k: caps[k])
    fits_now = (marginal_bytes <= available_mem_bytes) and (n <= max_by_kv) and (seq_ctx <= geom.per_slot_ctx_cap)

    return {
        "slot_id": geom.slot_id,
        "model_id": geom.model_id,
        "device": geom.device,
        "resident": resident,
        "terminals_evaluated": n,
        "fits_configured_pool_and_memory": fits_now,
        "meets_latency_sla": wall_s <= target_s,
        "quality_matches_floor": _QUALITY_RANK[geom.quality_tier] >= _QUALITY_RANK[task["quality_floor"]],
        "solved_unknowns": {
            "sequence_context_tokens": seq_ctx,
            "generated_tokens_with_thinking": gen_tokens,
            "per_terminal_state_mib": round(per_terminal_bytes / MIB, 2),
            "marginal_memory_needed_mib": round(marginal_bytes / MIB, 1),
            "cold_total_memory_mib": round(total_cold_bytes / MIB, 1),
            "base_configured_footprint_mib": round(base_cold_bytes / MIB, 1),
            "active_weights_per_step_gib": round(step_bytes_n / GIB, 3),
            "bandwidth_moved_per_terminal_gib": round(bw_gb_per_terminal, 2),
            "estimated_tps_single": round(tps_single, 1),
            "estimated_tps_aggregate": round(agg_tps, 1),
            "estimated_tps_per_terminal": round(per_term_tps, 1),
            "estimated_prefill_seconds": round(prefill_s, 2),
            "estimated_decode_seconds": round(decode_s, 2),
            "estimated_wall_seconds": round(wall_s, 2),
        },
        "bounds": {
            "max_feasible_terminals": max_feasible,
            "max_by_memory": max_by_mem,
            "max_by_configured_kv_pool": max_by_kv,
            "max_by_latency_sla": max_by_sla,
            "configured_parallel_slots": geom.configured_parallel_slots,
            "bottleneck": bottleneck,
        },
    }


def solve_fleet_allocation(
    *,
    slots: Iterable[Mapping[str, Any]],
    slot_defaults: Optional[Mapping[str, Any]] = None,
    gpu_profiles: Optional[Mapping[str, Mapping[str, Any]]] = None,
    gpu_slot_id: str = "slot_chat",
    loaded_gpu_profile: Optional[str] = None,
    healthy_slot_ids: Optional[Iterable[str]] = None,
    hardware_cfg: Optional[Mapping[str, Any]] = None,
    context_policy: Optional[Mapping[str, Any]] = None,
    live_hardware: Optional[Mapping[str, Any]] = None,
    workloads: Optional[Iterable[Mapping[str, Any]]] = None,
    models_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically solve unknown compute demand and allocate terminals across fleet slots."""
    hw_cfg = hardware_cfg or {}
    ctx_pol = context_policy or {}
    healthy = set(healthy_slot_ids or ())
    if live_hardware is not None and hasattr(live_hardware, "to_dict"):
        live_hardware = live_hardware.to_dict()

    # 1. Resolve live vs configured memory budgets
    margin_vram_bytes = int(float(ctx_pol.get("vram_safety_margin_gb", 1.0) or 1.0) * GIB)
    ram_cfg = hw_cfg.get("ram") or {}
    margin_ram_bytes = int(float(ram_cfg.get("reserved_gb", 8.0) or 8.0) * GIB)

    live_gpus = list((live_hardware or {}).get("gpus") or [])
    live_ram = (live_hardware or {}).get("ram") or {}
    if live_gpus:
        vram_total_bytes = sum(int(g.get("total_vram_mb", 0)) for g in live_gpus) * MIB
        vram_free_raw = sum(int(g.get("free_vram_mb", 0)) for g in live_gpus) * MIB
        vram_source = "live_nvidia_smi"
    else:
        cfg_gpus = list(hw_cfg.get("gpus") or [])
        vram_gb = float(cfg_gpus[0].get("vram_gb", 24.0)) if cfg_gpus else 24.0
        vram_total_bytes = int(vram_gb * GIB)
        vram_free_raw = vram_total_bytes
        vram_source = "configured_static"

    if live_ram.get("available_mb"):
        ram_total_bytes = int(live_ram.get("total_mb", 0)) * MIB
        ram_free_raw = int(live_ram["available_mb"]) * MIB
        ram_source = "live_psutil"
    else:
        ram_total_bytes = int(float(ram_cfg.get("total_gb", 64.0)) * GIB)
        ram_free_raw = int(float(ram_cfg.get("available_gb", 48.0)) * GIB)
        ram_source = "configured_static"

    vram_avail_bytes = max(0, vram_free_raw - margin_vram_bytes)
    ram_avail_bytes = max(0, ram_free_raw - (0 if ram_source == "live_psutil" else margin_ram_bytes))
    gpu_bw, ram_bw, bw_source = _detect_bandwidths(hw_cfg, live_hardware)

    # 2. Extract geometry for each enabled slot (merging slot_defaults + active GPU profile)
    geometries: List[ModelGeometry] = []
    resident_map: Dict[str, bool] = {}
    defaults_dict = dict(slot_defaults or {})
    for raw_slot in slots:
        if not raw_slot.get("enabled", True):
            continue
        merged = {**defaults_dict, **dict(raw_slot)}
        if vram_total_bytes and not merged.get("vram_budget_bytes"):
            merged["vram_budget_bytes"] = vram_total_bytes
        sid = str(merged.get("id") or "")
        if gpu_profiles and sid == gpu_slot_id:
            prof_key = (
                loaded_gpu_profile
                or str(merged.get("hermes_gpu_profile") or "").strip()
                or next(iter(gpu_profiles), None)
            )
            if prof_key and prof_key in gpu_profiles:
                prof = dict(gpu_profiles[prof_key])
                if "model_path" in prof and "model_id" not in prof:
                    merged.pop("model_id", None)
                merged.update(prof)
        geom = extract_slot_geometry(merged, models_dir=models_dir)
        geometries.append(geom)
        resident_map[sid] = (sid in healthy) if healthy_slot_ids is not None else False

    # 3. Default reference workloads when caller sends GET / empty list
    raw_workloads = list(workloads) if workloads else [
        {"id": "interactive_chat", "task": "chat", "terminals": 1},
        {"id": "sub_agents", "task": "sub_agent_task", "terminals": 3},
        {"id": "background_utility", "task": "utility", "terminals": 2},
    ]
    resolved_workloads = [resolve_task_spec(w) for w in raw_workloads]

    # 4. Per-slot baseline matrix across standard reference tasks
    slot_summaries: List[Dict[str, Any]] = []
    for geom in geometries:
        bw = gpu_bw if geom.device == "gpu" else ram_bw
        avail = vram_avail_bytes if geom.device == "gpu" else ram_avail_bytes
        res = resident_map.get(geom.slot_id, False)
        ref_task = resolve_task_spec({"task": "chat" if geom.device == "gpu" else "utility", "terminals": 1})
        solved_1 = solve_slot_equation(
            geom, ref_task, terminals=1, available_mem_bytes=avail, resident=res, bandwidth_gbps=bw
        )
        slot_summaries.append({
            "slot_id": geom.slot_id,
            "model_id": geom.model_id,
            "device": geom.device,
            "resident": res,
            "architecture": geom.architecture,
            "params_total_b": geom.params_total_b,
            "params_active_b": geom.params_active_b,
            "is_moe": geom.is_moe,
            "layers": {
                "total": geom.layers_total,
                "full_attention": geom.layers_full_attn,
                "linear_recurrent": geom.layers_linear,
                "sliding_window": geom.layers_swa,
            },
            "kv_bytes_per_token": geom.kv_bytes_per_token,
            "fixed_state_mib_per_terminal": round(geom.fixed_state_bytes_per_seq / MIB, 2),
            "configured_ctx_pool": geom.configured_ctx_pool,
            "per_slot_ctx_cap": geom.per_slot_ctx_cap,
            "configured_parallel_slots": geom.configured_parallel_slots,
            "thinking_disabled": geom.thinking_disabled,
            "quality_tier": geom.quality_tier,
            "confidence": geom.confidence,
            "reference_capacity": solved_1["bounds"],
            "reference_single_terminal": solved_1["solved_unknowns"],
        })

    # 5. Deterministic greedy multi-terminal allocation across slots
    # Sort workloads: higher quality_floor first, then larger prompt context
    rem_vram = vram_avail_bytes
    rem_ram = ram_avail_bytes
    slot_used_ctx: Dict[str, int] = {g.slot_id: 0 for g in geometries}
    slot_used_terms: Dict[str, int] = {g.slot_id: 0 for g in geometries}
    slot_loaded_sim: Dict[str, bool] = dict(resident_map)

    assignments: List[Dict[str, Any]] = []
    unallocated_total = 0

    ordered_workloads = sorted(
        resolved_workloads,
        key=lambda w: (-_QUALITY_RANK[w["quality_floor"]], -w["prompt_tokens"]),
    )

    for wl in ordered_workloads:
        needed = wl["terminals"]
        splits: List[Dict[str, Any]] = []

        # Rank candidate slots: quality match first, resident first, GPU for strong/medium, CPU for small if GPU tight
        def _slot_rank(g: ModelGeometry) -> Tuple[int, int, int]:
            q_ok = 1 if _QUALITY_RANK[g.quality_tier] >= _QUALITY_RANK[wl["quality_floor"]] else 0
            dev_pref = 1 if (g.device == "gpu" and wl["quality_floor"] != "small") or (
                g.device == "cpu" and wl["quality_floor"] == "small" and len(geometries) > 1
            ) else 0
            # Actually prefer GPU even for small if GPU has free configured parallel slots and is already resident
            if g.device == "gpu" and slot_loaded_sim.get(g.slot_id) and slot_used_terms[g.slot_id] < g.configured_parallel_slots:
                dev_pref = 2
            return (-q_ok, -dev_pref, -int(slot_loaded_sim.get(g.slot_id, False)))

        for geom in sorted(geometries, key=_slot_rank):
            if needed <= 0:
                break
            bw = gpu_bw if geom.device == "gpu" else ram_bw
            avail = rem_vram if geom.device == "gpu" else rem_ram
            is_res = slot_loaded_sim.get(geom.slot_id, False)

            eff_think = 0.0 if geom.thinking_disabled else float(wl["thinking_ratio"])
            gen_tok = int(math.ceil(wl["output_tokens"] * (1.0 + eff_think)))
            seq_ctx = int(wl["prompt_tokens"]) + gen_tok
            if seq_ctx > geom.per_slot_ctx_cap:
                continue

            rem_kv_tokens = max(0, geom.configured_ctx_pool - slot_used_ctx[geom.slot_id])
            max_fit_kv = rem_kv_tokens // max(1, seq_ctx)
            if max_fit_kv <= 0:
                continue

            # Check how many of `needed` fit in memory on this slot
            take = 0
            take_eval = None
            for k in range(min(needed, max_fit_kv), 0, -1):
                total_terms_on_slot = slot_used_terms[geom.slot_id] + k
                ev = solve_slot_equation(
                    geom,
                    wl,
                    terminals=total_terms_on_slot,
                    available_mem_bytes=avail,
                    resident=is_res,
                    bandwidth_gbps=bw,
                )
                marg = int(ev["solved_unknowns"]["marginal_memory_needed_mib"] * MIB)
                if marg <= avail:
                    take = k
                    take_eval = ev
                    break

            if take > 0 and take_eval is not None:
                marg_bytes = int(take_eval["solved_unknowns"]["marginal_memory_needed_mib"] * MIB)
                if geom.device == "gpu":
                    rem_vram = max(0, rem_vram - marg_bytes)
                else:
                    rem_ram = max(0, rem_ram - marg_bytes)
                slot_loaded_sim[geom.slot_id] = True
                slot_used_terms[geom.slot_id] += take
                slot_used_ctx[geom.slot_id] += take * seq_ctx
                needed -= take
                splits.append({
                    "slot_id": geom.slot_id,
                    "model_id": geom.model_id,
                    "device": geom.device,
                    "allocated_terminals": take,
                    "quality_matches_floor": _QUALITY_RANK[geom.quality_tier] >= _QUALITY_RANK[wl["quality_floor"]],
                    "solved_for_slot_concurrency": take_eval["solved_unknowns"],
                    "meets_latency_sla": take_eval["meets_latency_sla"],
                })

        unallocated_total += needed
        assignments.append({
            "workload_id": wl["id"],
            "task": wl["task"],
            "requested_terminals": wl["terminals"],
            "allocated_terminals": wl["terminals"] - needed,
            "unallocated_terminals": needed,
            "placements": splits,
            "reason_code": "allocated_full" if needed == 0 else ("allocated_partial" if splits else "insufficient_capacity"),
        })

    return {
        "ok": True,
        "feasible": unallocated_total == 0,
        "unallocated_terminals": unallocated_total,
        "equations": {
            "memory": "Mem(N, C) = W_device + Overhead + N * S_fixed + max(Pool_cfg, N * C) * b_kv",
            "moe_active_bytes": "W_active(N) = W_shared + W_routed * (1 - (1 - k / E)^N)",
            "decode_tps": "TPS_agg(N) = (N * eta * BW) / (W_active(N) + N * C_avg * b_kv)",
            "wall_clock_s": "t_wall(N) = (N * C_in) / PP_tps + (C_out * (1 + rho_think)) / (TPS_agg(N) / N)",
        },
        "hardware_budget": {
            "vram_source": vram_source,
            "vram_total_mib": round(vram_total_bytes / MIB, 1),
            "vram_usable_before_mib": round(vram_avail_bytes / MIB, 1),
            "vram_remaining_after_mib": round(rem_vram / MIB, 1),
            "vram_safety_margin_mib": round(margin_vram_bytes / MIB, 1),
            "ram_source": ram_source,
            "ram_total_mib": round(ram_total_bytes / MIB, 1),
            "ram_usable_before_mib": round(ram_avail_bytes / MIB, 1),
            "ram_remaining_after_mib": round(rem_ram / MIB, 1),
            "gpu_bandwidth_gbps": gpu_bw,
            "ram_bandwidth_gbps": ram_bw,
            "bandwidth_source": bw_source,
        },
        "slots": slot_summaries,
        "slot_utilization_after": {
            g.slot_id: {
                "terminals_assigned": slot_used_terms[g.slot_id],
                "configured_parallel_slots": g.configured_parallel_slots,
                "ctx_tokens_reserved": slot_used_ctx[g.slot_id],
                "configured_ctx_pool": g.configured_ctx_pool,
            }
            for g in geometries
        },
        "workloads": assignments,
        "supported_tasks": sorted(TASK_PROFILES.keys()),
    }
