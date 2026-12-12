"""Deterministic harness and compute trigger state machine.

Coordinates GPU (`slot_chat`) and warm CPU standby (`utility_cpu`) across
competing harnesses (Agent Zero, Imperium Studio, gaming/foreground, Pi
fanout, and Hermes) using explicit holds, reference-counted in-flight
requests, and explainable transition logs. An active Pi fanout reservation
is one of those holds. Never persists transient pins to disk and never logs
prompt content.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Deque, Dict, List, Optional

import yaml

from local_model_router.harnesses import HarnessConfigError

if TYPE_CHECKING:
    from .context import RouterContext

_VALID_HARNESS_TARGETS = frozenset({"agent_zero", "studio", "gaming"})
_VALID_TRIGGER_EVENTS = frozenset({"harness_activate", "harness_deactivate", "evaluate_idle"})
_MAX_TRANSITIONS = 32


@dataclass(frozen=True)
class TriggerPolicy:
    enabled: bool = True
    cpu_standby_slot: str = "utility_cpu"
    gpu_primary_slot: str = "slot_chat"
    agent_zero_auto_shift: bool = True
    agent_zero_idle_ttl_seconds: float = 300.0
    warm_cpu_on_startup: bool = True
    studio_lease_hermes_cpu: bool = False


def load_trigger_policy(path: Optional[Path]) -> TriggerPolicy:
    if path is None or not path.is_file():
        return TriggerPolicy()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return TriggerPolicy()
    cfg = raw.get("triggers") if isinstance(raw, dict) and isinstance(raw.get("triggers"), dict) else raw
    if not isinstance(cfg, dict):
        return TriggerPolicy()
    try:
        ttl = max(5.0, float(cfg.get("agent_zero_idle_ttl_seconds", 300.0)))
    except (TypeError, ValueError):
        ttl = 300.0
    return TriggerPolicy(
        enabled=bool(cfg.get("enabled", True)),
        cpu_standby_slot=str(cfg.get("cpu_standby_slot") or "utility_cpu").strip() or "utility_cpu",
        gpu_primary_slot=str(cfg.get("gpu_primary_slot") or "slot_chat").strip() or "slot_chat",
        agent_zero_auto_shift=bool(cfg.get("agent_zero_auto_shift", True)),
        agent_zero_idle_ttl_seconds=ttl,
        warm_cpu_on_startup=bool(cfg.get("warm_cpu_on_startup", True)),
        studio_lease_hermes_cpu=bool(cfg.get("studio_lease_hermes_cpu", False)),
    )


class HarnessTriggerController:
    """In-memory state machine for deterministic harness compute triggers."""

    def __init__(self, policy: TriggerPolicy) -> None:
        self.policy = policy
        self._lock = asyncio.Lock()
        self._active_a0_requests: int = 0
        self._last_a0_activity_mono: Optional[float] = None
        self._a0_hold: bool = False
        self._a0_explicit_hold: bool = False
        self._studio_hold: bool = False
        self._gaming_hold: bool = False
        self._fanout_hold: bool = False
        self._fanout_cool_until: float = 0.0
        self._last_warning: Optional[str] = None
        self._transitions: Deque[Dict[str, Any]] = deque(maxlen=_MAX_TRANSITIONS)

    def active_holds(self, ctx: "RouterContext") -> List[str]:
        holds: List[str] = []
        if self._gaming_hold:
            holds.append("gaming")
        if (
            ctx.fleet_mode.get("active") == "a0_uncensored_strong"
            or ctx.fleet_mode.get("target") == "a0_uncensored_strong"
        ):
            holds.append("a0_uncensored_strong")
        if self._a0_hold or self._a0_explicit_hold:
            holds.append("agent_zero_active")
        if self._studio_hold and self.policy.studio_lease_hermes_cpu:
            holds.append("studio_lease")
        if self._fanout_hold:
            holds.append("pi_fanout")
        return holds

    def has_cpu_hold(self, ctx: "RouterContext") -> bool:
        return bool(self.policy.enabled and self.active_holds(ctx))

    def _slot_row(self, ctx: "RouterContext", slot_id: str) -> Optional[Dict[str, Any]]:
        for slot in ctx.observer.get_slots():
            if str(slot.get("id") or "") == slot_id and slot.get("enabled"):
                return slot
        return None

    async def _ensure_cpu_ready(self, ctx: "RouterContext", *, force_probe: bool = False) -> bool:
        cpu_slot = self._slot_row(ctx, self.policy.cpu_standby_slot)
        if cpu_slot is None:
            self._last_warning = "trigger_cpu_slot_unconfigured"
            return False
        if ctx.hermes_watcher is not None and ctx.control_enabled and ctx.supports_start_stop:
            try:
                res = await ctx.fleet_control.start_slot(self.policy.cpu_standby_slot)
                if bool(res.get("ok")):
                    self._last_warning = None
                    return True
            except Exception:
                self._last_warning = "trigger_cpu_start_failed"
                return False
        checker = getattr(ctx.observer, "_health_checker", None)
        if checker is not None:
            try:
                if force_probe and hasattr(checker, "invalidate"):
                    host = cpu_slot.get("host", "localhost")
                    port = cpu_slot.get("port")
                    if port:
                        checker.invalidate(f"http://{host}:{port}/health")
                status = await checker.check_async(cpu_slot)
                if status == "healthy":
                    self._last_warning = None
                    return True
            except Exception:
                pass
        if ctx.control_enabled and ctx.supports_start_stop:
            try:
                res = await ctx.fleet_control.start_slot(self.policy.cpu_standby_slot)
                if bool(res.get("ok")):
                    self._last_warning = None
                    return True
            except Exception:
                pass
        self._last_warning = "trigger_cpu_standby_unavailable"
        return False

    def _pin_agent_zero_gpu(self, ctx: "RouterContext") -> None:
        if self._slot_row(ctx, self.policy.gpu_primary_slot) is None:
            return
        try:
            conns = tuple(ctx.harness_profiles.get("agent_zero").connections)
        except (HarnessConfigError, KeyError):
            conns = ()
        for conn in conns:
            ctx.pin_harness_memory("agent_zero", conn, self.policy.gpu_primary_slot)

    def _resolve_gpu_restore_target(self, ctx: "RouterContext") -> str:
        watcher = ctx.hermes_watcher
        if watcher is not None and watcher.loaded and watcher.loaded in watcher.cfg.profiles:
            prof = watcher.cfg.profiles[watcher.loaded]
            if str(prof.get("trust_tier") or "") == "local_uncensored":
                desired = watcher.read_desired() or watcher.cfg.default_profile
                if desired != watcher.loaded:
                    # Never drop Hermes onto an uncensored GPU model while balanced restore is pending
                    return self.policy.cpu_standby_slot
            return str(prof.get("model_id") or watcher.loaded)
        return self.policy.gpu_primary_slot

    def _record(
        self,
        ctx: "RouterContext",
        event: str,
        reason_code: str,
        *,
        warning: Optional[str] = None,
    ) -> None:
        try:
            hermes_pin = ctx.harness_profiles.resolve("hermes", "default").model
        except Exception:
            hermes_pin = None
        try:
            a0_pins = {k: v.model for k, v in ctx.harness_profiles.get("agent_zero").connections.items()}
        except Exception:
            a0_pins = {}
        self._transitions.append(
            {
                "at": round(time.time(), 3),
                "event": event,
                "reason_code": reason_code,
                "holds": self.active_holds(ctx),
                "hermes_pin": hermes_pin,
                "agent_zero_pins": a0_pins,
                "warning": warning,
            }
        )

    async def sync_pins(self, ctx: "RouterContext", *, event: str, reason_code: str) -> Optional[str]:
        """Reconcile in-memory harness pins against active holds."""
        if not self.policy.enabled:
            return None
        if not self._gaming_hold:
            self._pin_agent_zero_gpu(ctx)

        holds = self.active_holds(ctx)
        try:
            before_hermes = ctx.harness_profiles.resolve("hermes", "default").model
        except Exception:
            before_hermes = None

        if holds:
            cpu_ok = await self._ensure_cpu_ready(
                ctx,
                force_probe=(before_hermes != self.policy.cpu_standby_slot),
            )
            if cpu_ok:
                ctx.pin_harness_memory("hermes", "default", self.policy.cpu_standby_slot)
                if before_hermes != self.policy.cpu_standby_slot:
                    self._record(ctx, event, reason_code)
                return self.policy.cpu_standby_slot
            # Fail-safe: if CPU standby is unavailable and GPU is not stopped for gaming/studio,
            # leave Hermes on its existing target with an explicit warning.
            last = self._transitions[-1] if self._transitions else None
            same_warning = (
                last is not None
                and last.get("reason_code") == "cpu_standby_unavailable_kept_pin"
                and last.get("warning") == self._last_warning
            )
            if not same_warning:
                self._record(ctx, event, "cpu_standby_unavailable_kept_pin", warning=self._last_warning)
            return before_hermes

        target_gpu = self._resolve_gpu_restore_target(ctx)
        if target_gpu == self.policy.cpu_standby_slot and self._slot_row(ctx, self.policy.cpu_standby_slot) is None:
            target_gpu = self.policy.gpu_primary_slot
        ctx.pin_harness_memory("hermes", "default", target_gpu)
        if before_hermes != target_gpu:
            self._record(ctx, event, reason_code)
        return target_gpu

    async def on_agent_zero_request_start(self, ctx: "RouterContext") -> None:
        if not self.policy.enabled or not self.policy.agent_zero_auto_shift:
            return
        async with self._lock:
            self._active_a0_requests += 1
            self._last_a0_activity_mono = time.monotonic()
            was_held = self._a0_hold
            self._a0_hold = True
            await self.sync_pins(
                ctx,
                event="agent_zero_ingress",
                reason_code="hermes_shifted_to_cpu_on_a0_activity" if not was_held else "a0_lease_refreshed",
            )

    def on_agent_zero_request_end(self) -> None:
        if not self.policy.enabled:
            return
        self._active_a0_requests = max(0, self._active_a0_requests - 1)
        self._last_a0_activity_mono = time.monotonic()

    async def evaluate_idle(self, ctx: "RouterContext") -> bool:
        """Expire Agent Zero's implicit ingress hold if idle past TTL with zero active requests."""
        if not self.policy.enabled or not self._a0_hold or self._a0_explicit_hold:
            return False
        async with self._lock:
            if not self._a0_hold or self._a0_explicit_hold or self._active_a0_requests > 0:
                return False
            if self._last_a0_activity_mono is None:
                return False
            elapsed = time.monotonic() - self._last_a0_activity_mono
            if elapsed < self.policy.agent_zero_idle_ttl_seconds:
                return False
            self._a0_hold = False
            await self.sync_pins(
                ctx,
                event="agent_zero_idle",
                reason_code="hermes_restored_to_gpu_after_a0_idle",
            )
            return True

    async def on_studio_lease_change(self, ctx: "RouterContext", *, active: bool) -> None:
        if not self.policy.enabled:
            return
        async with self._lock:
            if self._studio_hold == active:
                return
            self._studio_hold = active
            if self.policy.studio_lease_hermes_cpu:
                await self.sync_pins(
                    ctx,
                    event="studio_lease_start" if active else "studio_lease_end",
                    reason_code="hermes_shifted_to_cpu_for_studio" if active else "studio_lease_released",
                )

    async def handle_explicit_event(
        self,
        ctx: "RouterContext",
        *,
        event: str,
        harness: Optional[str] = None,
    ) -> Dict[str, Any]:
        ev = str(event or "").strip().lower()
        if ev not in _VALID_TRIGGER_EVENTS:
            raise ValueError(f"unsupported trigger event {event!r}; expected one of {sorted(_VALID_TRIGGER_EVENTS)}")
        if ev == "evaluate_idle":
            await self.evaluate_idle(ctx)
            return self.snapshot(ctx)

        target = str(harness or "").strip().lower()
        if target not in _VALID_HARNESS_TARGETS:
            raise ValueError(f"unsupported harness target {harness!r}; expected one of {sorted(_VALID_HARNESS_TARGETS)}")

        activate = ev == "harness_activate"
        async with self._lock:
            if target == "agent_zero":
                self._a0_explicit_hold = activate
                self._a0_hold = activate
                self._last_a0_activity_mono = time.monotonic() if activate else None
                await self.sync_pins(
                    ctx,
                    event=ev,
                    reason_code="agent_zero_explicit_activate" if activate else "agent_zero_explicit_deactivate",
                )
            elif target == "studio":
                self._studio_hold = activate
                await self.sync_pins(
                    ctx,
                    event=ev,
                    reason_code="studio_explicit_activate" if activate else "studio_explicit_deactivate",
                )
            elif target == "gaming":
                self._gaming_hold = activate
                if activate:
                    await self.sync_pins(ctx, event=ev, reason_code="gaming_mode_gpu_release")
                    if ctx.control_enabled and ctx.supports_start_stop and self._slot_row(ctx, self.policy.gpu_primary_slot):
                        await ctx.fleet_control.stop_slot(self.policy.gpu_primary_slot, reason="gaming_mode")
                else:
                    if ctx.control_enabled and ctx.supports_start_stop and self._slot_row(ctx, self.policy.gpu_primary_slot):
                        await ctx.fleet_control.start_slot(self.policy.gpu_primary_slot)
                    await self.sync_pins(ctx, event=ev, reason_code="gaming_mode_gpu_restore")
        return self.snapshot(ctx)

    def _hermes_pin(self, ctx: "RouterContext") -> Optional[str]:
        try:
            return ctx.harness_profiles.resolve("hermes", "default").model
        except Exception:
            return None

    def _publish_fanout(self, ctx: "RouterContext") -> None:
        """Tell capacity whether Hermes left the GPU. The pin is the proof."""
        capacity = getattr(ctx, "capacity", None)
        if capacity is None:
            return
        pin = self._hermes_pin(ctx)
        on_cpu = pin == self.policy.cpu_standby_slot
        capacity.fanout_shifts_hermes = bool(self._fanout_hold and on_cpu)
        capacity.hermes_shares_gpu = bool(self._fanout_hold and pin is not None and not on_cpu)

    async def reconcile_fanout(self, ctx: "RouterContext", *, now: Optional[float] = None) -> None:
        """Make an active Pi reservation group a trigger hold.

        Scale-up moves Hermes to the CPU slot immediately. After the last
        reservation drops, the hold stays for the reservation book's
        ``T_cool`` so a quick re-reserve does not flap the pin. In-flight
        requests keep the slot they already selected; this only changes the
        pin the next request reads.
        """
        capacity = getattr(ctx, "capacity", None)
        if not self.policy.enabled or capacity is None:
            self._fanout_hold = False
            self._fanout_cool_until = 0.0
            self._publish_fanout(ctx)
            return
        book = capacity.reservations
        async with self._lock:
            moment = book._now(now)
            active = book.active_count(moment)
            event: Optional[str] = None
            reason: Optional[str] = None
            if active > 0:
                self._fanout_cool_until = 0.0
                if not self._fanout_hold:
                    self._fanout_hold = True
                    event = "pi_fanout_start"
                    reason = "hermes_shifted_to_cpu_for_pi_fanout"
            elif self._fanout_hold:
                if self._fanout_cool_until <= 0.0:
                    self._fanout_cool_until = moment + book.cooldown_s
                elif moment >= self._fanout_cool_until:
                    self._fanout_hold = False
                    self._fanout_cool_until = 0.0
                    event = "pi_fanout_end"
                    reason = "hermes_restored_to_gpu_after_pi_fanout"
            if event is None and self._fanout_hold:
                pin = self._hermes_pin(ctx)
                if pin is not None and pin != self.policy.cpu_standby_slot:
                    event = "pi_fanout_start"
                    reason = "hermes_shifted_to_cpu_for_pi_fanout"
            if event is not None and reason is not None:
                await self.sync_pins(ctx, event=event, reason_code=reason)
            self._publish_fanout(ctx)

    def snapshot(self, ctx: "RouterContext") -> Dict[str, Any]:
        idle_remaining: Optional[float] = None
        if self._a0_hold and not self._a0_explicit_hold and self._last_a0_activity_mono is not None:
            if self._active_a0_requests > 0:
                idle_remaining = self.policy.agent_zero_idle_ttl_seconds
            else:
                idle_remaining = round(
                    max(0.0, self.policy.agent_zero_idle_ttl_seconds - (time.monotonic() - self._last_a0_activity_mono)),
                    1,
                )
        hermes_pin = self._hermes_pin(ctx)
        try:
            a0_pins = {k: v.model for k, v in ctx.harness_profiles.get("agent_zero").connections.items()}
        except Exception:
            a0_pins = {}
        cool_remaining: Optional[float] = None
        if self._fanout_hold and self._fanout_cool_until > 0.0:
            capacity = getattr(ctx, "capacity", None)
            moment = time.monotonic() if capacity is None else capacity.reservations._clock()
            cool_remaining = round(max(0.0, self._fanout_cool_until - moment), 1)
        shifted = bool(getattr(getattr(ctx, "capacity", None), "fanout_shifts_hermes", False))
        return {
            "ok": True,
            "enabled": self.policy.enabled,
            "policy": {
                "cpu_standby_slot": self.policy.cpu_standby_slot,
                "gpu_primary_slot": self.policy.gpu_primary_slot,
                "agent_zero_auto_shift": self.policy.agent_zero_auto_shift,
                "agent_zero_idle_ttl_seconds": self.policy.agent_zero_idle_ttl_seconds,
                "warm_cpu_on_startup": self.policy.warm_cpu_on_startup,
                "studio_lease_hermes_cpu": self.policy.studio_lease_hermes_cpu,
            },
            "active_holds": self.active_holds(ctx),
            "fanout_shifts_hermes": shifted,
            "fanout_cool_remaining_seconds": cool_remaining,
            "active_agent_zero_requests": self._active_a0_requests,
            "agent_zero_idle_remaining_seconds": idle_remaining,
            "hermes_pin": hermes_pin,
            "agent_zero_pins": a0_pins,
            "last_warning": self._last_warning,
            "recent_transitions": list(self._transitions),
        }
