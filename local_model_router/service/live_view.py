"""Compose the dashboard's live view from sources that already exist.

Job files stay on the executor. Capacity, reservations, and harness pins
stay in the router. A source that did not answer is ``unavailable`` or
``unreachable``; this module does not fill those fields with zero.

Fanout reservations do not move Hermes onto the CPU utility model. The
payload says so. Changing that pin is out of scope here.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .live_jobs import read_live_jobs

_TOKEN = re.compile(r"^[A-Za-z0-9_.:/+-]{1,120}$")


def build_live_view(ctx: Any, jobs: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    census = jobs if jobs is not None else read_live_jobs()
    slots = _fleet_slots(ctx)
    capacity = _capacity(ctx)
    hermes = _placement(ctx, "hermes", slots, capacity)
    workers = _workers(ctx, census, slots, capacity)
    _annotate(census, workers)
    allocation = _allocation(ctx, slots, capacity, hermes, workers)
    return {
        "ok": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tasks": census,
        "allocation": allocation,
        "models": {"hermes": hermes, "workers": workers},
        "routing": _routing(ctx, hermes, allocation),
    }


def _annotate(census: dict[str, Any], workers: list[dict[str, Any]]) -> None:
    by_id = {worker.get("id"): worker for worker in workers}
    groups = census.get("groups")
    if not isinstance(groups, list):
        return
    for group in groups:
        for member in group.get("members") or []:
            if not isinstance(member, dict):
                continue
            match = by_id.get(member.get("id"))
            if not match:
                continue
            member["lane"] = match.get("lane")
            member["placement"] = match.get("placement")


def _capacity(ctx: Any) -> Optional[dict[str, Any]]:
    monitor = getattr(ctx, "capacity", None)
    if monitor is None:
        return None
    try:
        snapshot = monitor.snapshot()
    except Exception:
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _fleet_slots(ctx: Any) -> list[dict[str, Any]]:
    observer = getattr(ctx, "observer", None)
    if observer is None:
        return []
    try:
        rows = observer.get_slots()
    except Exception:
        return []
    return [row for row in rows or [] if isinstance(row, dict)]


def _pin(ctx: Any, harness_id: str) -> Optional[str]:
    profiles = getattr(ctx, "harness_profiles", None)
    if profiles is None:
        return None
    try:
        return str(profiles.resolve(harness_id, "default").model or "") or None
    except Exception:
        return None


def _cpu_slot_id(ctx: Any) -> str:
    triggers = getattr(ctx, "triggers", None)
    policy = getattr(triggers, "policy", None)
    name = getattr(policy, "cpu_standby_slot", None) if policy is not None else None
    return str(name or "utility_cpu")


def _holds(ctx: Any) -> Optional[list[str]]:
    triggers = getattr(ctx, "triggers", None)
    if triggers is None or not hasattr(triggers, "active_holds"):
        return None
    try:
        return [str(item) for item in triggers.active_holds(ctx)]
    except Exception:
        return None


def _match_slot(
    pin: Optional[str], slots: list[dict[str, Any]], cpu_slot_id: str
) -> Optional[dict[str, Any]]:
    if not pin:
        return None
    for slot in slots:
        if str(slot.get("id") or "") == pin or str(slot.get("model_id") or "") == pin:
            return slot
    if pin == "local":
        for slot in slots:
            if (
                str(slot.get("id") or "") not in {cpu_slot_id, "utility_cpu"}
                and slot.get("role") == "chat"
            ):
                return slot
    return None


def _is_cpu(
    slot: Optional[dict[str, Any]], pin: Optional[str], cpu_slot_id: str
) -> bool:
    if pin in {cpu_slot_id, "utility_cpu"}:
        return True
    if slot is None:
        return False
    if str(slot.get("id") or "") in {cpu_slot_id, "utility_cpu"}:
        return True
    if slot.get("port") == 8089 or slot.get("role") == "utility":
        return True
    return False


def _model_name(path: object) -> Optional[str]:
    if not isinstance(path, str) or not path.strip():
        return None
    name = Path(path).name
    if not name or name in {".", ".."} or _TOKEN.fullmatch(name) is None:
        return None
    return name


def _safe(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or _TOKEN.fullmatch(text) is None or ".." in text:
        return None
    if "/" in text or "\\" in text:
        return _model_name(text)
    return text


def _profile(ctx: Any) -> tuple[Optional[str], Optional[str]]:
    watcher = getattr(ctx, "hermes_watcher", None)
    if watcher is None or not hasattr(watcher, "snapshot"):
        return None, None
    try:
        snap = watcher.snapshot()
    except Exception:
        return None, None
    if not isinstance(snap, dict):
        return None, None
    return _safe(snap.get("loaded")), _safe(snap.get("desired"))


def _placement(
    ctx: Any,
    harness_id: str,
    slots: list[dict[str, Any]],
    capacity: Optional[dict[str, Any]],
) -> dict[str, Any]:
    pin = _pin(ctx, harness_id)
    cpu_slot = _cpu_slot_id(ctx)
    slot = _match_slot(pin, slots, cpu_slot)
    loaded, desired = _profile(ctx) if harness_id == "hermes" else (None, None)
    if pin == "local" and slot is None:
        slot = _match_slot("slot_chat", slots, cpu_slot)
    on_cpu = _is_cpu(slot, pin, cpu_slot)
    if pin is None:
        placement = "unknown"
    elif on_cpu:
        placement = "cpu_utility"
    elif slot is not None or pin == "local":
        placement = "gpu"
    else:
        placement = "unmatched"
    cap = _cap_row(capacity, None if slot is None else str(slot.get("id") or ""))
    reachable = None if cap is None else cap.get("reachable") is True
    model = _model_name(cap.get("model_path")) if reachable and cap else None
    slot_id = None if slot is None else str(slot.get("id") or "") or None
    return {
        "status": "unconfigured" if pin is None else "ok",
        "pin": pin,
        "placement": placement,
        "gpu_profile_loaded": loaded,
        "gpu_profile_desired": desired,
        "slot_id": slot_id,
        "port": None if slot is None else slot.get("port"),
        "model": model,
        "lane": None if not slot_id else f"local:{slot_id}",
        "reachable": reachable,
    }


def _cap_row(
    capacity: Optional[dict[str, Any]], slot_id: Optional[str]
) -> Optional[dict[str, Any]]:
    if not capacity or not slot_id:
        return None
    rows = capacity.get("slots")
    if not isinstance(rows, dict):
        return None
    row = rows.get(slot_id)
    return row if isinstance(row, dict) else None


def _workers(
    ctx: Any,
    census: dict[str, Any],
    slots: list[dict[str, Any]],
    capacity: Optional[dict[str, Any]],
) -> list[dict[str, Any]]:
    pi = _placement(ctx, "pi", slots, capacity)
    groups = census.get("groups") if census.get("status") == "ok" else None
    workers = []
    for group in groups or []:
        for member in group.get("members") or []:
            if not isinstance(member, dict):
                continue
            on_pi = member.get("executor") in {None, "pi"}
            workers.append(
                {
                    "id": member.get("id"),
                    "title": member.get("title"),
                    "group": member.get("group"),
                    "page": member.get("page"),
                    "executor": member.get("executor"),
                    "status": member.get("status"),
                    "model": member.get("model"),
                    "agent_id": member.get("agent_id"),
                    "lane": pi.get("lane") if on_pi else None,
                    "placement": pi.get("placement") if on_pi else None,
                    "slot_id": pi.get("slot_id") if on_pi else None,
                    "port": pi.get("port") if on_pi else None,
                }
            )
    return workers


def _chat_reachable(
    capacity: Optional[dict[str, Any]], slots: list[dict[str, Any]]
) -> Optional[bool]:
    if capacity is None:
        return None
    rows = capacity.get("slots")
    if not isinstance(rows, dict) or not rows:
        return None
    chat_ids = {str(slot.get("id")) for slot in slots if slot.get("role") == "chat"}
    relevant = (
        [row for slot_id, row in rows.items() if slot_id in chat_ids]
        if chat_ids
        else list(rows.values())
    )
    if not relevant:
        return None
    return any(
        isinstance(row, dict) and row.get("reachable") is True for row in relevant
    )


def _allocation(
    ctx: Any,
    slots: list[dict[str, Any]],
    capacity: Optional[dict[str, Any]],
    hermes: dict[str, Any],
    workers: list[dict[str, Any]],
) -> dict[str, Any]:
    if capacity is None:
        budget = _budget(None, None)
        reservations = None
        pool_known = False
    else:
        raw_budget = (
            capacity.get("context_budget")
            if isinstance(capacity.get("context_budget"), dict)
            else {}
        )
        raw_kv = capacity.get("kv") if isinstance(capacity.get("kv"), dict) else {}
        pool_known = _chat_reachable(capacity, slots) is True and _real(
            raw_budget.get("pool_tokens")
        )
        budget = _budget(raw_budget, raw_kv if pool_known else None)
        listed = capacity.get("reservations")
        reservations = listed if isinstance(listed, list) else []
    open_requests = _open_requests(ctx)
    return {
        "status": "unavailable" if capacity is None else "ok",
        "pool_known": pool_known,
        "budget": budget,
        "reservations": reservations,
        "servers": [
            _server(slot, capacity, hermes, workers, open_requests)
            for slot in slots
            if slot.get("enabled", True)
        ],
        "in_flight": open_requests,
    }


def _budget(
    raw: Optional[dict[str, Any]], kv: Optional[dict[str, Any]]
) -> dict[str, Any]:
    if raw is None:
        return {
            "status": "unavailable",
            "pool_tokens": None,
            "margin_tokens": None,
            "budget_tokens": None,
            "n_eff": None,
            "active_reservations": None,
            "cooling": None,
            "fanout_shifts_hermes": None,
            "kv_used_tokens": None,
        }
    numbers = kv is not None
    return {
        "status": "ok" if numbers else "unavailable",
        "pool_tokens": _num(raw.get("pool_tokens")) if numbers else None,
        "margin_tokens": _num(raw.get("margin_tokens")) if numbers else None,
        "budget_tokens": _num(raw.get("budget_tokens")) if numbers else None,
        "n_eff": _num(raw.get("n_eff")),
        "active_reservations": _num(raw.get("active_reservations")),
        "cooling": raw.get("cooling") if isinstance(raw.get("cooling"), bool) else None,
        "fanout_shifts_hermes": raw.get("fanout_shifts_hermes")
        if isinstance(raw.get("fanout_shifts_hermes"), bool)
        else None,
        "kv_used_tokens": _num(kv.get("used_tokens")) if kv is not None else None,
    }


def _real(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _num(value: object) -> Optional[int]:
    if not _real(value):
        return None
    return int(value)


def _open_requests(ctx: Any) -> Optional[list[dict[str, Any]]]:
    store = getattr(ctx, "store", None)
    if store is None or not hasattr(store, "list_open_requests"):
        return None
    try:
        rows = store.list_open_requests()
    except Exception:
        return None
    cleaned = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        cleaned.append(
            {
                "agent_id": _safe(row.get("agent_id")),
                "slot_id": _safe(row.get("slot_id")),
                "model": _safe(row.get("model")),
                "lane": _safe(row.get("admission_lane")),
                "status": _safe(row.get("status")),
                "started_at": row.get("created_at")
                if isinstance(row.get("created_at"), str)
                else None,
            }
        )
    return cleaned


def _server(
    slot: dict[str, Any],
    capacity: Optional[dict[str, Any]],
    hermes: dict[str, Any],
    workers: list[dict[str, Any]],
    open_requests: Optional[list[dict[str, Any]]],
) -> dict[str, Any]:
    slot_id = str(slot.get("id") or "")
    cap = _cap_row(capacity, slot_id)
    if cap is None:
        reachable: Optional[bool] = None
    else:
        reachable = cap.get("reachable") is True
    parallel = None
    total = None
    active = None
    model = None
    if reachable and cap is not None:
        total = (
            cap.get("total_slots") if isinstance(cap.get("total_slots"), int) else None
        )
        active = cap.get("active") if isinstance(cap.get("active"), int) else None
        model = _model_name(cap.get("model_path"))
        rows = cap.get("parallel")
        if isinstance(rows, list):
            parallel = [
                {
                    "index": row.get("index"),
                    "processing": row.get("processing") is True,
                    "decoding": row.get("decoding") is True,
                    "occupant": "unknown" if row.get("processing") is True else "idle",
                }
                for row in rows
                if isinstance(row, dict)
            ]
    serves: list[dict[str, Any]] = []
    if hermes.get("slot_id") == slot_id and hermes.get("status") == "ok":
        serves.append(
            {
                "who": "hermes",
                "relation": "pin",
                "label": "Hermes",
                "model": hermes.get("model"),
                "lane": hermes.get("lane"),
                "placement": hermes.get("placement"),
            }
        )
    for worker in workers:
        if worker.get("slot_id") == slot_id:
            serves.append(
                {
                    "who": "pi"
                    if worker.get("executor") in {None, "pi"}
                    else worker.get("executor"),
                    "relation": "job",
                    "label": worker.get("title"),
                    "group": worker.get("group"),
                    "page": worker.get("page"),
                    "model": worker.get("model"),
                    "lane": worker.get("lane"),
                    "placement": worker.get("placement"),
                    "status": worker.get("status"),
                }
            )
    for request in open_requests or []:
        if request.get("slot_id") == slot_id:
            serves.append(
                {
                    "who": request.get("agent_id") or "request",
                    "relation": "in_flight",
                    "label": request.get("agent_id"),
                    "model": request.get("model"),
                    "lane": request.get("lane"),
                    "status": request.get("status"),
                }
            )
    return {
        "id": slot_id,
        "role": slot.get("role") or None,
        "port": slot.get("port"),
        "reachable": reachable,
        "error": None
        if reachable is not False
        else (cap or {}).get("error") or "unreachable",
        "model": model,
        "parallel_slots": total,
        "active": active,
        "parallel": parallel,
        "serves": serves,
    }


def _routing(
    ctx: Any, hermes: dict[str, Any], allocation: dict[str, Any]
) -> dict[str, Any]:
    reservations = allocation.get("reservations")
    budget = allocation.get("budget") if isinstance(allocation.get("budget"), dict) else {}
    # The capacity flag is true only while the pi_fanout hold has Hermes on the CPU slot.
    shifted = budget.get("fanout_shifts_hermes") is True
    return {
        "fanout_shifts_hermes": shifted,
        "reason_code": "hermes_shifted_to_cpu_for_pi_fanout" if shifted else "hermes_not_shifted",
        "hermes_placement": hermes.get("placement"),
        "holds": _holds(ctx),
        "active_reservations": None
        if not isinstance(allocation.get("budget"), dict)
        else allocation["budget"].get("active_reservations"),
        "reservation_count": None if reservations is None else len(reservations),
        "observed_at": time.time(),
    }
