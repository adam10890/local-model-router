"""Executor-side fanout leases.

Imperium stores the reservation (group, member, TTL) and nothing about the
job. The lease file next to the worker is the execution record: owner pid,
heartbeat, and attempt. ADR-0017 keeps that state here.

One stale rule, imported from the router, decides both this scan and the
swarm terminal reaper. There is not a second comparison.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

LEASE_TTL_S = 120
_RULE = None
_LOCK = threading.Lock()


def wall() -> float:
    return time.time()


def repo_root():
    """Router checkout. ``IMPERIUM_REPO`` wins, then the dispatcher's own default."""
    env = os.environ.get("IMPERIUM_REPO", "").strip()
    if env and (Path(env) / "local_model_router").is_dir():
        return Path(env)
    import worker_dispatch

    return Path(worker_dispatch.IMPERIUM_DEFAULT)


def _load_rule():
    global _RULE
    if _RULE is not None:
        return _RULE
    try:
        from local_model_router.helpers.stale_heartbeat import credit_stall, is_stale
    except ImportError:
        root = str(repo_root())
        if root not in sys.path:
            sys.path.insert(0, root)
        from local_model_router.helpers.stale_heartbeat import credit_stall, is_stale
    _RULE = (is_stale, credit_stall)
    return _RULE


def _is_stale(last_heartbeat, now_s, ttl_s, *, pid=None, alive=None) -> bool:
    is_stale, _credit = _load_rule()
    return is_stale(last_heartbeat, now_s, ttl_s, pid=pid, alive=alive)


def _credit_stall(last_heartbeat, now_s, stall_s):
    _is_stale_fn, credit = _load_rule()
    return credit(last_heartbeat, now_s, stall_s)


def atomic_write(path, text: str) -> None:
    """Replace ``path`` via a temp file so a reader never sees a half write."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def write_lease(
    path, *, group, member, owner_pid, attempt, now_s, ttl, worker_pid=None
):
    payload = {
        "group": group,
        "member": member,
        "owner_pid": int(owner_pid),
        "worker_pid": None if worker_pid is None else int(worker_pid),
        "heartbeat_at": float(now_s),
        "attempt": int(attempt),
        "ttl_seconds": int(ttl),
        "released": False,
    }
    with _LOCK:
        atomic_write(path, json.dumps(payload) + "\n")
    return payload


def touch_lease(path, **fields):
    path = Path(path)
    with _LOCK:
        current = read_json(path) or {}
        current.update(fields)
        atomic_write(path, json.dumps(current) + "\n")
    return current


def lease_beater(path, interval=30):
    """Return a callback that refreshes the lease, at most once per interval."""
    last = {"t": 0.0}

    def beat():
        moment = wall()
        if moment - last["t"] < interval:
            return
        last["t"] = moment
        touch_lease(path, heartbeat_at=moment, owner_pid=os.getpid())

    return beat


def emit_terminal(directory, status, *, attempt=1, extra=None, record=True) -> bool:
    """Write the one terminal record. A second call loses the race and changes nothing.

    With ``record=False`` the winner only claims the job. It writes
    ``result.json`` itself after maakav and Pen and Paper have the outcome, so
    ``status`` never reports an ending they have not received.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": status,
        "attempt": int(attempt),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "terminal": True,
    }
    if extra:
        for key, value in extra.items():
            payload.setdefault(key, value)
    try:
        fd = os.open(
            str(directory / "terminal.json"),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o644,
        )
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False))
    if not record:
        return True
    result = {
        "status": status,
        "exit_code": payload.get("exit_code"),
        "finished_at": payload["finished_at"],
        "attempt": payload["attempt"],
        "tail": payload.get("tail", ""),
    }
    result_path = directory / "result.json"
    if not result_path.exists():
        atomic_write(result_path, json.dumps(result, ensure_ascii=False))
    manifest_path = directory / "manifest.json"
    manifest = read_json(manifest_path)
    if manifest is not None:
        manifest["state"] = status
        manifest["attempt"] = payload["attempt"]
        atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
    return True


def existing_result(directory, fallback):
    found = read_json(Path(directory) / "result.json")
    return found if found is not None else fallback


