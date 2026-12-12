"""Health, fleet telemetry/control, cookbook, routing catalog, agents, swarm, and A2A routes."""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Awaitable, Callable, Dict

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from local_model_router.a2a.card import agent_card, skill_ids
from local_model_router.execution import InventorySnapshot, PlanRequest, build_plan
from local_model_router.harnesses import HarnessConfigError
from local_model_router.helpers import budget_engine
from local_model_router.helpers.llama_cpp_manager import BackendManager
from local_model_router.helpers.tier_observation import (
    observation_sources,
    proposal_for_status,
    read_ready_demand,
    reading_from_compute,
    reservations_from_manager,
)
from local_model_router.helpers.workload_forecast import forecast_headroom, read_workload_signal
from local_model_router.routing.aliases import public_aliases
from local_model_router.routing.catalog import apply_evaluation_hints, build_slot_candidates
from .live_jobs import read_live_jobs
from .live_view import build_live_view
from .agent_library import (
    AGENT_INPUT_MAX_BYTES,
    AgentRunFailed,
    AgentRunTimeout,
    AgentRunnerUnavailable,
    run_agent,
)
from .context import (
    SERVICE_LOGGER,
    _SERVICE_NAME,
    _VERSION,
    RouterContext,
    _authorized,
    _dict_or_empty,
    _openai_error,
    resolve_app_hook,
)
from .fleet_control import FleetControlError
from .fleet_manager import (
    AgentIdentity,
    context_windows_from_slots,
    fleet_config_from_env,
    identity_from_headers,
    slots_model_snapshot,
)
from .models_listing import list_models
from .routing_intent import RoutingIntentRequest
from .swarm_gate import SwarmError, SwarmPolicyError, SwarmTerminalSpec


async def health(ctx: RouterContext, request: Request) -> JSONResponse:
    client_host = request.client.host if request.client else ""
    is_loopback = client_host in {"127.0.0.1", "::1", "localhost", "testclient"}
    payload: Dict[str, Any] = {
        "status": "ok",
        "service": _SERVICE_NAME,
        "version": _VERSION,
    }
    if (not ctx.api_key and is_loopback) or (bool(ctx.api_key) and _authorized(request, ctx.api_key)):
        payload["config_path"] = ctx.observer.config_path
    return JSONResponse(payload)


async def slots(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse(ctx.observer.get_slots())


async def config_preview(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse(ctx.observer.get_config_preview())


async def routing_preview(ctx: RouterContext, request: Request) -> JSONResponse:
    role = request.query_params.get("role", "chat")
    result = await ctx.observer.get_routing_preview(role)
    return JSONResponse(result)


async def health_slots(ctx: RouterContext, request: Request) -> JSONResponse:
    results = await ctx.observer.get_slots_health()
    return JSONResponse(results)


def _slot_queue_rows(ctx: RouterContext) -> Dict[str, Any]:
    slots = getattr(ctx, "slot_queues", None)
    if slots is None:
        return {}
    return {
        name: {"mode": "bounded", **queue.snapshot()}
        for name, queue in slots.items()
        if name not in {"local", "local:scribe"}
    }


async def fleet_live(ctx: RouterContext, request: Request) -> JSONResponse:
    """What is running now. Missing sources stay null; prompts stay out."""
    jobs = await asyncio.to_thread(read_live_jobs)
    return JSONResponse(build_live_view(ctx, jobs))


async def fleet_capacity(ctx: RouterContext, request: Request) -> JSONResponse:
    """Live capacity snapshot and admission-reason counts. No prompt bodies."""
    if ctx.capacity is None:
        return JSONResponse({"ok": False, "slots": {}, "reasons": {}, "queues": {}})
    await ctx.triggers.reconcile_fanout(ctx)
    payload = ctx.capacity.snapshot()
    payload["queues"] = {
        **payload.get("queues", {}),
        "local": {"mode": "bounded", **ctx.queue.snapshot()},
        "local:scribe": {"mode": "bounded", **ctx.admission_queues["local:scribe"].snapshot()},
    }
    return JSONResponse(payload)


def _reservation_error(code: str, status: int) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code}, status_code=status)


async def fleet_capacity_reserve(ctx: RouterContext, request: Request) -> JSONResponse:
    """Reserve Pi fanout members and return ``B(N)``. No prompt bodies."""
    if ctx.capacity is None:
        return _reservation_error("capacity_unavailable", 503)
    try:
        body = await request.json()
    except Exception:
        return _reservation_error("invalid_json", 400)
    if not isinstance(body, dict):
        return _reservation_error("invalid_json", 400)
    try:
        agent = identity_from_headers(request.headers, body)
    except ValueError:
        return _reservation_error("invalid_priority", 422)
    group = body.get("group") or agent.parallel_group
    header_group = str(request.headers.get("x-parallel-group") or "").strip()
    if header_group and group and str(group) != header_group:
        return _reservation_error("group_mismatch", 400)
    ttl = body.get("ttl_seconds", body.get("ttl", 3600))
    try:
        reserved = ctx.capacity.reservations.reserve(
            str(group or ""),
            body.get("members"),
            ttl,
            agent_id=agent.agent_id,
        )
    except ValueError as exc:
        return _reservation_error(str(exc), 400)
    await ctx.triggers.reconcile_fanout(ctx)
    budget = ctx.capacity.snapshot()["context_budget"]
    return JSONResponse({
        "ok": True,
        **reserved,
        "context_budget": budget["budget_tokens"],
        "pool_tokens": budget["pool_tokens"],
        "margin_tokens": budget["margin_tokens"],
        "n_eff": budget["n_eff"],
        "active_reservations": budget["active_reservations"],
        "cooling": budget["cooling"],
        "fanout_shifts_hermes": budget["fanout_shifts_hermes"],
        "agent_id": agent.agent_id,
        "parallel_group": agent.parallel_group or str(group or ""),
    })


