"""Live slot capacity and the 3-way local admission policy.

The poller stays off the request path. ``can_admit_parallel`` and
``choose_lane`` are pure: the same request and view always return the same
decision, and neither stores tasks, agents, prompts, or commitments.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Mapping, Optional

from local_model_router.helpers.compute_monitor import query_gpus
from local_model_router.service.fleet_manager import (
    Admission,
    FleetQueue,
    QueueFull,
    SlotQueues,
)

FetchFn = Callable[[str, float], Awaitable[Any]]
GpuQuery = Callable[[], Any]

EWMA_ALPHA = 0.2
CPU_TIME_MARGIN_S = 1.0
KV_MARGIN_FLOOR = 4096
KV_MARGIN_RATIO = 0.05
CPU_CONTEXT_FIT = 0.7
SWAP_HOLD_FLOOR_S = 300.0
SWAP_HOLD_MULTIPLE = 5.0
POLL_INTERVAL_S = 15.0
POLL_TIMEOUT_S = 0.5
PROBE_SETTLE_S = 0.25
CAPACITY_WAIT_S = 120.0

REASON_PARALLEL = "capacity:parallel"
REASON_SWAP = "capacity:swap"
REASON_CPU = "capacity:cpu_overflow"
REASON_SCRIBE = "capacity:scribe"
REASON_WAIT = "capacity:wait"
REASON_SWAP_HELD = "capacity:swap_held"
REASON_CODES = (REASON_PARALLEL, REASON_SWAP, REASON_CPU)

_CLASS_LIMITS: dict[str, tuple[Optional[float], Optional[float]]] = {
    "high": (40.0, 4.0),
    "normal": (20.0, 10.0),
    "low": (None, None),
}
_BUSY_STATES = {1, "1", "processing", "busy", "generating", "decoding"}
_CPU_ROLES = {"utility"}


def class_limits(priority: str) -> tuple[Optional[float], Optional[float]]:
    """Decode floor (tok/s) and TTFT ceiling (seconds). Low has neither."""
    return _CLASS_LIMITS.get(priority, _CLASS_LIMITS["normal"])


def kv_margin(pool_tokens: float) -> float:
    """Reserved KV tokens: ``M = max(5% * P, 4096)``."""
    return max(float(pool_tokens) * KV_MARGIN_RATIO, float(KV_MARGIN_FLOOR))


def scale_down_cooldown_s() -> float:
    """Hold a larger fanout split: ``T_cool = max(2 * POLL_INTERVAL_S, 30s)``."""
    return max(2.0 * POLL_INTERVAL_S, 30.0)


def context_budget(pool_tokens: float, n_eff: int) -> int:
    """``B(N) = (P - M) / N_eff``.

    ``N_eff`` is 1 when no Pi fanout reservation is active, so solo Hermes
    receives the full window ``P - M``.
    """
    usable = float(pool_tokens) - kv_margin(pool_tokens)
    if usable <= 0:
        return 0
    return int(usable // max(1, int(n_eff)))


_RESERVATION_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_MAX_RESERVATION_TTL_S = 86400.0
_MAX_RESERVATION_MEMBERS = 64


@dataclass
class Reservation:
    group: str
    member: str
    expires_at: float
    agent_id: str = ""


class ReservationBook:
    """Pi fanout members. Expired rows drop out on the next read.

    Scale-up applies immediately. Scale-down keeps the previous ``N_eff``
    for ``T_cool`` so the split does not thrash. Dropping to zero reservations
    returns solo ``N_eff = 1`` immediately. Hermes is not a member of this
    count. ``CapacityMonitor.gpu_n_eff`` adds one seat only when a fanout
    hold left Hermes on the GPU.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        cooldown_s: Optional[float] = None,
    ) -> None:
        self._clock = clock
        self.cooldown_s = scale_down_cooldown_s() if cooldown_s is None else float(cooldown_s)
        self._items: dict[tuple[str, str], Reservation] = {}
        self._peak = 1
        self._cool_until = 0.0

    def _now(self, now: Optional[float]) -> float:
        return self._clock() if now is None else float(now)

    def _live(self, now: float) -> list[Reservation]:
        dead = [key for key, item in self._items.items() if item.expires_at <= now]
        for key in dead:
            del self._items[key]
        return list(self._items.values())

    def _apply_n_eff(self, active: int, now: float) -> int:
        if active <= 0:
            self._peak = 1
            self._cool_until = 0.0
            return 1
        if active >= self._peak:
            self._peak = active
            self._cool_until = 0.0
            return active
        if self._cool_until <= now:
            if self._cool_until == 0.0:
                self._cool_until = now + self.cooldown_s
                return self._peak
            self._peak = active
            self._cool_until = 0.0
            return active
        return self._peak

    def census(self, now: Optional[float] = None) -> tuple[int, int, bool]:
        """Active reservations, ``N_eff``, and whether scale-down is cooling."""
        moment = self._now(now)
        active = len(self._live(moment))
        n_eff = self._apply_n_eff(active, moment)
        cooling = active > 0 and n_eff > active
        return active, n_eff, cooling

    def active_count(self, now: Optional[float] = None) -> int:
        return self.census(now)[0]

    def n_eff(self, now: Optional[float] = None) -> int:
        return self.census(now)[1]

    def reserve(
        self,
        group: str,
        members: Any,
        ttl_s: Any,
        *,
        agent_id: str = "",
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        if not isinstance(group, str) or not _RESERVATION_NAME.fullmatch(group):
            raise ValueError("invalid_group")
        if not isinstance(members, list) or not members:
            raise ValueError("members_required")
        if len(members) > _MAX_RESERVATION_MEMBERS:
            raise ValueError("too_many_members")
        names: list[str] = []
        for member in members:
            if not isinstance(member, str) or not _RESERVATION_NAME.fullmatch(member):
                raise ValueError("invalid_member")
            if member not in names:
                names.append(member)
        try:
            ttl = float(ttl_s)
        except (TypeError, ValueError):
            raise ValueError("invalid_ttl") from None
        if not (ttl > 0 and ttl <= _MAX_RESERVATION_TTL_S):
            raise ValueError("invalid_ttl")
        moment = self._now(now)
        self._live(moment)
        expires = moment + ttl
        owner = str(agent_id or "")
        for member in names:
            self._items[(group, member)] = Reservation(group, member, expires, owner)
        active, n_eff, cooling = self.census(moment)
        return {
            "group": group,
            "members": names,
            "ttl_seconds": ttl,
            "active_reservations": active,
            "n_eff": n_eff,
            "cooling": cooling,
        }

    def release(self, group: str, member: str, now: Optional[float] = None) -> bool:
        if not isinstance(group, str) or not _RESERVATION_NAME.fullmatch(group):
            raise ValueError("invalid_group")
        if not isinstance(member, str) or not _RESERVATION_NAME.fullmatch(member):
            raise ValueError("invalid_member")
        moment = self._now(now)
        self._live(moment)
        return self._items.pop((group, member), None) is not None

    def rows(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        moment = self._now(now)
        return [
            {"group": item.group, "member": item.member, "agent_id": item.agent_id}
            for item in self._live(moment)
        ]


def swap_hold_seconds(t_swap_s: Optional[float]) -> float:
    """Anti-thrash hold: ``T_hold = max(5 * T_swap_ewma, 300s)``."""
    if t_swap_s is None or t_swap_s <= 0:
        return SWAP_HOLD_FLOOR_S
    return max(SWAP_HOLD_MULTIPLE * float(t_swap_s), SWAP_HOLD_FLOOR_S)


def swap_break_even(
    t_swap_s: Optional[float],
    t_drain_s: Optional[float],
    t_run_new_s: Optional[float],
    t_wait_cur_s: Optional[float],
    t_run_alt_s: Optional[float],
) -> bool:
    """True when a swap finishes sooner than waiting on the loaded model."""
    terms = (t_swap_s, t_drain_s, t_run_new_s, t_wait_cur_s, t_run_alt_s)
    if any(term is None for term in terms):
        return False
    return (float(t_swap_s) + float(t_drain_s) + float(t_run_new_s)) < (
        float(t_wait_cur_s) + float(t_run_alt_s)
    )


# Fewer tokens than this measure start-up cost, not speed.
MIN_PREFILL_SAMPLE_TOKENS = 64
MIN_DECODE_SAMPLE_TOKENS = 16


def _rate(timings: Mapping[str, Any], count_key: str, rate_key: str, minimum: int) -> Optional[float]:
    count, rate = timings.get(count_key), timings.get(rate_key)
    if isinstance(count, bool) or isinstance(rate, bool):
        return None
    if not isinstance(count, (int, float)) or not isinstance(rate, (int, float)):
        return None
    return float(rate) if count >= minimum and 0 < rate < math.inf else None


class Ewma:
    """One exponential moving average. The first sample is the seed."""

    def __init__(self, alpha: float = EWMA_ALPHA) -> None:
        self.alpha = alpha
        self.value: Optional[float] = None

    def update(self, sample: float) -> float:
        sample = float(sample)
        if self.value is None:
            self.value = sample
        else:
            self.value = self.alpha * sample + (1.0 - self.alpha) * self.value
        return self.value


class EwmaSeries:
    """EWMA keyed by concurrency ``k``."""

    def __init__(self, alpha: float = EWMA_ALPHA) -> None:
        self.alpha = alpha
        self._by_k: dict[int, Ewma] = {}

    def update(self, k: int, sample: float) -> float:
        tracker = self._by_k.setdefault(int(k), Ewma(self.alpha))
        return tracker.update(sample)

    def get(self, k: int) -> Optional[float]:
        tracker = self._by_k.get(int(k))
        return None if tracker is None else tracker.value

    def mapping(self) -> dict[int, float]:
        return {
            k: tracker.value
            for k, tracker in self._by_k.items()
            if tracker.value is not None
        }


@dataclass(frozen=True)
class CapacityRequest:
    """Compute facts for one admission decision. No task or agent state."""

    prompt_uncached: int
    out_est: int
    priority: str = "normal"
    role: str = "chat"
    pinned: bool = False
    harness_id: str = ""
    slot_id: str = ""
    needs_tools: bool = False
    needs_json: bool = False
    needs_vision: bool = False
    requires_other_gpu_profile: bool = False
    t_drain_s: Optional[float] = None
    t_run_new_s: Optional[float] = None
    t_wait_cur_s: Optional[float] = None
    t_run_alt_s: Optional[float] = None
    t_cpu_s: Optional[float] = None
    t_gpu_s: Optional[float] = None


@dataclass(frozen=True)
class CapacityView:
    """Immutable inputs for the pure admission checks."""

    total_slots: Optional[int] = None
    active: int = 0
    pool_tokens: Optional[int] = None
    used_tokens: int = 0
    is_sleeping: bool = False
    model_path: str = ""
    n_ctx: Optional[int] = None
    decode_tok_s: Mapping[int, float] = field(default_factory=dict)
    prefill_tok_s: Mapping[int, float] = field(default_factory=dict)
    running_floors: tuple[float, ...] = ()
    t_swap_s: Optional[float] = None
    last_swap_at: Optional[float] = None
    now: float = 0.0
    n_ctx_cpu: Optional[int] = None
    cpu_supports_tools: bool = False
    cpu_supports_json: bool = False
    cpu_queue_s: float = 0.0
    cpu_service_s: float = 0.0
    cpu_margin_s: float = CPU_TIME_MARGIN_S
    cpu_slot_id: str = "utility_cpu"
    slot_id: str = ""
    n_eff: int = 1


@dataclass(frozen=True)
class LaneDecision:
    lane: str
    reason: str
    queue: str


@dataclass
class AdmissionPick:
    queue: Optional[FleetQueue]
    admission: Optional[Admission]
    decision: Optional[LaneDecision]
    deny_status: Optional[int]
    deny_code: Optional[str]
    hold_id: Optional[int]


@dataclass
class SlotObservation:
    slot_id: str
    total_slots: Optional[int] = None
    n_ctx: Optional[int] = None
    model_path: str = ""
    is_sleeping: bool = False
    active: int = 0
    decoding: int = 0
    reachable: bool = False
    role: str = ""
    context_size: Optional[int] = None
    supports_tools: bool = False
    supports_json: bool = False
    error: Optional[str] = None
    parallel: Optional[list] = None


def _integral(value: Any, *, minimum: int) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value == int(value):
        value = int(value)
    if isinstance(value, int) and value >= minimum:
        return value
    return None


def server_root(base_url: str) -> str:
    """llama-server ``/props`` and ``/slots`` live beside ``/v1``, not under it."""
    url = (base_url or "").rstrip("/")
    if url.endswith("/v1"):
        return url[:-3]
    return url


def parse_props(payload: Any) -> Optional[dict[str, Any]]:
    """Read ``total_slots``, ``n_ctx``, ``model_path``, and ``is_sleeping``."""
    if not isinstance(payload, dict):
        return None
    generated = payload.get("default_generation_settings")
    n_ctx = _integral(payload.get("n_ctx"), minimum=1)
    if n_ctx is None and isinstance(generated, dict):
        n_ctx = _integral(generated.get("n_ctx"), minimum=1)
    total = _integral(payload.get("total_slots"), minimum=0)
    model_path = payload.get("model_path")
    sleeping = payload.get("is_sleeping")
    if (
        total is None
        and n_ctx is None
        and not isinstance(model_path, str)
        and not isinstance(sleeping, bool)
    ):
        return None
    return {
        "total_slots": total,
        "n_ctx": n_ctx,
        "model_path": model_path if isinstance(model_path, str) else "",
        "is_sleeping": sleeping if isinstance(sleeping, bool) else False,
    }


def _row_active(row: Mapping[str, Any]) -> bool:
    # Not ``id_task``: an idle llama-server slot keeps the id of its last task.
    processing = row.get("is_processing")
    if isinstance(processing, bool):
        return processing
    return row.get("state") in _BUSY_STATES


def _row_decoding(row: Mapping[str, Any]) -> bool:
    state = str(row.get("state") or "").lower()
    if state in {"generating", "decoding"}:
        return True
    return row.get("is_processing") is True and row.get("next_token") not in (
        None,
        False,
    )


def _census_rows(payload: Any) -> Optional[list[Any]]:
    if isinstance(payload, dict):
        rows = payload.get("slots")
        if not isinstance(rows, list):
            return None
        return rows
    if isinstance(payload, list):
        return payload
    return None


def parse_slot_census(payload: Any) -> Optional[dict[str, int]]:
    """Count active and decoding slots. Prompt text is ignored."""
    rows = _census_rows(payload)
    if rows is None:
        return None
    active = 0
    decoding = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _row_active(row):
            active += 1
        if _row_decoding(row):
            decoding += 1
    return {"active": active, "decoding": decoding}


def parse_parallel_slots(payload: Any) -> Optional[list[dict[str, Any]]]:
    """Busy flags per llama-server slot index. Prompt text is dropped."""
    rows = _census_rows(payload)
    if rows is None:
        return None
    parsed: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        slot_index = row.get("id", index)
        if isinstance(slot_index, bool) or not isinstance(slot_index, int):
            slot_index = index
        parsed.append(
            {
                "index": slot_index,
                "processing": _row_active(row),
                "decoding": _row_decoding(row),
            }
        )
    return parsed


def vram_alarms(gpus: Any) -> list[str]:
    alarms: list[str] = []
    for gpu in gpus or ():
        total = getattr(gpu, "total_vram_mb", None)
        used = getattr(gpu, "used_vram_mb", None)
        free = getattr(gpu, "free_vram_mb", None)
        if not all(isinstance(part, int) for part in (total, used, free)):
            continue
        if used > total:
            alarms.append("vram_overcommit")
        if free < 0:
            alarms.append("vram_negative_free")
        if used + free > total + 1:
            alarms.append("vram_inconsistent")
    return alarms


def can_admit_parallel(
    req: CapacityRequest, view: CapacityView, *, check_speed: bool = True
) -> tuple[bool, tuple[str, ...]]:
    """Slot ceiling, unified KV budget, decode floor, and TTFT SLA.

    The KV margin and the two speed gates protect running work. On an idle slot
    waiting changes none of them, so a refusal there would never clear. A rate
    that was never measured is not evidence, so it does not refuse either.
    """
    idle = view.active <= 0 and view.used_tokens <= 0
    failures: list[str] = []
    if view.is_sleeping:
        failures.append("sleeping")
    if view.total_slots is None or view.active >= view.total_slots:
        failures.append("slot_ceiling")
    if view.pool_tokens is None:
        if not idle:
            failures.append("kv_budget")
    else:
        margin = kv_margin(view.pool_tokens)
        need = req.prompt_uncached + req.out_est
        if not idle and view.pool_tokens - view.used_tokens - margin < need:
            failures.append("kv_budget")
        elif view.n_eff > 1 and need > context_budget(view.pool_tokens, view.n_eff):
            failures.append("kv_budget")
    if idle or not check_speed:
        return (not failures), tuple(failures)
    t_min, ttft_limit = class_limits(req.priority)
    rate = view.decode_tok_s.get(view.active + 1)
    floors = [floor for floor in (t_min, *view.running_floors) if floor is not None]
    if floors and rate is not None and rate < max(floors):
        failures.append("decode_floor")
    if ttft_limit is not None and req.prompt_uncached > 0:
        prefill = view.prefill_tok_s.get(view.active + 1)
        if prefill is not None and (
            prefill <= 0 or (req.prompt_uncached / prefill) > ttft_limit
        ):
            failures.append("ttft")
    return (not failures), tuple(failures)


def _needs_more_than_a_release(req: CapacityRequest, view: CapacityView) -> bool:
    """True when a finished request would not help: a sleeping model or ADR-0026."""
    if view.is_sleeping:
        return True
    if view.n_eff <= 1 or view.pool_tokens is None:
        return False
    need = req.prompt_uncached + req.out_est
    return need > context_budget(view.pool_tokens, view.n_eff)


def _with_wait(admission: Admission, seconds: float) -> Admission:
    return replace(admission, queued_ms=admission.queued_ms + int(seconds * 1000))


def _in_swap_hold(view: CapacityView) -> bool:
    if view.last_swap_at is None:
        return False
    return (view.now - view.last_swap_at) < swap_hold_seconds(view.t_swap_s)


def _estimate_gpu_s(req: CapacityRequest, view: CapacityView) -> Optional[float]:
    key = view.active + 1
    prefill = view.prefill_tok_s.get(key)
    rate = view.decode_tok_s.get(key)
    if prefill is None or rate is None or prefill <= 0 or rate <= 0:
        return None
    return (req.prompt_uncached / prefill) + (req.out_est / rate)


def _cpu_allowed(req: CapacityRequest, view: CapacityView) -> bool:
    """Low or utility work only, and never chat (ADR-0006) or a pinned harness."""
    if req.pinned or req.role == "chat":
        return False
    if req.priority != "low" and req.role != "utility":
        return False
    if req.needs_vision:
        return False
    if req.needs_tools and not view.cpu_supports_tools:
        return False
    if req.needs_json and not view.cpu_supports_json:
        return False
    if view.n_ctx_cpu is None or view.n_ctx_cpu <= 0:
        return False
    if (req.prompt_uncached + req.out_est) > CPU_CONTEXT_FIT * view.n_ctx_cpu:
        return False
    t_cpu = (
        req.t_cpu_s
        if req.t_cpu_s is not None
        else view.cpu_queue_s + view.cpu_service_s
    )
    t_gpu = req.t_gpu_s if req.t_gpu_s is not None else _estimate_gpu_s(req, view)
    if t_gpu is None:
        return False
    return (t_cpu + view.cpu_margin_s) < t_gpu


def choose_lane(req: CapacityRequest, view: CapacityView, *, check_speed: bool = True) -> LaneDecision:
    """Pick parallel, CPU overflow, or a GPU swap. Pinned work never falls back to CPU."""
    slot_id = req.slot_id or view.slot_id or "gpu"
    gpu_queue = f"local:{slot_id}"
    if req.role == "scribe" or req.harness_id in {"scribe", "a0_scribe"}:
        return LaneDecision("scribe", REASON_SCRIBE, "local:scribe")
    if not req.requires_other_gpu_profile and can_admit_parallel(req, view, check_speed=check_speed)[0]:
        return LaneDecision("parallel", REASON_PARALLEL, gpu_queue)
    if req.requires_other_gpu_profile:
        if _in_swap_hold(view):
            return LaneDecision("wait", REASON_SWAP_HELD, gpu_queue)
        if swap_break_even(
            view.t_swap_s,
            req.t_drain_s,
            req.t_run_new_s,
            req.t_wait_cur_s,
            req.t_run_alt_s,
        ):
            return LaneDecision("swap", REASON_SWAP, gpu_queue)
        return LaneDecision("wait", REASON_WAIT, gpu_queue)
    if check_speed and _cpu_allowed(req, view):
        return LaneDecision("cpu_overflow", REASON_CPU, f"local:{view.cpu_slot_id}")
    return LaneDecision("wait", REASON_WAIT, gpu_queue)


async def default_fetch(url: str, timeout: float) -> Any:
    """GET JSON off the event loop. Callers handle timeout and parse failure."""

    def _read() -> Any:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(262144)
        return json.loads(raw.decode("utf-8", "replace"))

    return await asyncio.wait_for(asyncio.to_thread(_read), timeout=timeout + 0.25)


class CapacityMonitor:
    """Background ``/props`` + ``/slots`` poller, EWMA, and per-slot queue limits."""

    def __init__(
        self,
        slot_queues: SlotQueues,
        slot_source: Callable[[], Any],
        *,
        fetch: Optional[FetchFn] = None,
        gpu_query: Optional[GpuQuery] = None,
        interval_s: float = POLL_INTERVAL_S,
        timeout_s: float = POLL_TIMEOUT_S,
    ) -> None:
        self.slot_queues = slot_queues
        self._slot_source = slot_source
        self._fetch = fetch or default_fetch
        self._gpu_query = gpu_query or query_gpus
        self.interval_s = interval_s
        self.timeout_s = timeout_s
        self.wait_s = CAPACITY_WAIT_S
        self._changed = asyncio.Event()
        self._finished = asyncio.Event()
        # ADR-0030: speed is observational until its enforcement is reviewed.
        self.shadow: dict[str, dict[str, int]] = {
            priority: dict.fromkeys((
                "attempts", "unavailable", "idle", "cache_guess", "cache_measured",
                "decode_unknown", "prefill_unknown", "cpu_unknown",
                "shadow:decode_floor", "shadow:ttft", "shadow:cpu_overflow",
                "shadow:ttft_measured", "shadow:ttft_saved_by_cache",
            ), 0)
            for priority in _CLASS_LIMITS
        }
        self._ttft_samples: dict[int, tuple[str, float, int]] = {}
        self.speed: dict[str, tuple[EwmaSeries, EwmaSeries]] = {}
        self.t_swap = Ewma()
        self.cpu_queue = Ewma()
        self.cpu_service = Ewma()
        self.last_swap_at: Optional[float] = None
        self.reasons: dict[str, int] = {code: 0 for code in REASON_CODES}
        self._obs: dict[str, SlotObservation] = {}
        self._inflight: dict[int, tuple[int, Optional[float], str]] = {}
        self._seq = 0
        self._alarms: list[str] = []
        self._poll_error: Optional[str] = None
        self._polls = 0
        self._stopped = False
        self.reservations = ReservationBook()
        self.after_poll: Optional[Callable[[], Awaitable[None]]] = None
        # The trigger controller writes these from the live Hermes pin.
        self.fanout_shifts_hermes = False
        self.hermes_shares_gpu = False

    @property
    def used_tokens(self) -> int:
        return sum(tokens for tokens, _floor, _slot in self._inflight.values())

    @property
    def running_floors(self) -> tuple[float, ...]:
        return tuple(
            floor
            for _tokens, floor, _slot in self._inflight.values()
            if floor is not None
        )

    def hold(self, tokens: int, priority: str, slot_id: str = "") -> int:
        """Book KV for an admitted request. The token is an integer, not a prompt."""
        self._seq += 1
        floor, _ttft = class_limits(priority)
        self._inflight[self._seq] = (max(0, int(tokens)), floor, slot_id)
        return self._seq

    def release(self, hold_id: Optional[int]) -> None:
        if hold_id is None:
            return
        self._ttft_samples.pop(hold_id, None)
        held = self._inflight.pop(hold_id, None)
        self._wake_waiters()
        self._finished.set()
        obs = None if held is None else self._obs.get(held[2])
        if obs is not None and obs.active > 0:
            # The census is up to one poll old and may still count this request.
            obs.active -= 1

    def _wake_waiters(self) -> None:
        """Let every waiting request check again. Each wake uses a fresh event."""
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def observe_timings(self, slot_id: str, timings: Mapping[str, Any]) -> None:
        """Learn speed from a finished reply's llama-server ``timings``.

        ``k`` is how many requests that slot holds when this one finishes.
        """
        # ponytail: k at finish, not the average over the reply; track overlap if it misleads.
        held = sum(1 for _tokens, _floor, slot in self._inflight.values() if slot == slot_id)
        k = max(1, held)
        decode, prefill = self.speed.setdefault(slot_id, (EwmaSeries(), EwmaSeries()))
        rate = _rate(timings, "predicted_n", "predicted_per_second", MIN_DECODE_SAMPLE_TOKENS)
        if rate is not None:
            decode.update(k, rate)
        rate = _rate(timings, "prompt_n", "prompt_per_second", MIN_PREFILL_SAMPLE_TOKENS)
        if rate is not None:
            prefill.update(k, rate)

    def observe_swap(self, seconds: float, *, at: Optional[float] = None) -> float:
        self.last_swap_at = time.time() if at is None else at
        return self.t_swap.update(seconds)

    def observe_completion(
        self, slot_id: str, hold_id: Optional[int], timings: Mapping[str, Any],
        prompt_tokens: Optional[int], queued_ms: int, duration_ms: int,
    ) -> None:
        """Collect slot rates independently of KV holds. Match cache by hold only."""
        if hold_id is None:
            # Explicit local queues have no KV hold, but still report slot speed.
            if timings:
                self.observe_timings(slot_id, timings)
            return
        held = self._inflight.get(hold_id)
        if not held or held[2] != slot_id:
            return
        if timings:
            self.observe_timings(slot_id, timings)
            self.observe_cache(hold_id, timings, prompt_tokens)
        cpu = self._cpu_observation()
        if cpu and cpu.slot_id == slot_id and duration_ms > queued_ms:
            self.observe_cpu(queue_s=queued_ms / 1000, service_s=(duration_ms - queued_ms) / 1000)

    def observe_cpu(self, *, queue_s: float, service_s: float) -> None:
        self.cpu_queue.update(queue_s)
        self.cpu_service.update(service_s)

    def record(self, reason: str) -> None:
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def seed_slot(self, slot_id: str, **fields: Any) -> SlotObservation:
        obs = self._obs.get(slot_id) or SlotObservation(slot_id=slot_id)
        for key, value in fields.items():
            if hasattr(obs, key):
                setattr(obs, key, value)
        obs.reachable = True
        self._obs[slot_id] = obs
        return obs

    def gpu_n_eff(self, now: Optional[float] = None) -> int:
        """Pi members only, unless Hermes is still on the GPU during the fanout.

        A shift that landed leaves the GPU pool to the Pi workers. A shift
        that did not land leaves Hermes on that pool, and then this count
        includes that one seat. Zero reservations stay solo ``N_eff = 1``.
        """
        active, n_eff, _cooling = self.reservations.census(now)
        if self.hermes_shares_gpu and active > 0:
            return n_eff + 1
        return n_eff

    def slot_context_limit(self, slot_id: str) -> Optional[int]:
        """Measured ``n_ctx`` for a slot, else the context size from its config."""
        obs = self._obs.get(slot_id)
        if obs is None:
            return None
        return obs.n_ctx or obs.context_size

    def fresh(self, slot_id: str) -> bool:
        obs = self._obs.get(slot_id)
        return obs is not None and obs.reachable and obs.total_slots is not None

    def _cpu_observation(self) -> Optional[SlotObservation]:
        for obs in self._obs.values():
            if (
                obs.role in _CPU_ROLES
                or obs.slot_id == "utility_cpu"
                or obs.slot_id.endswith("_cpu")
            ):
                return obs
        return None

    def view_for(self, slot_id: str, *, now: Optional[float] = None) -> CapacityView:
        obs = self._obs.get(slot_id)
        rates = self.speed.get(slot_id)
        cpu = self._cpu_observation()
        # Each slot is its own llama-server, so only its own holds count here.
        held = [row for row in self._inflight.values() if row[2] == slot_id]
        n_ctx_cpu = None
        if cpu is not None:
            n_ctx_cpu = cpu.n_ctx or cpu.context_size
        return CapacityView(
            total_slots=None if obs is None else obs.total_slots,
            active=max(len(held), 0 if obs is None else obs.active),
            pool_tokens=None if obs is None else obs.n_ctx,
            used_tokens=sum(tokens for tokens, _floor, _slot in held),
            is_sleeping=False if obs is None else obs.is_sleeping,
            model_path="" if obs is None else obs.model_path,
            n_ctx=None if obs is None else obs.n_ctx,
            decode_tok_s=rates[0].mapping() if rates else {},
            prefill_tok_s=rates[1].mapping() if rates else {},
            running_floors=tuple(
                floor for _tokens, floor, _slot in held if floor is not None
            ),
            t_swap_s=self.t_swap.value,
            last_swap_at=self.last_swap_at,
            now=time.time() if now is None else now,
            n_ctx_cpu=n_ctx_cpu,
            cpu_supports_tools=bool(cpu and cpu.supports_tools),
            cpu_supports_json=bool(cpu and cpu.supports_json),
            cpu_queue_s=0.0 if self.cpu_queue.value is None else self.cpu_queue.value,
            cpu_service_s=0.0
            if self.cpu_service.value is None
            else self.cpu_service.value,
            cpu_slot_id="utility_cpu" if cpu is None else cpu.slot_id,
            slot_id=slot_id,
            n_eff=1 if cpu is not None and slot_id == cpu.slot_id else self.gpu_n_eff(),
        )

    def choose(
        self, req: CapacityRequest, *, now: Optional[float] = None
    ) -> LaneDecision:
        decision = choose_lane(req, self.view_for(req.slot_id or "gpu", now=now), check_speed=False)
        self.record(decision.reason)
        return decision

    def _shadow(self, req: CapacityRequest, view: CapacityView) -> Optional[float]:
        """Score once at arrival. Never route, book fewer KV tokens or delay a request."""
        counts = self.shadow.get(req.priority, self.shadow["normal"])
        counts["attempts"] += 1
        if not self.fresh(view.slot_id):
            counts["unavailable"] += 1
            return None
        if not view.active and not view.used_tokens:
            counts["idle"] += 1
            return None
        counts["cache_guess"] += 1
        k = view.active + 1
        floor, limit = class_limits(req.priority)
        if (floor or view.running_floors) and k not in view.decode_tok_s:
            counts["decode_unknown"] += 1
        rate = view.prefill_tok_s.get(k)
        if limit and req.prompt_uncached and not rate:
            counts["prefill_unknown"] += 1
        _, failures = can_admit_parallel(req, view)
        for reason in ("decode_floor", "ttft"):
            if reason in failures:
                counts["shadow:" + reason] += 1
        if (failures and not req.pinned and not req.requires_other_gpu_profile
                and req.role not in ("chat", "scribe") and view.slot_id != view.cpu_slot_id
                and (req.priority == "low" or req.role == "utility")):
            if (not self.fresh(view.cpu_slot_id) or self._obs[view.cpu_slot_id].is_sleeping
                    or self.cpu_service.value is None
                    or (req.t_gpu_s is None and _estimate_gpu_s(req, view) is None)):
                counts["cpu_unknown"] += 1
            elif _cpu_allowed(req, view):
                counts["shadow:cpu_overflow"] += 1
        return limit * rate if limit and rate else None

    def observe_cache(self, hold_id: Optional[int], timings: Mapping[str, Any],
                      prompt_tokens: Optional[int]) -> None:
        """Re-score TTFT with this exact reply before release. Never reuse a prefix guess."""
        if hold_id is None:
            return
        sample = self._ttft_samples.pop(hold_id, None)
        cached = timings.get("cache_n")
        if sample is None or type(cached) is not int or cached < 0:
            return
        if type(prompt_tokens) is int and prompt_tokens > 0:
            if cached > prompt_tokens:
                return
            uncached = prompt_tokens - cached
        else:
            # llama.cpp prompt_n already excludes cached tokens.
            uncached = timings.get("prompt_n")
            if type(uncached) is not int or uncached < 0:
                return
        priority, threshold, estimate = sample
        counts = self.shadow.get(priority, self.shadow["normal"])
        counts["cache_measured"] += 1
        if uncached > threshold:
            counts["shadow:ttft_measured"] += 1
        elif cached and estimate > threshold and uncached + cached > threshold:
            counts["shadow:ttft_saved_by_cache"] += 1

    async def pick_local(self, req: CapacityRequest) -> AdmissionPick:
        """Admit on the live per-slot queue, or refuse with an explicit reason."""
        slot_id = req.slot_id or "gpu"
        view = self.view_for(slot_id)
        threshold = self._shadow(req, view)
        if not self.fresh(slot_id):
            queue = self.slot_queues.queue_for(slot_id)
            admission = await self._acquire(queue, req.priority)
            hold_id = self._book(req, slot_id)
            return AdmissionPick(queue, admission, None, None, None, hold_id)

        decision = choose_lane(req, view, check_speed=False)
        if decision.lane == "swap":
            self.record(decision.reason)
            return AdmissionPick(None, None, decision, 503, REASON_SWAP, None)
        if (
            decision.lane not in ("parallel", "wait")
            or req.requires_other_gpu_profile
            or _needs_more_than_a_release(req, view)
        ):
            self.record(REASON_WAIT)
            return AdmissionPick(None, None, decision, 429, REASON_WAIT, None)
        pick = await self._admit_when_room(req, slot_id)
        if pick.hold_id is not None and threshold is not None:
            self._ttft_samples[pick.hold_id] = (req.priority, threshold, req.prompt_uncached)
        return pick

    async def _admit_when_room(
        self, req: CapacityRequest, slot_id: str
    ) -> AdmissionPick:
        """Take a place on the slot, then wait a bounded time for token room.

        The last check and the booking have no ``await`` between them, so two
        requests cannot both take the same room.
        """
        queue = self.slot_queues.queue_for(slot_id)
        await queue.apply_max_active(self.view_for(slot_id).total_slots)
        admission = await self._acquire(queue, req.priority)
        started = time.monotonic()
        waited = 0.0
        try:
            while self.fresh(slot_id):
                view = self.view_for(slot_id)
                if can_admit_parallel(req, view, check_speed=False)[0]:
                    break
                waited = time.monotonic() - started
                if waited >= self.wait_s or _needs_more_than_a_release(req, view):
                    await queue.release()
                    self.record(REASON_WAIT)
                    refused = LaneDecision("wait", REASON_WAIT, f"local:{slot_id}")
                    admission = _with_wait(admission, waited)
                    return AdmissionPick(
                        None, admission, refused, 429, REASON_WAIT, None
                    )
                try:
                    await asyncio.wait_for(self._changed.wait(), self.wait_s - waited)
                except asyncio.TimeoutError:
                    pass
                waited = time.monotonic() - started
        except asyncio.CancelledError:
            await queue.release()
            raise
        hold_id = self._book(req, slot_id)
        granted = LaneDecision("parallel", REASON_PARALLEL, f"local:{slot_id}")
        self.record(granted.reason)
        admission = _with_wait(admission, waited)
        return AdmissionPick(queue, admission, granted, None, None, hold_id)

    def _book(self, req: CapacityRequest, slot_id: str) -> int:
        return self.hold(req.prompt_uncached + req.out_est, req.priority, slot_id)

    async def _acquire(self, queue: FleetQueue, priority: str) -> Admission:
        try:
            return await queue.acquire(priority)
        except QueueFull as exc:
            exc.queue = queue  # type: ignore[attr-defined]
            raise

    def _primary_pool(self) -> Optional[int]:
        primary = next((obs for obs in self._obs.values() if obs.role == "chat"), None)
        return None if primary is None else primary.n_ctx

    def context_budget_tokens(self) -> Optional[int]:
        return self.snapshot()["context_budget"]["budget_tokens"]

    def snapshot(self) -> dict[str, Any]:
        slots: dict[str, Any] = {}
        for slot_id, obs in self._obs.items():
            margin = None if obs.n_ctx is None else kv_margin(obs.n_ctx)
            slots[slot_id] = {
                "reachable": obs.reachable,
                "role": obs.role,
                "total_slots": obs.total_slots,
                "active": obs.active,
                "decoding": obs.decoding,
                "n_ctx": obs.n_ctx,
                "pool_tokens": obs.n_ctx,
                "margin_tokens": margin,
                "model_path": obs.model_path,
                "is_sleeping": obs.is_sleeping,
                "error": obs.error,
            }
            if obs.parallel is not None:
                slots[slot_id]["parallel"] = [
                    {
                        "index": row.get("index"),
                        "processing": row.get("processing") is True,
                        "decoding": row.get("decoding") is True,
                    }
                    for row in obs.parallel
                    if isinstance(row, dict)
                ]
        pool = self._primary_pool()
        active, n_eff, cooling = self.reservations.census()
        if self.hermes_shares_gpu and active > 0:
            n_eff += 1
        margin = None if pool is None else kv_margin(pool)
        budget = None if pool is None else context_budget(pool, n_eff)
        queues = {
            name: {"mode": "bounded", **queue.snapshot()}
            for name, queue in self.slot_queues.items()
        }
        return {
            "ok": True,
            "slots": slots,
            "kv": {
                "used_tokens": self.used_tokens,
                "pool_tokens": pool,
                "margin_tokens": margin,
            },
            "context_budget": {
                "pool_tokens": pool,
                "margin_tokens": margin,
                "active_reservations": active,
                "n_eff": n_eff,
                "budget_tokens": budget,
                "scale_down_cooldown_s": self.reservations.cooldown_s,
                "cooling": cooling,
                "fanout_shifts_hermes": self.fanout_shifts_hermes,
            },
            "reservations": self.reservations.rows(),
            "shadow": {key: dict(row) for key, row in self.shadow.items()},
            "ewma": {
                # Retain the legacy, historically empty wire keys.
                "decode": {},
                "prefill": {},
                "t_swap_s": self.t_swap.value,
                "cpu_queue_s": self.cpu_queue.value,
                "cpu_service_s": self.cpu_service.value,
            },
            "speed": {
                slot_id: {
                    "decode_tok_s": {str(k): v for k, v in sorted(decode.mapping().items())},
                    "prefill_tok_s": {str(k): v for k, v in sorted(prefill.mapping().items())},
                }
                for slot_id, (decode, prefill) in self.speed.items()
            },
            "alarms": list(self._alarms),
            "reasons": dict(self.reasons),
            "queues": queues,
            "poll": {"count": self._polls, "error": self._poll_error},
        }

    async def run(self) -> None:
        """Probe on a timer and soon after every finished request.

        Waits first, so a short-lived process never blocks on the first probe.
        """
        self._finished = asyncio.Event()
        while not self._stopped:
            try:
                await asyncio.wait_for(self._finished.wait(), self.interval_s)
                # llama-server needs a moment to mark the slot idle.
                await asyncio.sleep(PROBE_SETTLE_S)
            except asyncio.TimeoutError:
                pass
            self._finished.clear()
            if self._stopped:
                return
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._poll_error = "poll_failed"

    def stop(self) -> None:
        self._stopped = True

    async def poll_once(self) -> None:
        try:
            slots = list(self._slot_source() or [])
        except Exception:
            self._poll_error = "slot_source_failed"
            slots = []
        sleeping = False
        for slot in slots:
            if isinstance(slot, dict):
                await self._poll_slot(slot)
        sleeping = any(obs.is_sleeping for obs in self._obs.values())
        self._wake_waiters()
        await self._poll_gpus(sleeping)
        self._polls += 1
        await self._note_poll()

    async def _poll_slot(self, slot: Mapping[str, Any]) -> None:
        slot_id = str(slot.get("id") or "")
        if not slot_id:
            return
        obs = self._obs.get(slot_id) or SlotObservation(slot_id=slot_id)
        obs.role = str(slot.get("role") or "")
        obs.context_size = _integral(slot.get("context_size"), minimum=1)
        obs.supports_tools = slot.get("supports_tools") is True
        obs.supports_json = slot.get("supports_json_mode") is True
        base = slot.get("base_url")
        enabled = slot.get("enabled", True)
        if not base or not enabled:
            self._obs[slot_id] = obs
            return
        root = server_root(str(base))
        try:
            props_payload = await self._fetch(root + "/props", self.timeout_s)
            census_payload = await self._fetch(root + "/slots", self.timeout_s)
        except (asyncio.TimeoutError, TimeoutError, urllib.error.URLError, OSError):
            obs.reachable = False
            obs.error = "unreachable"
            self._obs[slot_id] = obs
            self._poll_error = "unreachable"
            return
        except Exception:
            obs.reachable = False
            obs.error = "unreachable"
            self._obs[slot_id] = obs
            self._poll_error = "unreachable"
            return
        parsed = parse_props(props_payload)
        census = parse_slot_census(census_payload)
        parallel = parse_parallel_slots(census_payload)
        if parsed is None and census is None:
            obs.reachable = False
            obs.error = "malformed"
            self._obs[slot_id] = obs
            self._poll_error = "malformed"
            return
        obs.reachable = True
        obs.error = None
        self._poll_error = None
        if parsed is not None:
            obs.total_slots = parsed["total_slots"]
            obs.n_ctx = parsed["n_ctx"]
            if obs.model_path and obs.model_path != parsed["model_path"]:
                self.speed.pop(slot_id, None)
            obs.model_path = parsed["model_path"]
            obs.is_sleeping = parsed["is_sleeping"]
        if census is not None:
            obs.active = census["active"]
            obs.decoding = census["decoding"]
        obs.parallel = parallel
        self._obs[slot_id] = obs
        if obs.total_slots is not None and obs.role != "scribe":
            queue = self.slot_queues.queue_for(slot_id)
            await queue.apply_max_active(obs.total_slots)

    async def _note_poll(self) -> None:
        if self.after_poll is None:
            return
        try:
            await self.after_poll()
        except Exception:
            return

    async def _poll_gpus(self, sleeping: bool) -> None:
        try:
            gpus = await asyncio.wait_for(
                asyncio.to_thread(self._gpu_query),
                timeout=self.timeout_s + 1.0,
            )
        except Exception:
            self._alarms = ["gpu_query_failed"]
            return
        alarms = vram_alarms(gpus)
        if sleeping:
            for gpu in gpus or ():
                total = getattr(gpu, "total_vram_mb", 0) or 0
                used = getattr(gpu, "used_vram_mb", 0) or 0
                if total > 0 and used / total > 0.85:
                    alarms.append("vram_sleep_residual")
                    break
        self._alarms = alarms
