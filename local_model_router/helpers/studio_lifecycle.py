"""Observation of one Studio renderer attempt. Does not lease the GPU or run ComfyUI.

The order matches ``cmd_run`` in ImperiumStudio ``studio.py``: the intent is
noted before ``gpu_lease``, and a completion is accepted only after
``queue_and_wait_ex`` would treat the history entry as completed
(``completed`` is true and ``status_str`` is not ``error``). The ComfyUI
``prompt_id`` correlates that completion with the attempt. Prompt ids stay
only while that attempt is inside the retention window. Terminal completion
or failure closes the matching open intent. This module does not import or
execute ``studio.py``.
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Mapping

from local_model_router.helpers.workload_forecast import WorkloadSample, WorkloadSignal, WorkloadStats

RENDER_PHASE = "render"
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_MAX_ATTEMPTS = 32


class StudioLifecycle:
    """Bounded local memory of Studio renderer attempts. ``source_name`` is the fleet reader."""

    source_name = "studio_lifecycle"

    def __init__(self, stats: WorkloadStats | None = None) -> None:
        self.stats = stats or WorkloadStats()
        self._attempts: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._done: set[str] = set()
        self._prompts: set[str] = set()
        self._prompt_by_job: dict[str, str] = {}
        self._failed: set[str] = set()
        self._open: WorkloadSignal | None = None
        self._open_job: str | None = None
        self._delivery = {"accepted": 0, "learned": 0, "duplicates": 0}

    def __call__(self) -> WorkloadSignal | None:
        return self._open

    def retained(self) -> tuple[int, int]:
        """Attempt records and prompt ids still inside the retention window."""
        return len(self._order), len(self._prompts)

    def delivery_report(self) -> dict[str, int]:
        """Accepted, learned, and duplicate events. Learning is measured demand only."""
        return dict(self._delivery)

    def accept_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Accept one cross-process event. Delivery does not imply a learned sample."""
        kind = event.get("kind")
        job_id = event.get("job_id")
        if kind not in {"intent", "completion", "failure"} or not isinstance(job_id, str):
            return _event_result(False, False, False, "rejected")
        if _invalid_event_types(event):
            return _event_result(False, False, False, "rejected")
        at = float(event["at"]) if "at" in event else time.time()
        if kind == "completion":
            prompt_id = event.get("prompt_id")
            if not isinstance(prompt_id, str) or _ID.fullmatch(prompt_id) is None:
                return _event_result(False, False, False, "rejected")
            if job_id in self._failed:
                self._delivery["duplicates"] += 1
                return _event_result(True, False, True, "duplicate")
        if kind == "intent":
            if job_id in self._failed or job_id in self._done or (
                self._open_job == job_id and self._open is not None
            ):
                self._delivery["duplicates"] += 1
                return _event_result(True, False, True, "duplicate")
            raw_notice = event.get("advance_notice_s")
            notice = None if raw_notice is None else float(raw_notice)
            if self.note_intent(job_id, at=at, advance_notice_s=notice) is None:
                return _event_result(False, False, False, "rejected")
            self._delivery["accepted"] += 1
            return _event_result(True, False, False, "intent")
        if kind == "failure":
            if job_id not in self._attempts:
                return _event_result(False, False, False, "rejected")
            if job_id in self._failed or job_id in self._done:
                self.note_failure(job_id)
                self._delivery["duplicates"] += 1
                return _event_result(True, False, True, "duplicate")
            self.note_failure(job_id)
            self._failed.add(job_id)
            self._delivery["accepted"] += 1
            return _event_result(True, False, False, "failure")
        prompt_id = event.get("prompt_id")
        if not isinstance(prompt_id, str) or job_id not in self._attempts:
            return _event_result(False, False, False, "rejected")
        if job_id in self._done or prompt_id in self._prompts:
            self.note_completion(
                job_id,
                prompt_id=prompt_id,
                at=at,
                isolated=False,
                demand=None,
            )
            self._delivery["duplicates"] += 1
            return _event_result(True, False, True, "duplicate")
        learned = self.note_completion(
            job_id,
            prompt_id=prompt_id,
            at=at,
            isolated=event.get("isolated") is True,
            demand=event,
        )
        self._delivery["accepted"] += 1
        if learned:
            self._delivery["learned"] += 1
            return _event_result(True, True, False, "measured")
        return _event_result(True, False, False, "attribution_unknown")

    def attribution(self, job_id: str) -> str:
        attempt = self._attempts.get(job_id)
        if attempt is None:
            return "unknown"
        return str(attempt.get("attribution") or "unknown")

    def note_intent(
        self,
        job_id: str,
        *,
        at: float,
        advance_notice_s: float | None = None,
    ) -> WorkloadSignal | None:
        if _ID.fullmatch(job_id) is None or job_id in self._failed or job_id in self._done:
            return None
        signal = WorkloadSignal("studio", RENDER_PHASE, at, "intent", advance_notice_s)
        self._attempts[job_id] = {"prompt_id": None, "attribution": "unknown"}
        self._remember(job_id)
        self._open = signal
        self._open_job = job_id
        return signal

    def note_completion(
        self,
        job_id: str,
        *,
        prompt_id: str,
        at: float,
        isolated: bool,
        demand: Mapping[str, Any] | None,
    ) -> bool:
        """Record one verified completion. A replay inside the window does not count."""
        if job_id not in self._attempts or _ID.fullmatch(prompt_id) is None:
            return False
        if job_id in self._failed:
            self._close_open(job_id)
            return False
        if job_id in self._done or prompt_id in self._prompts:
            self._close_open(job_id)
            return False
        self._done.add(job_id)
        self._prompts.add(prompt_id)
        self._prompt_by_job[job_id] = prompt_id
        self._attempts[job_id]["prompt_id"] = prompt_id
        self._close_open(job_id)
        if not isolated or not isinstance(demand, Mapping):
            self._attempts[job_id]["attribution"] = "unknown"
            return False
        recorded = self.stats.record(
            WorkloadSample(
                "studio",
                RENDER_PHASE,
                at,
                demand.get("cpu_pct"),  # type: ignore[arg-type]
                demand.get("ram_mb"),  # type: ignore[arg-type]
                demand.get("gpu_pct"),  # type: ignore[arg-type]
                demand.get("vram_mb"),  # type: ignore[arg-type]
            )
        )
        self._attempts[job_id]["attribution"] = "isolated" if recorded else "unknown"
        return recorded

    def note_failure(self, job_id: str) -> bool:
        """Close the matching open intent. A failure is not a learned aggregate."""
        if job_id not in self._attempts:
            return False
        if job_id not in self._done:
            self._attempts[job_id]["attribution"] = "unknown"
        self._close_open(job_id)
        return True

    def _close_open(self, job_id: str) -> None:
        if self._open_job == job_id:
            self._open = None
            self._open_job = None

    def _remember(self, job_id: str) -> None:
        # ponytail: prompt ids share the 32-attempt window. Upgrade path: sqlite
        # aggregates once a verified event source is durable. No prompt text.
        if job_id in self._order:
            self._order.remove(job_id)
        self._order.append(job_id)
        while len(self._order) > _MAX_ATTEMPTS:
            self._forget(self._order.pop(0))

    def _forget(self, job_id: str) -> None:
        self._attempts.pop(job_id, None)
        self._done.discard(job_id)
        self._failed.discard(job_id)
        prompt_id = self._prompt_by_job.pop(job_id, None)
        if isinstance(prompt_id, str):
            self._prompts.discard(prompt_id)
        if self._open_job == job_id:
            self._open = None
            self._open_job = None