async def fleet_capacity_release(ctx: RouterContext, request: Request) -> JSONResponse:
    """Drop one fanout member. A missing member is already released."""
    if ctx.capacity is None:
        return _reservation_error("capacity_unavailable", 503)
    group = str(request.path_params.get("group") or "")
    member = str(request.path_params.get("member") or "")
    try:
        released = ctx.capacity.reservations.release(group, member)
    except ValueError as exc:
        return _reservation_error(str(exc), 400)
    await ctx.triggers.reconcile_fanout(ctx)
    budget = ctx.capacity.snapshot()["context_budget"]
    return JSONResponse({
        "ok": True,
        "released": released,
        "group": group,
        "member": member,
        "context_budget": budget["budget_tokens"],
        "n_eff": budget["n_eff"],
        "active_reservations": budget["active_reservations"],
        "cooling": budget["cooling"],
        "fanout_shifts_hermes": budget["fanout_shifts_hermes"],
    })


async def fleet_status(ctx: RouterContext, request: Request) -> JSONResponse:
    slots = ctx.observer.get_slots()
    snapshot = slots_model_snapshot(slots)
    context_windows = context_windows_from_slots(slots)
    snapshot_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    if snapshot_json != ctx.last_observer_snapshot["json"]:
        ctx.last_observer_snapshot["json"] = snapshot_json
        await asyncio.to_thread(ctx.store.record_model_snapshot, "observer_slots", snapshot)
    agents, request_summary, (vram, compute) = await asyncio.gather(
        asyncio.to_thread(ctx.store.list_agents),
        asyncio.to_thread(ctx.store.request_summary),
        ctx.compute_status(),
    )
    managed_slots = await ctx.fleet_control.status() if ctx.control_enabled and ctx.supports_start_stop else {}
    runtime_fields = (
        "running",
        "healthy",
        "failure_code",
        "exit_code",
        "restart_count",
        "uptime_s",
    )
    for slot in slots:
        managed = managed_slots.get(str(slot.get("id") or ""))
        if managed:
            slot["runtime"] = {field: managed.get(field) for field in runtime_fields}
    observed_at = time.time()
    signal_source, stats, event_report = _workload_readers(ctx)
    manager = ctx.shared_manager if ctx.shared_manager is not None else BackendManager._instance
    reservations = reservations_from_manager(
        manager,
        [str(slot.get("id") or "") for slot in slots if slot.get("id")],
    )
    return JSONResponse(
        {
            "ok": True,
            "service": "a0-fleet-manager",
            "version": _VERSION,
            "config": fleet_config_from_env(),
            "queue": ctx.queue.snapshot(),
            "queues": {
                "local": {"mode": "bounded", **ctx.queue.snapshot()},
                **_slot_queue_rows(ctx),
                "local:scribe": {"mode": "bounded", **ctx.admission_queues["local:scribe"].snapshot()},
                **{
                    f"upstream:{upstream.name}": (
                        {"mode": "bounded", **ctx.admission_queues[f"upstream:{upstream.name}"].snapshot()}
                        if f"upstream:{upstream.name}" in ctx.admission_queues
                        else {
                            "mode": "delegated",
                            "active": None,
                            "queued": None,
                            "max_active": None,
                            "max_queue": None,
                        }
                    )
                    for upstream in ctx.upstreams
                },
            },
            "agents": {
                "count": len(agents),
                "items": agents,
            },
            "requests": request_summary,
            "vram": vram,
            "compute": compute,
            "tier_proposal": proposal_for_status(
                compute,
                now=observed_at,
                samples=ctx.tier_samples,
                current_tier=ctx.observer.verified_compute_tier(),
                demand=read_ready_demand(ctx.ready_demand_source),
                reservations=reservations,
            ),
            "workload_forecast": forecast_headroom(
                reading_from_compute(compute),
                signal=read_workload_signal(signal_source),
                stats=stats,
                reservations=reservations,
                now=observed_at,
            ),
            "workload_events": event_report,
            "observation_sources": observation_sources(
                tier_source=ctx.observer.compute_tier_source(),
                demand_source=ctx.ready_demand_source,
                manager=manager,
                signal_source=signal_source,
            ),
            "slots": slots,
            "model_residency": snapshot,
            "context_windows": context_windows,
            "docker_socket_enabled": ctx.control_enabled and ctx.fleet_backend == "docker",
            "fleet_control": {
                "enabled": ctx.control_enabled,
                "backend": ctx.fleet_backend,
                "supports_start_stop": ctx.supports_start_stop,
            },
        }
    )


