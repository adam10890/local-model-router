"""Read Pen & Paper / Pi job files for the live dashboard.

The on-disk layout belongs to ``worker_dispatch``. This module only reads it.
Imperium does not store the jobs (ADR-0017).

``main`` writes ``manifest.json`` and, when the job ends, ``result.json``.
A directory with no result is ``running``, which is what ``read_jobs`` reports.
PR #66 adds ``lease.json`` (owner pid, heartbeat, attempt) and one
``terminal.json``. Those files are recognized here when they are present.
If that format's field names move after the merge, this is the only module
that has to change.

# ponytail: the stale check matches helpers/stale_heartbeat.py on PR #66.
# Call that helper from here once it is on main, instead of keeping a copy.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SECRET = re.compile(
    r"(?i)(api[_-]?key|token|password|secret|bearer)\s*[:=]|sk-|-----BEGIN "
)
_ACTIVE = {"running", "waiting", "stale", "dead"}
_FINISHED = {"done", "failed", "blocked", "cancelled"}
_MAX_DIRS = 200
_READ_CAP = 65536
_LEASE_TTL_S = 120


def jobs_root() -> Optional[Path]:
    """Same root ``worker_dispatch.jobs_dir`` uses. ``None`` when it is unset."""
    base = os.environ.get("WORKER_JOBS_DIR")
    if base and base.strip():
        return Path(base.strip())
    return None


def default_alive(pid: object) -> bool:
    """Whether a pid still exists. Signal 0 is not used on Windows."""
    if isinstance(pid, bool):
        return False
    try:
        number = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(number)
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _windows_pid_alive(pid: int) -> bool:
    import ctypes

    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    ctypes.windll.kernel32.CloseHandle(handle)
    return True


def _lease_stale(
    lease: dict[str, Any], now_s: float, alive: Callable[[object], bool]
) -> bool:
    pid = lease.get("owner_pid")
    if pid is not None and not alive(pid):
        return True
    heartbeat = lease.get("heartbeat_at")
    ttl = lease.get("ttl_seconds")
    if ttl is None:
        ttl = _LEASE_TTL_S
    try:
        return float(now_s) - float(heartbeat) > float(ttl)
    except (TypeError, ValueError):
        return True


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8")[:_READ_CAP])
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _token(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ID.fullmatch(text) or _SECRET.search(text):
        return None
    return text


def _whole(value: object) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > 1000:
        return None
    return value


def _stamp(value: object) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _title(directory: Path) -> Optional[str]:
    brief = directory / "brief.md"
    try:
        raw = brief.read_text(encoding="utf-8")[:200]
    except OSError:
        return None
    line = raw.splitlines()[0].strip() if raw else ""
    if not line.startswith("#"):
        return None
    title = line.lstrip("#").strip()
    if not title or len(title) > 120 or _SECRET.search(title):
        return None
    return title


def _model(directory: Path) -> tuple[Optional[str], Optional[str]]:
    payload = _read_json(directory / "models.json")
    if payload is None:
        return None, None
    providers = payload.get("providers")
    provider = providers.get("imperium") if isinstance(providers, dict) else None
    if not isinstance(provider, dict):
        return None, None
    models = provider.get("models")
    model = None
    if isinstance(models, list) and models and isinstance(models[0], dict):
        model = _token(models[0].get("id"))
    headers = provider.get("headers")
    agent = _token(headers.get("x-agent-id")) if isinstance(headers, dict) else None
    return model, agent


def _state(
    manifest: Optional[dict[str, Any]],
    result: Optional[dict[str, Any]],
    lease: Optional[dict[str, Any]],
    terminal: Optional[dict[str, Any]],
    now_s: float,
    alive: Callable[[object], bool],
) -> str:
    if isinstance(terminal, dict) and terminal.get("status"):
        return str(terminal["status"])
    if isinstance(lease, dict) and not lease.get("released") and not result:
        if _lease_stale(lease, now_s, alive):
            pid = lease.get("owner_pid")
            if pid is not None and not alive(pid):
                return "dead"
            return "stale"
    if isinstance(result, dict) and result.get("status"):
        return str(result["status"])
    declared = manifest.get("state") if isinstance(manifest, dict) else None
    if declared in _ACTIVE or declared in _FINISHED:
        return str(declared)
    runner = manifest.get("runner_pid") if isinstance(manifest, dict) else None
    if runner and not result and not alive(runner):
        return "dead"
    if manifest is not None:
        return "running"
    if isinstance(lease, dict) and not lease.get("released"):
        return "running"
    return "untracked"


def _attempt(*sources: Optional[dict[str, Any]]) -> Optional[int]:
    for source in sources:
        if not isinstance(source, dict) or "attempt" not in source:
            continue
        found = _whole(source.get("attempt"))
        if found is not None:
            return found
    return None


def _row(
    directory: Path,
    manifest: Optional[dict[str, Any]],
    result: Optional[dict[str, Any]],
    lease: Optional[dict[str, Any]],
    terminal: Optional[dict[str, Any]],
    now_s: float,
    alive: Callable[[object], bool],
) -> dict[str, Any]:
    state = _state(manifest, result, lease, terminal, now_s, alive)
    manifest = manifest or {}
    group = _token((lease or {}).get("group")) or _token(manifest.get("group"))
    member = _token((lease or {}).get("member")) or _token(manifest.get("member"))
    started = _stamp(manifest.get("created_at"))
    heartbeat = None
    if isinstance(lease, dict) and not lease.get("released"):
        heartbeat = _stamp(lease.get("heartbeat_at"))
    model, agent = _model(directory)
    title = (
        _title(directory) or member or _token(manifest.get("job_id")) or directory.name
    )
    title = (
        title
        if isinstance(title, str) and not _SECRET.search(title)
        else (member or directory.name)
    )
    return {
        "id": _token(manifest.get("job_id"))
        or (f"{group}-{member}" if group and member else directory.name),
        "title": title[:120],
        "page": member,
        "group": group,
        "executor": _token(manifest.get("executor")),
        "status": state if isinstance(state, str) else "untracked",
        "attempt": _attempt(lease, terminal, manifest, result),
        "elapsed_s": None if started is None else max(0.0, round(now_s - started, 1)),
        "heartbeat_at": heartbeat,
        "heartbeat_age_s": None
        if heartbeat is None
        else max(0.0, round(now_s - heartbeat, 1)),
        "model": model,
        "agent_id": agent,
        "session": _token(manifest.get("pnp_session")),
    }


def read_live_jobs(
    root: Optional[Path] = None,
    *,
    now: Optional[float] = None,
    alive: Optional[Callable[[object], bool]] = None,
) -> dict[str, Any]:
    """Active jobs only. A missing root is not an empty list."""
    path = jobs_root() if root is None else root
    if path is None or not path.exists():
        return _closed("missing")
    if not path.is_dir():
        return _closed("unreadable")
    moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    check = default_alive if alive is None else alive
    rows: list[dict[str, Any]] = []
    unreadable = 0
    untracked = 0
    finished = 0
    saw_lease = False
    seen = 0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [name for name in dirnames if name != "__pycache__"]
        directory = Path(dirpath)
        if directory == path:
            continue
        has_manifest = "manifest.json" in filenames
        has_lease = "lease.json" in filenames
        if has_lease:
            saw_lease = True
        if not has_manifest and not has_lease:
            if "brief.md" in filenames or "models.json" in filenames:
                untracked += 1
            continue
        seen += 1
        if seen > _MAX_DIRS:
            unreadable += 1
            break
        manifest = _read_json(directory / "manifest.json") if has_manifest else None
        if has_manifest and manifest is None:
            unreadable += 1
            if not has_lease:
                continue
        lease = _read_json(directory / "lease.json") if has_lease else None
        if has_lease and lease is None:
            unreadable += 1
        result = _read_json(directory / "result.json")
        terminal = _read_json(directory / "terminal.json")
        item = _row(directory, manifest, result, lease, terminal, moment, check)
        if item["status"] in _ACTIVE:
            rows.append(item)
        elif item["status"] in _FINISHED:
            finished += 1
    rows.sort(
        key=lambda item: (str(item.get("group") or ""), str(item.get("id") or ""))
    )
    groups: dict[str, dict[str, Any]] = {}
    for item in rows:
        key = item.get("group") or item["id"]
        group = groups.setdefault(
            key,
            {
                "id": key,
                "kind": "fanout" if item.get("group") else "task",
                "title": key if item.get("group") else (item.get("title") or key),
                "members": [],
            },
        )
        group["members"].append(item)
    return {
        "status": "ok",
        "lower_bound": unreadable > 0,
        "unreadable": unreadable,
        "untracked_pages": untracked,
        "finished_omitted": finished,
        "record_format": "lease" if saw_lease else "manifest",
        "groups": list(groups.values()),
    }


def _closed(status: str) -> dict[str, Any]:
    return {
        "status": status,
        "lower_bound": None,
        "unreadable": None,
        "untracked_pages": None,
        "finished_omitted": None,
        "record_format": None,
        "groups": None,
    }