def job_state(manifest, result, lease, now_s, alive) -> str:
    """Honest state. A live owner is in flight. A dead owner is not ``running``."""
    if isinstance(lease, dict) and not lease.get("released") and not result:
        pid = lease.get("owner_pid")
        ttl = lease.get("ttl_seconds") or LEASE_TTL_S
        heartbeat = lease.get("heartbeat_at")
        owner_up = pid is not None and alive(pid)
        if not owner_up and _is_stale(
            0 if heartbeat is None else heartbeat, now_s, ttl, pid=pid, alive=alive
        ):
            if pid is not None and not alive(pid):
                return "dead"
            return "stale"
    if isinstance(result, dict) and result.get("status"):
        return str(result["status"])
    declared = manifest.get("state") if isinstance(manifest, dict) else None
    if declared in {
        "waiting",
        "cancelled",
        "dead",
        "stale",
        "done",
        "failed",
        "blocked",
    }:
        return str(declared)
    runner = manifest.get("runner_pid") if isinstance(manifest, dict) else None
    if runner and not result and not alive(runner):
        return "dead"
    return str(declared or "running")


_SCANNED: dict[str, float] = {}


def recover_stale_leases(
    root, *, now_s, release, alive, kill=None, interval_s=30
) -> list:
    """Release reservations whose owner is gone.

    A live owner is in flight and is not released. A long gap since the last
    scan is host sleep: ``credit_stall`` moves that owner's heartbeat forward
    so the gap is not a missed beat. A dead owner's ``worker_pid`` tree is
    killed when the job has no terminal yet.
    """
    root = Path(root)
    released = []
    if not root.is_dir():
        return released
    key = str(root.resolve())
    previous = _SCANNED.get(key)
    _SCANNED[key] = float(now_s)
    stall = 0.0
    if previous is not None:
        gap = float(now_s) - float(previous) - float(interval_s)
        if gap > float(interval_s):
            stall = gap
    if kill is None:
        from pi_rpc import kill_process_tree

        kill = kill_process_tree
    for path in sorted(root.rglob("lease.json")):
        lease = read_json(path)
        if lease is None or lease.get("released"):
            continue
        pid = lease.get("owner_pid")
        ttl = lease.get("ttl_seconds") or LEASE_TTL_S
        heartbeat = (
            0 if lease.get("heartbeat_at") is None else lease.get("heartbeat_at")
        )
        owner_up = pid is not None and alive(pid)
        if owner_up:
            adjusted = _credit_stall(heartbeat, now_s, stall)
            if stall and adjusted != heartbeat:
                touch_lease(path, heartbeat_at=adjusted)
            continue
        if not _is_stale(heartbeat, now_s, ttl, pid=pid, alive=alive):
            continue
        group, member = lease.get("group"), lease.get("member")
        directory = path.parent
        finished = (directory / "terminal.json").is_file() or (
            directory / "result.json"
        ).is_file()
        worker = lease.get("worker_pid")
        if worker and not finished:
            try:
                kill(worker)
            except Exception:
                pass
        if group and member and release is not None:
            try:
                release(str(group), str(member))
            except Exception:
                pass
            released.append((str(group), str(member)))
        if not finished:
            emit_terminal(
                directory,
                "dead",
                attempt=int(lease.get("attempt") or 1),
                extra={"reason": "owner_dead"},
            )
        touch_lease(path, released=True)
    return released