def control_gated(
    ctx: RouterContext,
    handler: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    async def wrapper(request: Request) -> Response:
        if not ctx.control_enabled:
            return _openai_error(
                "fleet control is disabled on this router; "
                "set A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1 and restart to enable slot start/stop",
                "fleet_control_disabled",
                403,
            )
        if ctx.fleet_backend == "remote":
            return _openai_error(
                "fleet backend is externally managed; start or stop its model servers outside Imperium",
                "remote_backend_unmanaged",
                409,
            )
        return await handler(request)

    return wrapper


async def _run_control(ctx: RouterContext, request: Request, action: str, *, reason: str | None = None) -> Response:
    slot_id = request.path_params.get("slot_id", "")
    try:
        if action == "start":
            if ctx.hermes_watcher is not None and slot_id == ctx.hermes_watcher.cfg.slot_id:
                ctx.hermes_watcher.reset_retry_budget()
            payload = await ctx.fleet_control.start_slot(slot_id)
        elif action == "stop":
            payload = await ctx.fleet_control.stop_slot(slot_id, reason=reason)
        elif action == "start_all":
            if ctx.hermes_watcher is not None:
                ctx.hermes_watcher.reset_retry_budget()
            payload = await ctx.fleet_control.start_all()
        else:
            payload = await ctx.fleet_control.stop_all()
    except FleetControlError as exc:
        return _openai_error(exc.message, exc.code, exc.status_code, error_type="server_error")
    except Exception as exc:  # pragma: no cover - defensive
        SERVICE_LOGGER.error("Fleet control action=%s failed (%s)", action, type(exc).__name__)
        return _openai_error(
            "fleet control action failed",
            "fleet_control_failed",
            502,
            error_type="server_error",
        )
    return JSONResponse(payload)


async def cookbook(ctx: RouterContext, request: Request) -> JSONResponse:
    import yaml

    from local_model_router.cookbook.engine import build_report

    try:
        with open(ctx.observer.config_path, encoding="utf-8") as fh:
            fleet_conf = yaml.safe_load(fh) or {}
    except Exception:
        fleet_conf = {}

    models_dir = (
        str(ctx.setup_engine._read_json(ctx.setup_engine.settings_path).get("models_dir") or "").strip()
        or os.environ.get("LLAMA_MODELS_DIR", "").strip()
        or str((fleet_conf.get("global") or {}).get("models_dir", "") or "").strip()
        or str(ctx.setup_engine.models_dir)
    )
    if not models_dir or not os.path.isdir(models_dir):
        return JSONResponse(
            {
                "ok": False,
                "error": "models_dir_not_configured",
                "detail": (
                    "Point the cookbook at your GGUF folder: set LLAMA_MODELS_DIR "
                    "in .env or global.models_dir in conf/llama_cpp_servers.yaml."
                ),
                "models_dir": models_dir or None,
            }
        )

    now = time.time()
    force = request.query_params.get("refresh") == "1"
    if (
        not force
        and ctx.cookbook_cache["report"] is not None
        and ctx.cookbook_cache["key"] == models_dir
        and now - ctx.cookbook_cache["at"] < 60
    ):
        return JSONResponse(ctx.cookbook_cache["report"])

    report = await asyncio.to_thread(
        build_report,
        models_dir,
        fleet_conf.get("hardware") or {},
        fleet_conf.get("context_policy") or {},
    )
    report["ok"] = True
    ctx.cookbook_cache.update({"key": models_dir, "at": now, "report": report})
    return JSONResponse(report)


_LOCAL_CLIENTS = {"127.0.0.1", "::1", "localhost", "testclient"}
_EMPTY_EVENTS = {"accepted": 0, "learned": 0, "duplicates": 0}


def _workload_readers(ctx: RouterContext) -> tuple[Any, Any, dict[str, int]]:
    """Prefer an explicit test source. Otherwise use delivered Studio events."""
    events = ctx.studio_events
    report = events.delivery_report() if hasattr(events, "delivery_report") else dict(_EMPTY_EVENTS)
    explicit = ctx.workload_signal_source
    if explicit is not None:
        if hasattr(explicit, "delivery_report"):
            report = explicit.delivery_report()
        return explicit, ctx.workload_stats, report
    if report["accepted"] > 0:
        return events, getattr(events, "stats", None), report
    return None, ctx.workload_stats, report


async def fleet_workload_event(ctx: RouterContext, request: Request) -> Response:
    """Accept one local Studio event. The body is not logged or returned.

    This route requires a configured bearer key. Other fleet routes stay open
    when no key is configured.
    """
    if not ctx.api_key or not _authorized(request, ctx.api_key):
        return JSONResponse(
            {"error": "unauthorized", "detail": "missing or invalid bearer token"},
            status_code=401,
        )
    host = request.client.host if request.client else ""
    if host not in _LOCAL_CLIENTS:
        return JSONResponse(
            {"ok": False, "delivered": False, "learned": False, "duplicate": False, "reason": "loopback_only"},
            status_code=403,
        )
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "delivered": False, "learned": False, "duplicate": False, "reason": "rejected"},
            status_code=400,
        )
    events = ctx.studio_events
    if events is None:
        from local_model_router.helpers.studio_lifecycle import StudioLifecycle

        events = StudioLifecycle()
        ctx.studio_events = events
    result = events.accept_event(body)
    return JSONResponse({"ok": result["delivered"], **result}, status_code=200 if result["delivered"] else 400)


async def fleet_slot_start(ctx: RouterContext, request: Request) -> Response:
    resp = await _run_control(ctx, request, "start")
    if resp.status_code < 400 and request.path_params.get("slot_id") == ctx.triggers.policy.gpu_primary_slot:
        await ctx.triggers.on_studio_lease_change(ctx, active=False)
    return resp


async def fleet_slot_stop(ctx: RouterContext, request: Request) -> Response:
    reason = None
    if "application/json" in request.headers.get("content-type", ""):
        try:
            body = await request.json()
        except Exception:
            return _openai_error(
                "request body is not valid JSON",
                "invalid_json",
                400,
            )
        if not isinstance(body, dict):
            return _openai_error(
                "request body must be a JSON object",
                "invalid_request_body",
                400,
            )
        raw = body.get("reason")
        if raw is not None and not isinstance(raw, str):
            return _openai_error(
                "reason must be a string",
                "invalid_request_body",
                400,
            )
        reason = raw or None
    resp = await _run_control(ctx, request, "stop", reason=reason)
    if (
        resp.status_code < 400
        and reason == "studio_lease"
        and request.path_params.get("slot_id") == ctx.triggers.policy.gpu_primary_slot
    ):
        await ctx.triggers.on_studio_lease_change(ctx, active=True)
    return resp


async def fleet_start_all(ctx: RouterContext, request: Request) -> Response:
    return await _run_control(ctx, request, "start_all")


async def fleet_stop_all(ctx: RouterContext, request: Request) -> Response:
    return await _run_control(ctx, request, "stop_all")