def follow_renderer_lifecycle(
    lifecycle: StudioLifecycle,
    job_id: str,
    *,
    at: float,
    renderer: Callable[[str], Mapping[str, Any]],
    advance_notice_s: float | None = None,
) -> dict[str, Any]:
    """Follow the renderer lifecycle with an injected renderer. No GPU lease is taken."""
    signal = lifecycle.note_intent(job_id, at=at, advance_notice_s=advance_notice_s)
    try:
        result = renderer(job_id)
    except Exception:
        if signal is not None:
            lifecycle.note_failure(job_id)
        raise
    verified = _verified_completion(result)
    learned = False
    if signal is not None and verified:
        learned = lifecycle.note_completion(
            job_id,
            prompt_id=str(result.get("prompt_id")),
            at=float(result.get("completed_at", at)),
            isolated=result.get("isolated") is True,
            demand=result,
        )
    elif signal is not None:
        lifecycle.note_failure(job_id)
    return {
        "intent_before_renderer": signal is not None,
        "verified": verified,
        "learned": learned,
        "prompt_id": result.get("prompt_id") if isinstance(result, Mapping) else None,
    }


def _event_result(delivered: bool, learned: bool, duplicate: bool, reason: str) -> dict[str, Any]:
    return {
        "delivered": delivered,
        "learned": learned,
        "duplicate": duplicate,
        "reason": reason,
    }


def _invalid_event_types(event: Mapping[str, Any]) -> bool:
    if "at" in event and not _number(event.get("at")):
        return True
    if "advance_notice_s" in event and event.get("advance_notice_s") is not None and not _number(event.get("advance_notice_s")):
        return True
    if "phase" in event and not isinstance(event.get("phase"), str):
        return True
    if "prompt_id" in event and not isinstance(event.get("prompt_id"), str):
        return True
    if "isolated" in event and not isinstance(event.get("isolated"), bool):
        return True
    return any(key in event and not _number(event.get(key)) for key in ("cpu_pct", "ram_mb", "gpu_pct", "vram_mb"))


def _number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _verified_completion(result: object) -> bool:
    if not isinstance(result, Mapping):
        return False
    if result.get("status_str") == "error" or result.get("completed") is not True:
        return False
    prompt_id = result.get("prompt_id")
    return isinstance(prompt_id, str) and _ID.fullmatch(prompt_id) is not None