class CapacityDenied(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def admitting_snapshot(total_slots=8, active=0, sleeping=False, pool=100000):
    """A snapshot shape matching ``GET /fleet/capacity`` for hermetic tests."""
    return {
        "ok": True,
        "slots": {
            "gpu": {
                "role": "chat",
                "total_slots": total_slots,
                "active": active,
                "is_sleeping": sleeping,
                "n_ctx": pool,
            }
        },
        "kv": {"used_tokens": 0, "pool_tokens": pool},
        "context_budget": {"pool_tokens": pool, "n_eff": 1, "budget_tokens": pool},
    }


def _slot(snapshot):
    slots = snapshot.get("slots") if isinstance(snapshot, dict) else None
    if not isinstance(slots, dict):
        return None, {}
    chosen = None
    for slot in slots.values():
        if isinstance(slot, dict) and slot.get("role") == "chat":
            chosen = slot
            break
    if chosen is None:
        for slot in slots.values():
            if isinstance(slot, dict):
                chosen = slot
                break
    budget = snapshot.get("context_budget")
    return chosen, budget if isinstance(budget, dict) else {}


def assess_capacity(snapshot, count):
    """``(ok, fail_fast, message)`` using the router's ``can_admit_parallel`` rule.

    Sleep, a missing pool, and a fanout larger than the server fail immediately.
    A busy slot waits: a finished request can free it.
    """
    no_pool = (
        "The router has not reported a live context pool yet, so fanout has no budget."
    )
    if not isinstance(snapshot, dict):
        return False, True, no_pool
    chosen, budget = _slot(snapshot)
    kv = snapshot.get("kv") if isinstance(snapshot.get("kv"), dict) else {}
    pool = budget.get("pool_tokens")
    if pool is None and isinstance(chosen, dict):
        pool = chosen.get("n_ctx") or chosen.get("pool_tokens")
    sleeping = bool(isinstance(chosen, dict) and chosen.get("is_sleeping"))
    total = chosen.get("total_slots") if isinstance(chosen, dict) else None
    if isinstance(total, bool) or not isinstance(total, int):
        total = None
    active = chosen.get("active") if isinstance(chosen, dict) else 0
    if isinstance(active, bool) or not isinstance(active, int):
        active = 0
    if sleeping:
        return False, True, "The loaded model is asleep, so fanout cannot start."
    if chosen is None or total is None or not isinstance(pool, int) or pool <= 0:
        return False, True, no_pool
    if count > total:
        return (
            False,
            True,
            f"Fanout asked for {count} workers and the server has only {total} slots.",
        )
    try:
        from local_model_router.service.capacity import (
            CapacityRequest,
            CapacityView,
            can_admit_parallel,
        )
    except ImportError:
        repo = str(repo_root())
        if repo not in sys.path:
            sys.path.insert(0, repo)
        try:
            from local_model_router.service.capacity import (
                CapacityRequest,
                CapacityView,
                can_admit_parallel,
            )
        except Exception:
            return False, True, no_pool
    used = kv.get("used_tokens") or 0
    if isinstance(used, bool) or not isinstance(used, int):
        used = 0
    n_eff = budget.get("n_eff") or 1
    if isinstance(n_eff, bool) or not isinstance(n_eff, int):
        n_eff = 1
    view = CapacityView(
        total_slots=total,
        active=active + max(0, count - 1),
        pool_tokens=pool,
        used_tokens=used,
        is_sleeping=False,
        n_eff=n_eff,
    )
    request = CapacityRequest(
        prompt_uncached=2048,
        out_est=2048,
        priority="normal",
        role="chat",
        needs_tools=True,
    )
    allowed, failures = can_admit_parallel(request, view)
    if allowed and active + count <= total:
        return True, False, ""
    if "slot_ceiling" in failures or active + count > total:
        return (
            False,
            False,
            (
                f"Waiting for capacity: {count} workers need a free slot ({active} of {total} busy)."
            ),
        )
    reason = ", ".join(failures) or "full"
    return (
        False,
        False,
        (
            f"Waiting for capacity: the live KV budget cannot admit {count} more workers ({reason})."
        ),
    )


def before_fanout(snapshot, count):
    """The pre-dispatch gate. ``cancel`` stops the spawn and keeps the human message."""
    ok, fail_fast, message = assess_capacity(snapshot, count)
    return {"cancel": not ok, "fail_fast": fail_fast, "message": message}


def wait_for_capacity(fetch, before, count, wait_s, sleep, clock, on_wait=None):
    deadline = clock() + max(0.0, float(wait_s))
    last = "Fanout is waiting for capacity."
    announced = False
    while True:
        try:
            snapshot = fetch()
        except Exception:
            decision = {
                "cancel": True,
                "fail_fast": True,
                "message": "The router did not answer GET /fleet/capacity, so fanout did not start.",
            }
        else:
            decision = before(snapshot, count)
            if not isinstance(decision, dict):
                decision = {"cancel": True, "fail_fast": True, "message": last}
        if not decision.get("cancel"):
            return snapshot
        last = decision.get("message") or last
        if decision.get("fail_fast") or clock() >= deadline:
            raise CapacityDenied(last)
        if on_wait is not None and not announced:
            on_wait(last)
            announced = True
        remaining = deadline - clock()
        if remaining <= 0:
            raise CapacityDenied(last)
        sleep(min(0.25, remaining))