async def fleet_prepare_shutdown(ctx: RouterContext, request: Request) -> Response:
    from local_model_router.setup.engine import safe_stop_request_id, safe_stop_token

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    attributed = bool(body.get("cause") or body.get("actor") or request.headers.get("x-request-id"))
    if ctx.shutdown_info.get("first") is None:
        ctx.shutdown_info["first"] = {
            "cause": safe_stop_token(body.get("cause"), "prepare_shutdown"),
            "actor": safe_stop_token(body.get("actor") or request.headers.get("x-app-id"), "local_operator"),
            "request_id": safe_stop_request_id(request.headers.get("x-request-id")),
            "state": "stopped_confirmed",
            "requested_at": time.time(),
        }
    stop_meta = dict(ctx.shutdown_info["first"])
    stop_headers = {
        "x-imperium-stop-cause": str(stop_meta["cause"]),
        "x-imperium-stop-actor": str(stop_meta["actor"]),
        "x-imperium-stop-state": str(stop_meta["state"]),
    }
    watcher_task = ctx.watcher_task_ref.get("task")
    if watcher_task is not None and not watcher_task.done():
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)
    ctx.watcher_task_ref["task"] = None
    if ctx.hermes_watcher is not None:
        await ctx.hermes_watcher.stop()
    if not ctx.control_enabled or not ctx.supports_start_stop:
        out: dict[str, Any] = {"ok": True, "action": "prepare_shutdown", "results": {}}
        if attributed:
            out["stop"] = stop_meta
        return JSONResponse(out, headers=stop_headers)
    resp = await _run_control(ctx, request, "stop_all")
    if attributed and isinstance(resp, JSONResponse) and resp.status_code == 200:
        try:
            payload = json.loads(bytes(resp.body).decode("utf-8"))
            if isinstance(payload, dict):
                payload["stop"] = stop_meta
                return JSONResponse(payload, status_code=resp.status_code, headers=stop_headers)
        except Exception:
            pass
    for hdr_k, hdr_v in stop_headers.items():
        resp.headers[hdr_k] = hdr_v
    return resp


async def fleet_agents(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "agents": ctx.store.list_agents()})


async def fleet_agents_register(ctx: RouterContext, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json", "detail": "request body is not valid JSON"}, status_code=400)

    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request_body"}, status_code=400)

    try:
        agent = identity_from_headers(
            {
                "x-agent-id": str(body.get("agent_id") or "anonymous").strip() or "anonymous",
                "x-agent-type": str(body.get("agent_type") or "custom").strip() or "custom",
                "x-priority": str(body.get("priority") or "normal").strip().lower(),
            }
        )
    except ValueError as exc:
        return JSONResponse({"error": "invalid_priority", "detail": str(exc)}, status_code=422)

    registered = ctx.store.register_agent(agent, metadata=_dict_or_empty(body.get("metadata")))
    return JSONResponse({"ok": True, "agent": registered})


async def backends(ctx: RouterContext, request: Request) -> JSONResponse:
    fleet_entry = {
        "name": "local_fleet",
        "type": "llama_cpp_fleet",
        "enabled": True,
        "serves_inference": True,
        "slots": ctx.observer.get_slots(),
    }
    return JSONResponse({
        "backends": [fleet_entry] + [upstream.describe() for upstream in ctx.upstreams],
    })


async def compute_budget_endpoint(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse(budget_engine.compute_budget(ctx.upstreams))


async def apps_list(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse({"apps": ctx.app_profiles.list_profiles()})


def routing_catalog_models(ctx: RouterContext) -> list[Dict[str, Any]]:
    slots_with_health: list[Dict[str, Any]] = []
    for slot in apply_evaluation_hints(
        ctx.observer.get_slots(), ctx.store.latest_model_snapshot("model_evaluation")
    ):
        row = dict(slot)
        # /routing/models is read-only and fast; avoid live probes here.
        row.setdefault("health", row.get("health") or "unknown")
        slots_with_health.append(row)
    models: list[Dict[str, Any]] = []
    for alias, role in sorted(public_aliases().items()):
        normalized_role = str(role or "chat")
        models.append({
            "id": f"alias:{alias}",
            "model_id": alias,
            "source": "alias",
            "role": normalized_role,
            "backend_type": "router",
            "slot_id": None,
            "upstream_name": None,
            "context_size": 0,
            "health": "available",
            "capabilities": {
                "auto_route": alias == "auto",
                "tools": normalized_role in {"chat", "utility", "scribe", "task-dependent"},
                "vision": False,
                "json_mode": normalized_role not in {"embed", "embedding"},
            },
            "hints": {"latency_ms": None, "quality": 0.0, "resource_cost": 0.0},
            "metadata": {"kind": "alias", "maps_to_role": role},
        })
    models.extend(candidate.public_dict() for candidate in build_slot_candidates(slots_with_health))
    for upstream in ctx.upstreams:
        entry = upstream.describe()
        models.append({
            "id": upstream.name,
            "model_id": upstream.name,
            "source": "upstream",
            "role": "chat",
            "backend_type": upstream.type,
            "slot_id": None,
            "upstream_name": upstream.name,
            "context_size": 0,
            "health": "unknown" if upstream.serves_inference else "disabled",
            "capabilities": {
                "tools": "tools" in upstream.capabilities,
                "vision": "vision" in upstream.capabilities,
                "json_mode": "json_mode" in upstream.capabilities or upstream.serves_inference,
            },
            "hints": {"latency_ms": None, "quality": 0.5, "resource_cost": 0.0},
            "metadata": {k: v for k, v in entry.items() if k != "base_url"},
        })
    return models


async def routing_models(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse({"models": routing_catalog_models(ctx)})


async def routing_evaluations(ctx: RouterContext, request: Request) -> JSONResponse:
    snapshot = ctx.store.latest_model_snapshot("model_evaluation")
    return JSONResponse(snapshot or {
        "source": "model_evaluation",
        "created_at": None,
        "payload": {"schema_version": 1, "models": []},
    })


async def routing_model_card(ctx: RouterContext, request: Request) -> JSONResponse:
    requested = str(request.path_params.get("model_id") or "").strip()
    for model in routing_catalog_models(ctx):
        if requested in {str(model.get("id")), str(model.get("model_id"))}:
            return JSONResponse({"model": model})
    return JSONResponse({"error": "model_not_found", "model_id": requested}, status_code=404)


async def routing_analytics(ctx: RouterContext, request: Request) -> JSONResponse:
    try:
        limit = max(1, min(1000, int(request.query_params.get("limit", "50"))))
    except ValueError:
        limit = 50
    return JSONResponse(await asyncio.to_thread(ctx.store.routing_analytics, limit=limit))


async def agents_list(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse({"agents": ctx.agent_catalog.public_list()})


async def agent_run(ctx: RouterContext, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_agent_input"}, status_code=400)

    agent_id = str(request.path_params.get("agent_id") or "").strip()
    definition = ctx.agent_catalog.get(agent_id)
    if definition is None:
        return JSONResponse({"error": "agent_not_found", "agent_id": agent_id}, status_code=404)

    user_input = body.get("input")
    if not isinstance(user_input, str) or not user_input.strip():
        return JSONResponse({"error": "invalid_agent_input"}, status_code=400)
    try:
        input_size = len(user_input.encode("utf-8"))
    except UnicodeEncodeError:
        return JSONResponse({"error": "invalid_agent_input"}, status_code=400)
    if input_size > AGENT_INPUT_MAX_BYTES:
        return JSONResponse({"error": "input_too_large"}, status_code=413)

    try:
        output = await resolve_app_hook("run_agent", run_agent)(definition, user_input)
    except AgentRunnerUnavailable:
        return JSONResponse({"error": "agent_runner_unavailable"}, status_code=503)
    except AgentRunTimeout:
        return JSONResponse({"error": "agent_timeout"}, status_code=504)
    except AgentRunFailed:
        return JSONResponse({"error": "agent_model_error"}, status_code=502)
    return JSONResponse({"agent_id": definition.id, "output": output})


async def swarm_terminals_spawn(ctx: RouterContext, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json", "detail": "request body is not valid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request_body"}, status_code=400)
    try:
        spec = SwarmTerminalSpec.model_validate(body)
    except ValidationError as exc:
        return JSONResponse({"error": "invalid_swarm_request", "detail": exc.errors(include_url=False)}, status_code=422)
    try:
        terminal = await ctx.swarm_registry.spawn(spec)
    except SwarmError as exc:
        return JSONResponse({"error": exc.code, "detail": exc.message}, status_code=exc.status_code)
    return JSONResponse(terminal.public_dict(), status_code=201)


async def swarm_terminal_release(ctx: RouterContext, request: Request) -> JSONResponse:
    terminal_id = str(request.path_params.get("terminal_id") or "").strip()
    if not terminal_id:
        return JSONResponse({"error": "terminal_id_required"}, status_code=400)
    released = await ctx.swarm_registry.release(terminal_id)
    if not released:
        return JSONResponse({"error": "terminal_not_found"}, status_code=404)
    return JSONResponse({"ok": True, "terminal_id": terminal_id})


async def swarm_terminal_heartbeat(ctx: RouterContext, request: Request) -> JSONResponse:
    terminal_id = str(request.path_params.get("terminal_id") or "").strip()
    if not await ctx.swarm_registry.heartbeat(terminal_id):
        # Reaped or released: 404 is the sub's signal to stop using the slot.
        return JSONResponse({"error": "terminal_not_found"}, status_code=404)
    return JSONResponse({"ok": True, "terminal_id": terminal_id})


async def swarm_capacity_view(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse(ctx.swarm_registry.snapshot())


async def execution_plan(ctx: RouterContext, request: Request) -> JSONResponse:
    if not ctx.execution_catalog.settings.enabled:
        return JSONResponse(
            {
                "error": "execution_disabled",
                "detail": "execution planning is disabled; set execution.enabled: true in conf/execution.yaml",
            },
            status_code=403,
        )
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json", "detail": "request body is not valid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request_body"}, status_code=400)
    try:
        spec = PlanRequest.model_validate(body)
    except ValidationError as exc:
        return JSONResponse(
            {"error": "invalid_execution_request", "detail": exc.errors(include_url=False)},
            status_code=422,
        )
    slots = ctx.observer.get_slots()
    vram, _compute = await ctx.compute_status()
    models = [
        model_id
        for slot in slots
        if (model_id := str(slot.get("model_id") or "").strip())
    ]
    inventory = InventorySnapshot(
        free_vram_mb=float(vram.get("available_gb") or 0) * 1024,
        loaded_models=models,
    )
    plan = build_plan(spec, ctx.execution_catalog, inventory)
    return JSONResponse(plan.model_dump(mode="json"))


async def well_known_agent_card(request: Request) -> JSONResponse:
    base_url = str(request.base_url).rstrip("/")
    return JSONResponse(agent_card(base_url))


async def a2a_skills(ctx: RouterContext, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request_body"}, status_code=400)

    skill = str(body.get("skill") or "").strip()
    skill_input = _dict_or_empty(body.get("input"))
    if skill not in skill_ids():
        return JSONResponse(
            {"error": "unknown_skill", "known_skills": sorted(skill_ids())},
            status_code=404,
        )

    if skill == "route_llm_task":
        try:
            intent = RoutingIntentRequest.model_validate({
                "agent_id": str(skill_input.get("agent_id") or "a2a_client"),
                "agent_type": str(skill_input.get("agent_type") or "custom"),
                "role": skill_input.get("role"),
                "task_type": str(skill_input.get("task_type") or "chat"),
                "privacy_mode": str(skill_input.get("privacy_mode") or "unknown"),
                "local_only": bool(skill_input.get("local_only", False)),
                "requires_long_context": bool(skill_input.get("requires_long_context", False)),
                "requires_tools": bool(skill_input.get("requires_tools", False)),
                "estimated_tokens": skill_input.get("estimated_tokens"),
                "preferred_slot": skill_input.get("preferred_slot"),
            })
        except ValidationError as exc:
            import json as _json

            return JSONResponse(
                {"error": "validation_error", "detail": _json.loads(exc.json())},
                status_code=422,
            )
        decision = await ctx.intent_handler.handle(intent)
        return JSONResponse({"skill": skill, "result": decision.model_dump()})

    if skill == "check_backend_health":
        slots_health = await ctx.observer.get_slots_health()
        return JSONResponse({
            "skill": skill,
            "result": {
                "fleet_slots": slots_health,
                "upstreams": [upstream.describe() for upstream in ctx.upstreams],
            },
        })

    # list_models
    listing = await list_models(ctx.observer, fetch=ctx.models_fetch, http_client=ctx.http_client)
    return JSONResponse({"skill": skill, "result": listing})


async def routing_request(ctx: RouterContext, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json", "detail": "request body is not valid JSON"}, status_code=400)

    try:
        intent = RoutingIntentRequest.model_validate(body)
    except ValidationError as exc:
        import json as _json
        return JSONResponse({"error": "validation_error", "detail": _json.loads(exc.json())}, status_code=422)

    result = await ctx.intent_handler.handle(intent)
    return JSONResponse(result.model_dump())


_VALID_FLEET_MODES = frozenset({"balanced", "a0_uncensored_strong"})


def _slot_configured(ctx: RouterContext, slot_id: str) -> bool:
    return any(str(s.get("id") or "") == slot_id and s.get("enabled") for s in ctx.observer.get_slots())


def _fleet_mode_payload(ctx: RouterContext) -> Dict[str, Any]:
    watcher = ctx.hermes_watcher
    gpu_snap = watcher.snapshot() if watcher is not None else {}
    target = str(ctx.fleet_mode.get("target") or ctx.fleet_mode.get("active") or "balanced")
    expected_gpu = (
        (watcher.cfg.profile_for_model("uncensored") or "uncensored")
        if target == "a0_uncensored_strong" and watcher is not None
        else "uncensored"
        if target == "a0_uncensored_strong"
        else (watcher.cfg.default_profile if watcher is not None else "local")
    )
    gpu_ready = (
        True
        if watcher is None
        else (not watcher.swapping and watcher.loaded == expected_gpu)
    )
    hermes_pin = None
    a0_pins: Dict[str, str] = {}
    try:
        hermes_pin = ctx.harness_profiles.resolve("hermes", "default").model
    except Exception:
        hermes_pin = None
    try:
        a0_prof = ctx.harness_profiles.get("agent_zero")
        a0_pins = {k: v.model for k, v in a0_prof.connections.items()}
    except Exception:
        a0_pins = {}
    return {
        "ok": True,
        "mode": ctx.fleet_mode.get("active", "balanced"),
        "target_mode": target,
        "transitioning": bool(ctx.fleet_mode.get("transitioning")) or bool(gpu_snap.get("swapping")),
        "ready": bool(gpu_ready and ctx.fleet_mode.get("active") == target),
        "error": ctx.fleet_mode.get("error"),
        "hermes_pin": hermes_pin,
        "agent_zero_pins": a0_pins,
        "gpu": gpu_snap,
    }


async def _complete_balanced_transition(ctx: RouterContext) -> None:
    watcher = ctx.hermes_watcher
    deadline = time.monotonic() + 240.0
    try:
        while watcher is not None and time.monotonic() < deadline:
            if ctx.fleet_mode.get("target") != "balanced":
                return
            desired = watcher.read_desired() or watcher.cfg.default_profile
            if not watcher.swapping and watcher.loaded == desired:
                break
            if watcher.failure_code and not watcher.swapping:
                ctx.fleet_mode["error"] = watcher.failure_code
                ctx.fleet_mode["transitioning"] = False
                return
            await asyncio.sleep(0.5)

        if ctx.fleet_mode.get("target") != "balanced":
            return
        ctx.fleet_mode["active"] = "balanced"
        ctx.fleet_mode["transitioning"] = False
        await ctx.triggers.sync_pins(ctx, event="fleet_mode_balanced", reason_code="balanced_mode_ready")
    except Exception as exc:
        ctx.fleet_mode["error"] = type(exc).__name__
        ctx.fleet_mode["transitioning"] = False


async def apply_fleet_mode(
    ctx: RouterContext,
    mode: str,
    *,
    wait: bool = False,
    timeout_seconds: float = 180.0,
) -> Dict[str, Any]:
    async with ctx.mode_lock:
        ctx.fleet_mode["target"] = mode
        ctx.fleet_mode["error"] = None
        ctx.fleet_mode["updated_at"] = time.time()
        watcher = ctx.hermes_watcher

        # Keep utility_cpu warm permanently for Hermes CPU standby while Agent Zero
        # (both chat and utility) rides the hot-swapped GPU slot.
        if _slot_configured(ctx, "utility_cpu"):
            await ctx.fleet_control.start_slot("utility_cpu")
        try:
            a0_conns = tuple(ctx.harness_profiles.get("agent_zero").connections)
        except (HarnessConfigError, KeyError):
            a0_conns = ()
        for a0_conn in a0_conns:
            ctx.pin_harness_memory("agent_zero", a0_conn, "slot_chat")

        if mode == "a0_uncensored_strong":
            ctx.fleet_mode["transitioning"] = True
            ctx.fleet_mode["active"] = "a0_uncensored_strong"
            await ctx.triggers.sync_pins(
                ctx,
                event="fleet_mode_a0_uncensored",
                reason_code="a0_uncensored_strong_activated",
            )
            uncensored_prof = watcher.cfg.profile_for_model("uncensored") if watcher is not None else None
            if watcher is not None and uncensored_prof:
                watcher.set_override_profile(uncensored_prof)
                watcher.reset_retry_budget()
                await watcher.refresh_desired()
            ctx.fleet_mode["transitioning"] = bool(watcher is not None and watcher.swapping)
        else:
            ctx.fleet_mode["transitioning"] = True
            if watcher is not None:
                default_target = watcher._read_recent_desired() or watcher._default_desired()
                if watcher.loaded and watcher.loaded != default_target:
                    watcher._override_profile = watcher.loaded
                watcher.set_override_profile(None)
                watcher.reset_retry_budget()
                await watcher.refresh_desired()
            desired_gpu = (
                (watcher.read_desired() or watcher.cfg.default_profile)
                if watcher is not None
                else None
            )
            if watcher is None or (not watcher.swapping and watcher.loaded == desired_gpu):
                await _complete_balanced_transition(ctx)
            else:
                asyncio.create_task(_complete_balanced_transition(ctx))

    if wait and ctx.hermes_watcher is not None:
        watcher = ctx.hermes_watcher
        expected = (
            (watcher.cfg.profile_for_model("uncensored") or "uncensored")
            if mode == "a0_uncensored_strong"
            else (watcher.read_desired() or watcher.cfg.default_profile)
        )
        deadline = time.monotonic() + max(1.0, min(240.0, float(timeout_seconds)))
        while time.monotonic() < deadline:
            if not watcher.swapping and watcher.loaded == expected and ctx.fleet_mode.get("active") == mode:
                break
            if watcher.failure_code and not watcher.swapping:
                break
            await asyncio.sleep(0.4)

    return _fleet_mode_payload(ctx)


async def fleet_mode_get(ctx: RouterContext, request: Request) -> JSONResponse:
    return JSONResponse(_fleet_mode_payload(ctx))


async def fleet_mode_set(ctx: RouterContext, request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request_body"}, status_code=400)
    mode = str(body.get("mode") or "").strip().lower()
    if mode not in _VALID_FLEET_MODES:
        return JSONResponse(
            {"error": "invalid_mode", "allowed": sorted(_VALID_FLEET_MODES)},
            status_code=422,
        )
    wait = bool(body.get("wait", False))
    try:
        timeout_s = float(body.get("timeout_seconds", 180.0))
    except (TypeError, ValueError):
        timeout_s = 180.0
    try:
        payload = await apply_fleet_mode(ctx, mode, wait=wait, timeout_seconds=timeout_s)
    except FleetControlError as exc:
        return _openai_error(exc.message, exc.code, exc.status_code, error_type="server_error")
    return JSONResponse(payload)


async def fleet_triggers_get(ctx: RouterContext, request: Request) -> JSONResponse:
    await ctx.triggers.reconcile_fanout(ctx)
    await ctx.triggers.evaluate_idle(ctx)
    return JSONResponse(ctx.triggers.snapshot(ctx))


async def fleet_triggers_event(ctx: RouterContext, request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request_body"}, status_code=400)
    try:
        snap = await ctx.triggers.handle_explicit_event(
            ctx,
            event=str(body.get("event") or ""),
            harness=body.get("harness"),
        )
    except ValueError as exc:
        return JSONResponse({"error": "invalid_trigger_event", "detail": str(exc)}, status_code=422)
    except FleetControlError as exc:
        return _openai_error(exc.message, exc.code, exc.status_code, error_type="server_error")
    return JSONResponse(snap)


async def _run_fleet_calculator(
    ctx: RouterContext,
    *,
    raw_workloads: Any = None,
    gpu_profile: str | None = None,
    use_live_hardware: bool = True,
    hardware_override: Dict[str, Any] | None = None,
) -> Response:
    import yaml

    from local_model_router.helpers.compute_calculator import (
        parse_workloads_spec,
        solve_fleet_allocation,
    )

    try:
        parsed_workloads = parse_workloads_spec(raw_workloads) if raw_workloads is not None else None
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": "invalid_workloads", "detail": str(exc)}, status_code=422)

    try:
        with open(ctx.observer.config_path, encoding="utf-8") as fh:
            fleet_conf = yaml.safe_load(fh) or {}
    except Exception:
        fleet_conf = {}

    models_dir = (
        str(ctx.setup_engine._read_json(ctx.setup_engine.settings_path).get("models_dir") or "").strip()
        or os.environ.get("LLAMA_MODELS_DIR", "").strip()
        or str((fleet_conf.get("global") or {}).get("models_dir", "") or "").strip()
        or str(ctx.setup_engine.models_dir)
    )

    gpu_profiles = ctx.gpu_cfg.profiles if ctx.gpu_cfg is not None else None
    gpu_slot_id = ctx.gpu_cfg.slot_id if ctx.gpu_cfg is not None else "slot_chat"
    active_loaded = ctx.hermes_watcher.loaded if ctx.hermes_watcher is not None else None
    resolved_profile = active_loaded or (ctx.gpu_cfg.default_profile if ctx.gpu_cfg is not None else None)
    hypothetical_gpu_swap = False

    if gpu_profile is not None and str(gpu_profile).strip():
        req_prof = str(gpu_profile).strip()
        if ctx.gpu_cfg is not None:
            matched = ctx.gpu_cfg.profile_for_model(req_prof)
            if not matched:
                return JSONResponse(
                    {"error": "invalid_gpu_profile", "allowed": sorted(ctx.gpu_cfg.profiles.keys())},
                    status_code=422,
                )
            resolved_profile = matched
            hypothetical_gpu_swap = (active_loaded is not None and matched != active_loaded)
        else:
            resolved_profile = req_prof

    healthy_ids: set[str] | None = None
    live_hw: Dict[str, Any] | None = None
    if use_live_hardware:
        slots_health, (_vram, compute_dict) = await asyncio.gather(
            ctx.observer.get_slots_health(),
            ctx.compute_status(),
        )
        healthy_ids = {
            str(s.get("id") or "")
            for s in slots_health
            if isinstance(s, dict) and (s.get("health") == "healthy" or s.get("healthy") is True)
        }
        if isinstance(compute_dict, dict) and compute_dict.get("available"):
            live_hw = dict(compute_dict)
            if hypothetical_gpu_swap:
                healthy_ids.discard(gpu_slot_id)
                if live_hw.get("gpus"):
                    live_hw["gpus"] = [
                        {**g, "free_vram_mb": g.get("total_vram_mb", 0), "used_vram_mb": 0}
                        for g in live_hw["gpus"]
                        if isinstance(g, dict)
                    ]
        elif hypothetical_gpu_swap:
            healthy_ids.discard(gpu_slot_id)

    hw_cfg = dict(fleet_conf.get("hardware") or {})
    if isinstance(hardware_override, dict):
        hw_cfg.update(hardware_override)

    calc_slots = [
        dict(slot)
        for slot in (fleet_conf.get("active_slots") or ctx.observer.get_slots() or [])
        if isinstance(slot, dict)
    ]
    live_ctx = (
        ctx.hermes_watcher.effective_n_ctx
        if ctx.hermes_watcher is not None
        else None
    )
    if live_ctx:
        for slot in calc_slots:
            if str(slot.get("id") or "") == gpu_slot_id and not slot.get("n_ctx"):
                slot["n_ctx"] = live_ctx
    result = await asyncio.to_thread(
        solve_fleet_allocation,
        slots=calc_slots,
        slot_defaults=fleet_conf.get("slot_defaults"),
        gpu_profiles=gpu_profiles,
        gpu_slot_id=gpu_slot_id,
        loaded_gpu_profile=resolved_profile,
        healthy_slot_ids=healthy_ids,
        hardware_cfg=hw_cfg,
        context_policy=fleet_conf.get("context_policy"),
        live_hardware=live_hw,
        workloads=parsed_workloads,
        models_dir=models_dir or None,
    )
    return JSONResponse(result)


async def fleet_calculator_get(ctx: RouterContext, request: Request) -> Response:
    raw_wl = request.query_params.get("workloads")
    prof = request.query_params.get("profile") or request.query_params.get("gpu_profile")
    live_param = str(request.query_params.get("live", "1")).strip().lower()
    use_live = live_param not in {"0", "false", "no"}
    return await _run_fleet_calculator(
        ctx,
        raw_workloads=raw_wl,
        gpu_profile=prof,
        use_live_hardware=use_live,
    )


async def fleet_calculator_post(ctx: RouterContext, request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request_body"}, status_code=400)
    hw_override = body.get("hardware_override")
    if hw_override is not None and not isinstance(hw_override, dict):
        return JSONResponse({"error": "invalid_hardware_override"}, status_code=422)
    return await _run_fleet_calculator(
        ctx,
        raw_workloads=body.get("workloads"),
        gpu_profile=body.get("gpu_profile") or body.get("profile"),
        use_live_hardware=bool(body.get("use_live_hardware", True)),
        hardware_override=hw_override,
    )


async def openapi_spec(_ctx: RouterContext, request: Request) -> JSONResponse:
    from .openapi_spec import build_openapi_spec

    return JSONResponse(build_openapi_spec(request.app.routes, _VERSION))



def build_fleet_routes(ctx: RouterContext) -> list[Route]:
    return [
        Route("/health", ctx.bind(health)),
        Route("/openapi.json", ctx.protected(ctx.bind(openapi_spec))),
        Route("/slots", ctx.protected(ctx.bind(slots))),
        Route("/config/preview", ctx.protected(ctx.bind(config_preview))),
        Route("/routing/preview", ctx.protected(ctx.bind(routing_preview))),
        Route("/health/slots", ctx.protected(ctx.bind(health_slots))),
        Route("/fleet/status", ctx.protected(ctx.bind(fleet_status))),
        Route("/fleet/live", ctx.protected(ctx.bind(fleet_live))),
        Route("/fleet/capacity", ctx.protected(ctx.bind(fleet_capacity))),
        Route(
            "/fleet/capacity/reservations",
            ctx.protected(ctx.bind(fleet_capacity_reserve)),
            methods=["POST"],
        ),
        Route(
            "/fleet/capacity/reservations/{group}/{member}",
            ctx.protected(ctx.bind(fleet_capacity_release)),
            methods=["DELETE"],
        ),
        Route("/fleet/workload-events", ctx.protected(ctx.bind(fleet_workload_event)), methods=["POST"]),
        Route("/fleet/mode", ctx.protected(ctx.bind(fleet_mode_get))),
        Route("/fleet/mode", ctx.protected(control_gated(ctx, ctx.bind(fleet_mode_set))), methods=["POST"]),
        Route("/fleet/triggers", ctx.protected(ctx.bind(fleet_triggers_get))),
        Route("/fleet/triggers/event", ctx.protected(control_gated(ctx, ctx.bind(fleet_triggers_event))), methods=["POST"]),
        Route("/fleet/calculator", ctx.protected(ctx.bind(fleet_calculator_get))),
        Route("/fleet/calculator", ctx.protected(ctx.bind(fleet_calculator_post)), methods=["POST"]),
        Route("/fleet/agents", ctx.protected(ctx.bind(fleet_agents))),
        Route("/fleet/agents/register", ctx.protected(ctx.bind(fleet_agents_register)), methods=["POST"]),
        Route("/fleet/start", ctx.protected(control_gated(ctx, ctx.bind(fleet_start_all))), methods=["POST"]),
        Route("/fleet/stop", ctx.protected(control_gated(ctx, ctx.bind(fleet_stop_all))), methods=["POST"]),
        Route("/fleet/prepare-shutdown", ctx.protected(ctx.bind(fleet_prepare_shutdown)), methods=["POST"]),
        Route(
            "/fleet/slots/{slot_id}/start",
            ctx.protected(control_gated(ctx, ctx.bind(fleet_slot_start))),
            methods=["POST"],
        ),
        Route(
            "/fleet/slots/{slot_id}/stop",
            ctx.protected(control_gated(ctx, ctx.bind(fleet_slot_stop))),
            methods=["POST"],
        ),
        Route("/routing/request", ctx.protected(ctx.bind(routing_request)), methods=["POST"]),
        Route("/routing/models", ctx.protected(ctx.bind(routing_models))),
        Route("/routing/evaluations", ctx.protected(ctx.bind(routing_evaluations))),
        Route("/routing/models/{model_id:path}", ctx.protected(ctx.bind(routing_model_card))),
        Route("/routing/analytics", ctx.protected(ctx.bind(routing_analytics))),
        Route("/backends", ctx.protected(ctx.bind(backends))),
        Route("/compute/budget", ctx.protected(ctx.bind(compute_budget_endpoint))),
        Route("/apps", ctx.protected(ctx.bind(apps_list))),
        Route("/agents", ctx.protected(ctx.bind(agents_list))),
        Route("/agents/{agent_id}/runs", ctx.protected(ctx.bind(agent_run)), methods=["POST"]),
        Route("/v1/swarm/terminals", ctx.protected(ctx.bind(swarm_terminals_spawn)), methods=["POST"]),
        Route("/v1/swarm/terminals/{terminal_id}/release", ctx.protected(ctx.bind(swarm_terminal_release)), methods=["POST"]),
        Route("/v1/swarm/terminals/{terminal_id}/heartbeat", ctx.protected(ctx.bind(swarm_terminal_heartbeat)), methods=["POST"]),
        Route("/v1/swarm/capacity", ctx.protected(ctx.bind(swarm_capacity_view)), methods=["GET"]),
        Route("/v1/execution/plan", ctx.protected(ctx.bind(execution_plan)), methods=["POST"]),
        Route("/cookbook", ctx.protected(ctx.bind(cookbook))),
        Route("/.well-known/agent-card.json", well_known_agent_card),
        Route("/a2a", ctx.protected(ctx.bind(a2a_skills)), methods=["POST"]),
    ]
