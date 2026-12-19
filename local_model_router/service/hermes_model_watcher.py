"""Follow recent Hermes sessions and safely swap one managed GPU slot."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import socket
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import aiohttp
import yaml

from local_model_router.service.readiness import display_model_stem

logger = logging.getLogger("uvicorn.error").getChild("imperium.hermes_gpu")

STUDIO_LEASE_REASON = "studio_lease"
STUDIO_LEASE_RETRY_AFTER = 120
_SWAP_WAIT_ENV = "IMPERIUM_SWAP_WAIT_SECONDS"
_SWAP_WAIT_LEGACY_ENV = "A0_LMM_ROUTER_SWAP_WAIT_SECONDS"
_MAX_SWAP_WAIT_SECONDS = 60.0
_LEASE_WAIT_ENV = "IMPERIUM_LEASE_WAIT_SECONDS"
# Below Hermes local TTFB watchdog (900s): a held request must not be killed client-side.
LEASE_WAIT_CEILING_SECONDS = 840.0
_LEASE_POLL_SECONDS = 1.0

# Omitted profiles stay "off" so an old file does not start advertising thinking.
DEFAULT_REASONING_DEFAULT = "off"
REASONING_LEVELS = ("off", "low", "medium", "high")
# Same ratio context planning uses when it bounds history.
DEFAULT_COMPACTION_THRESHOLD_RATIO = 0.70
# Model-agnostic llama.cpp fragments. enable_thinking is the switch most
# Jinja templates honor. thinking_budget is a hint for templates that read it;
# templates that do not know the key ignore it. off sends no thinking budget.
DEFAULT_REASONING_EFFORTS: dict[str, dict[str, Any]] = {
    "off": {"chat_template_kwargs": {"enable_thinking": False}},
    "low": {"chat_template_kwargs": {"enable_thinking": True, "thinking_budget": 1024}},
    "medium": {"chat_template_kwargs": {"enable_thinking": True, "thinking_budget": 8192}},
    "high": {"chat_template_kwargs": {"enable_thinking": True, "thinking_budget": 32768}},
}
_LAUNCH_EXCLUDED_KEYS = {
    "default_max_tokens",
    "chat_template_path",
    "reasoning_default",
    "reasoning_efforts",
    "supported_reasoning_efforts",
    "compaction_threshold_ratio",
}


def _clamp_lease_wait(raw: Any) -> float:
    try:
        return max(0.0, min(LEASE_WAIT_CEILING_SECONDS, float(raw)))
    except (TypeError, ValueError):
        return 0.0


def _clamp_swap_wait(raw: Any) -> float:
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed):
        return 0.0
    return max(0.0, min(_MAX_SWAP_WAIT_SECONDS, parsed))

_HERMES_TO_PROFILE = {
    "ornith": "ornith",
    "local": "ornith",
    "uncensored": "qwen38_27b",
    "qwen38_27b": "qwen38_27b",
}
_PROFILE_EQUIVALENTS: dict[str, tuple[str, ...]] = {
    "local": ("local", "ornith"),
    "ornith": ("local", "ornith"),
    "uncensored": ("uncensored", "qwen38_27b"),
    "qwen38_27b": ("uncensored", "qwen38_27b"),
}
_EFFORT_LADDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_ROUTER_ONLY_PROFILE_KEYS = {"default_max_tokens", "supported_reasoning_efforts"}
_JINJA_EFFORT_ALLOWLIST_RE = re.compile(
    r"reasoning_effort[^\n{};]*?\bin\s*[\(\[]([^\)\]]+)[\)\]]",
    re.IGNORECASE,
)


def extract_template_reasoning_efforts(
    chat_template: str = "",
    extra_args: tuple[Any, ...] | list[Any] = (),
) -> Optional[tuple[str, ...]]:
    """Infer supported reasoning_effort values from llama-server args or Jinja template."""
    args = [str(item).strip().lower() for item in (extra_args or ())]
    for idx, token in enumerate(args):
        if token == "--reasoning=off" or (token == "--reasoning" and idx + 1 < len(args) and args[idx + 1] == "off"):
            return ("none",)
    if not isinstance(chat_template, str) or not chat_template:
        return None
    match = _JINJA_EFFORT_ALLOWLIST_RE.search(chat_template)
    if not match:
        return None
    found = {
        item.strip().lower()
        for item in re.findall(r"['\"]([a-zA-Z0-9_-]+)['\"]", match.group(1))
        if item.strip().lower() in _EFFORT_LADDER
    }
    ordered = tuple(level for level in _EFFORT_LADDER if level in found)
    return ordered or None
_NON_RETRYABLE_START_CODES = {
    "invalid_slot_name",
    "model_missing",
    "port_in_use",
    "process_identity_changed",
    "process_ownership_unverified",
    "state_write_failed",
}

PinFn = Callable[[str], None]
ManagerFactory = Callable[[], Any]
InspectFn = Callable[[], dict[int, str]]
ProbeFn = Callable[[int], dict[str, Any] | Awaitable[dict[str, Any]]]
PublishFn = Callable[[str, str, Optional[int]], None]
ClearFn = Callable[[str], None]
SleepFn = Callable[[float], Awaitable[None]]


def _log_profile_name(profile_id: Optional[str]) -> str:
    if profile_id in {"local", "ornith"}:
        return "local"
    if profile_id in {"uncensored", "qwen38_27b"}:
        return "uncensored"
    return profile_id or "none"


def resolve_profile_key(name: Optional[str], profiles: dict[str, Any]) -> Optional[str]:
    raw = str(name or "").strip().lower()
    if not raw or "/" in raw:
        return None
    for candidate in _PROFILE_EQUIVALENTS.get(raw, (raw,)):
        if candidate in profiles:
            return candidate
    return None


def normalize_hermes_model(name: str) -> Optional[str]:
    raw = str(name or "").strip().lower()
    if not raw or "/" in raw:
        return None
    return _HERMES_TO_PROFILE.get(raw)


def decide_swap(desired: Optional[str], loaded: Optional[str], swapping: bool) -> str:
    if swapping:
        return "busy"
    if not desired or desired == loaded:
        return "idle"
    return "swap"


# Work nobody is waiting on in a chat. Any other source counts as interactive.
BACKGROUND_SESSION_SOURCES = frozenset({"cron", "kanban", "subagent"})


def pick_session_model(rows: list[dict[str, Any]]) -> Optional[str]:
    """Return the local GPU model of the newest open, non-archived session.

    Interactive sessions outrank background ones, so a scheduled job cannot
    swap the model out from under an active chat.
    """
    ranked = sorted(
        rows,
        key=lambda row: (
            row.get("source") not in BACKGROUND_SESSION_SOURCES,
            _timestamp_epoch(row.get("last_activity_at") or row.get("started_at")),
        ),
        reverse=True,
    )
    for row in ranked:
        if row.get("ended_at") not in (None, "", 0) or int(row.get("archived") or 0):
            continue
        mapped = normalize_hermes_model(str(row.get("model") or ""))
        if mapped:
            return mapped
        cfg = row.get("model_config")
        if isinstance(cfg, str) and cfg.strip():
            try:
                parsed = json.loads(cfg)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                mapped = normalize_hermes_model(str(parsed.get("model") or ""))
                if mapped:
                    return mapped
    return None


def _timestamp_epoch(value: Any) -> float:
    """Normalize Hermes REAL epochs and ISO-8601 timestamps for ordering."""
    if isinstance(value, bool) or value in (None, ""):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    raw = str(value).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def default_model_from_yaml(text: str) -> Optional[str]:
    data = yaml.safe_load(text) or {}
    model = data.get("model") if isinstance(data, dict) else None
    if isinstance(model, dict):
        mapped = normalize_hermes_model(str(model.get("default") or ""))
        if mapped:
            return mapped
    provider = (data.get("providers") or {}).get("lmm-router") if isinstance(data, dict) else None
    if isinstance(provider, dict):
        return normalize_hermes_model(str(provider.get("default_model") or ""))
    return None


def match_loaded_profile(hint: str, profiles: dict[str, dict[str, Any]]) -> Optional[str]:
    text = str(hint or "").strip().lower()
    if not text:
        return None
    resolved = resolve_profile_key(text, profiles)
    if resolved:
        return resolved
    for profile_id, profile in profiles.items():
        path = str(profile.get("model_path") or "").replace("\\", "/").lower()
        stem = Path(path).stem.lower()
        parts = {part.lower() for part in Path(path).parts if part}
        model_id = str(profile.get("model_id") or "").lower()
        if text in {stem, model_id, profile_id.lower()} | parts or (stem and stem in text):
            return profile_id
    return None


def public_hermes_model_ids() -> tuple[str, ...]:
    return ("local", "uncensored")


def pin_extra_ids(profiles: dict[str, dict[str, Any]]) -> set[str]:
    ids = set(public_hermes_model_ids())
    ids.update(profiles)
    for profile in profiles.values():
        model_id = str(profile.get("model_id") or "").strip()
        if model_id:
            ids.add(model_id)
    return ids


def profile_bool(profile: Optional[dict[str, Any]], key: str, default: bool = False) -> bool:
    if not isinstance(profile, dict):
        return default
    value = profile.get(key)
    return value if isinstance(value, bool) else default


def _compaction_ratio(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_COMPACTION_THRESHOLD_RATIO
    if not math.isfinite(parsed) or parsed <= 0 or parsed > 1:
        return DEFAULT_COMPACTION_THRESHOLD_RATIO
    return parsed


def _reasoning_default(value: Any) -> str:
    level = str(value or "").strip().lower()
    if level in REASONING_LEVELS:
        return level
    return DEFAULT_REASONING_DEFAULT


def _copy_efforts(source: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    copied: dict[str, dict[str, Any]] = {}
    for level, spec in source.items():
        kwargs = spec.get("chat_template_kwargs")
        effort = dict(spec)
        if isinstance(kwargs, dict):
            effort["chat_template_kwargs"] = dict(kwargs)
        copied[level] = effort
    return copied


def _reasoning_efforts(value: Any) -> dict[str, dict[str, Any]]:
    efforts = _copy_efforts(DEFAULT_REASONING_EFFORTS)
    if not isinstance(value, dict):
        return efforts
    for key, spec in value.items():
        level = str(key).strip().lower()
        if level in REASONING_LEVELS and isinstance(spec, dict):
            efforts[level] = spec
    return efforts


def normalize_gpu_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Fill optional reasoning and compaction fields. Old profiles still load."""
    profile = dict(raw)
    profile["supports_tools"] = profile_bool(raw, "supports_tools")
    profile["supports_vision"] = profile_bool(raw, "supports_vision")
    profile["supports_json_mode"] = profile_bool(raw, "supports_json_mode")
    profile["reasoning_default"] = _reasoning_default(raw.get("reasoning_default"))
    profile["reasoning_efforts"] = _reasoning_efforts(raw.get("reasoning_efforts"))
    profile["compaction_threshold_ratio"] = _compaction_ratio(
        raw.get("compaction_threshold_ratio", DEFAULT_COMPACTION_THRESHOLD_RATIO)
    )
    return profile


def hermes_profile_for_listing(cfg: HermesGpuConfig, model_id: str, loaded: Optional[str]) -> Optional[str]:
    """`local` follows the loaded GGUF. Other ids keep their own profile."""
    if model_id == "local" and loaded in cfg.profiles:
        return loaded
    return cfg.profile_for_model(model_id)


def describe_hermes_profile(
    profile: dict[str, Any],
    *,
    profile_id: Optional[str],
    effective_n_ctx: Any = None,
    context_source: Optional[str] = None,
    live: bool = False,
) -> dict[str, Any]:
    """OpenAI-compatible facts for one Hermes profile. Extra keys stay under meta."""
    normalized = normalize_gpu_profile(profile)
    measured = _positive_int(effective_n_ctx) if live else None
    configured = _positive_int(normalized.get("context_size"))
    token_base = measured if measured is not None else configured
    ratio = normalized["compaction_threshold_ratio"]
    # Thousandths keep a two-decimal ratio exact: 0.70 of 131072 is 91750 tokens.
    supported = normalized["reasoning_default"] in {"low", "medium", "high"}
    vision = normalized["supports_vision"]
    return {
        "capabilities": {
            "tools": normalized["supports_tools"],
            "vision": vision,
            "json_mode": normalized["supports_json_mode"],
            "reasoning": supported,
        },
        "context_size": measured,
        "meta": {
            "hermes_gpu": True,
            "hermes_profile": profile_id,
            "configured_n_ctx": normalized.get("context_size"),
            "effective_n_ctx": measured,
            "context_source": context_source if measured else None,
            "supports_vision": vision,
            "vision_note": None if vision else "No mmproj is loaded in this profile",
            "reasoning": {
                "supported": supported,
                "default": normalized["reasoning_default"],
            },
            "compaction_threshold_ratio": ratio,
            "compaction_threshold_tokens": (token_base * int(round(ratio * 1000))) // 1000 if token_base else None,
        },
    }


@dataclass
class HermesGpuConfig:
    slot_id: str
    poll_seconds: float
    hermes_home: Path
    profiles: dict[str, dict[str, Any]]
    path: Path
    config_path: Path
    active_window_seconds: float = 900.0
    session_limit: int = 32
    drain_notice_seconds: float = 60.0
    max_start_attempts: int = 3
    retry_backoff_seconds: tuple[float, ...] = (15.0, 60.0)
    default_profile: str = "local"
    swap_wait_seconds: float = 0.0
    lease_wait_seconds: float = 0.0
    sleep_idle_seconds: Optional[float] = None
    hermes_restart_command: tuple[str, ...] = ()
    probed_reasoning_efforts: dict[str, tuple[str, ...]] = field(default_factory=dict, repr=False)

    @property
    def state_path(self) -> Path:
        return self.config_path.parent / "hermes_gpu_state.json"

    def profile_for_model(self, model: Optional[str]) -> Optional[str]:
        resolved = resolve_profile_key(model, self.profiles)
        if resolved:
            return resolved
        return match_loaded_profile(str(model or ""), self.profiles)

    def default_max_tokens(self, model: Optional[str]) -> Optional[int]:
        profile_id = self.profile_for_model(model)
        value = (self.profiles.get(profile_id or "") or {}).get("default_max_tokens")
        try:
            return max(1, int(value)) if value is not None else None
        except (TypeError, ValueError):
            return None

    def trust_tier(self, model: Optional[str]) -> Optional[str]:
        profile_id = self.profile_for_model(model)
        value = str((self.profiles.get(profile_id or "") or {}).get("trust_tier") or "").strip()
        return value or None

    def supported_reasoning_efforts(self, model: Optional[str]) -> Optional[tuple[str, ...]]:
        profile_id = self.profile_for_model(model)
        if not profile_id:
            return None
        profile = self.profiles.get(profile_id) or {}
        raw = profile.get("supported_reasoning_efforts")
        if isinstance(raw, list) and raw:
            valid = tuple(
                str(item).strip().lower()
                for item in raw
                if str(item).strip().lower() in _EFFORT_LADDER
            )
            if valid:
                return valid
        if profile_id in self.probed_reasoning_efforts:
            return self.probed_reasoning_efforts[profile_id]
        template_text = ""
        template_path = str(profile.get("chat_template_path") or "").strip()
        if template_path:
            try:
                template_text = Path(template_path).read_text(encoding="utf-8")
            except OSError:
                template_text = ""
        inferred = extract_template_reasoning_efforts(
            template_text,
            list(profile.get("extra_args") or []),
        )
        if inferred:
            self.probed_reasoning_efforts[profile_id] = inferred
        return inferred

    def clamp_reasoning_effort(self, model: Optional[str], effort: Any) -> Optional[str]:
        if not isinstance(effort, str) or not effort.strip():
            return None
        norm = effort.strip().lower()
        supported = self.supported_reasoning_efforts(model)
        if not supported or norm in supported:
            return None
        if norm == "none":
            return None
        if norm not in _EFFORT_LADDER:
            return supported[-1]
        idx = _EFFORT_LADDER.index(norm)
        lower_or_equal = [item for item in _EFFORT_LADDER[: idx + 1] if item in supported]
        if lower_or_equal:
            return lower_or_equal[-1]
        higher = [item for item in _EFFORT_LADDER[idx + 1 :] if item in supported]
        return higher[0] if higher else None


def default_hermes_home() -> Path:
    override = os.environ.get("HERMES_HOME")
    if override:
        return Path(override)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "hermes"
    return Path.home() / "AppData" / "Local" / "hermes"


def _optional_sleep_idle(raw: Any, active_window_seconds: float) -> Optional[float]:
    """Off unless the value is greater than the Hermes active window."""
    if raw in (None, "", False):
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds <= active_window_seconds:
        return None
    return seconds


def _restart_command(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, dict):
        return ()
    command = raw.get("restart_command")
    if not isinstance(command, list) or not command:
        return ()
    if not all(isinstance(item, str) and item.strip() for item in command):
        return ()
    return tuple(command)


def load_hermes_gpu_config(path: Path, fleet_config_path: str | os.PathLike[str]) -> Optional[HermesGpuConfig]:
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        return None
    home = Path(data["hermes_home"]) if data.get("hermes_home") else default_hermes_home()

    def number(key: str, default: float, minimum: float) -> float:
        try:
            return max(minimum, float(data.get(key, default)))
        except (TypeError, ValueError):
            return default

    def integer(key: str, default: int, minimum: int, maximum: int) -> int:
        try:
            return max(minimum, min(maximum, int(data.get(key, default))))
        except (TypeError, ValueError):
            return default

    raw_backoff = data.get("retry_backoff_seconds", [15, 60])
    try:
        backoff = (
            tuple(max(0.0, float(item)) for item in raw_backoff)
            if isinstance(raw_backoff, list)
            else (15.0, 60.0)
        )
    except (TypeError, ValueError):
        backoff = (15.0, 60.0)
    default_profile = resolve_profile_key(data.get("default_profile") or "local", profiles) or next(iter(profiles))
    active_window = number("active_window_seconds", 900.0, 1.0)
    sleep_idle = _optional_sleep_idle(data.get("sleep_idle_seconds"), active_window)
    restart_command = _restart_command(data.get("hermes_sync"))
    env_wait = os.environ.get(_SWAP_WAIT_ENV)
    if env_wait is None:
        env_wait = os.environ.get(_SWAP_WAIT_LEGACY_ENV)
    raw_wait = env_wait if (env_wait is not None and env_wait.strip() != "") else data.get("swap_wait_seconds", 0.0)
    return HermesGpuConfig(
        slot_id=str(data.get("slot_id") or "slot_chat"),
        poll_seconds=number("poll_seconds", 3.0, 1.0),
        active_window_seconds=active_window,
        sleep_idle_seconds=sleep_idle,
        hermes_restart_command=restart_command,
        session_limit=integer("session_limit", 32, 1, 32),
        drain_notice_seconds=number("drain_notice_seconds", 60.0, 0.0),
        max_start_attempts=integer("max_start_attempts", 3, 1, 3),
        retry_backoff_seconds=backoff,
        default_profile=default_profile,
        swap_wait_seconds=_clamp_swap_wait(raw_wait),
        lease_wait_seconds=_clamp_lease_wait(
            os.environ.get(_LEASE_WAIT_ENV) or data.get("lease_wait_seconds", 0.0)
        ),
        hermes_home=home,
        profiles={
            str(key): normalize_gpu_profile(value)
            for key, value in profiles.items()
            if isinstance(value, dict)
        },
        path=path,
        config_path=Path(fleet_config_path),
    )


def _read_sessions(
    db_path: Path,
    *,
    since: float,
    limit: int,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    if not db_path.is_file():
        return [], None
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return [], "sessions_unavailable"
    try:
        conn.row_factory = sqlite3.Row
        columns = {
            str(row["name"]): str(row["type"] or "").upper()
            for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        timestamp_types = {
            columns.get("last_activity_at", ""),
            columns.get("started_at", ""),
        }
        numeric_schema = bool(timestamp_types) and all(
            any(token in declared for token in ("INT", "REAL", "NUM", "FLOAT", "DOUBLE"))
            for declared in timestamp_types
        )
        source = "source" if "source" in columns else "NULL AS source"
        # ponytail: newest 32 rows; a chat hidden behind 32 newer jobs in
        # 15 minutes loses. Rank in SQL if that happens.
        if numeric_schema:
            rows = conn.execute(
                f"SELECT model, model_config, last_activity_at, started_at, ended_at, archived, {source} "
                "FROM sessions WHERE ended_at IS NULL AND archived=0 "
                "AND COALESCE(last_activity_at, started_at) >= ? "
                "ORDER BY COALESCE(last_activity_at, started_at) DESC LIMIT ?",
                (since, limit),
            ).fetchall()
        else:
            timestamp = "COALESCE(last_activity_at, started_at)"
            epoch = (
                f"CASE WHEN typeof({timestamp}) IN ('integer','real') "
                f"OR (typeof({timestamp})='text' AND instr({timestamp}, '-')=0) "
                f"THEN CAST({timestamp} AS REAL) "
                f"ELSE (julianday({timestamp}) - 2440587.5) * 86400.0 END"
            )
            rows = conn.execute(
                f"SELECT model, model_config, last_activity_at, started_at, ended_at, archived, {source} "
                "FROM sessions WHERE ended_at IS NULL AND archived=0 "
                f"AND {epoch} >= ? ORDER BY {epoch} DESC LIMIT ?",
                (since, limit),
            ).fetchall()
        return [dict(row) for row in rows], None
    except sqlite3.Error:
        return [], "sessions_unavailable"
    finally:
        conn.close()


class SwapFailure(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass
class HermesModelWatcher:
    cfg: HermesGpuConfig
    pin: Optional[PinFn] = None
    manager_factory: Optional[ManagerFactory] = None
    inspect_fn: Optional[InspectFn] = None
    probe_fn: Optional[ProbeFn] = None
    publish_fn: Optional[PublishFn] = None
    clear_fn: Optional[ClearFn] = None
    hermes_sync: Any = None
    sleep_fn: SleepFn = asyncio.sleep
    desired: Optional[str] = None
    loaded: Optional[str] = None
    last_working: Optional[str] = None
    phase: str = "idle"
    error: Optional[str] = None
    failure_code: Optional[str] = None
    warning: Optional[str] = None
    attempt: int = 0
    next_attempt_at: Optional[float] = None
    configured_n_ctx: Optional[int] = None
    effective_n_ctx: Optional[int] = None
    context_source: Optional[str] = None
    load_generation: int = 0
    _task: Optional[asyncio.Task] = field(default=None, init=False, repr=False)
    _phase_started: Optional[float] = field(default=None, init=False, repr=False)
    _base_slot_config: Optional[dict[str, Any]] = field(default=None, init=False, repr=False)
    _last_working_config: Optional[dict[str, Any]] = field(default=None, init=False, repr=False)
    _blocked_target: Optional[str] = field(default=None, init=False, repr=False)
    _override_profile: Optional[str] = field(default=None, init=False, repr=False)
    _release_to_default: bool = field(default=False, init=False, repr=False)
    _profile_source: Optional[bytes] = field(default=None, init=False, repr=False)
    _observed_model: Optional[str] = field(default=None, init=False, repr=False)
    _live_model_id: Optional[str] = field(default=None, init=False, repr=False)
    _operation_started: Optional[float] = field(default=None, init=False, repr=False)
    _published_profile: Optional[str] = field(default=None, init=False, repr=False)
    _published_context: tuple[Optional[int], Optional[str]] = field(
        default=(None, None), init=False, repr=False
    )
    _session_warning: Optional[str] = field(default=None, init=False, repr=False)
    _profile_warning: Optional[str] = field(default=None, init=False, repr=False)
    _state_warning: Optional[str] = field(default=None, init=False, repr=False)
    _waiters: list[asyncio.Event] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        state = _read_state(self.cfg.state_path)
        last = resolve_profile_key(state.get("profile_id"), self.cfg.profiles)
        if last in self.cfg.profiles:
            self.last_working = last
        self.load_generation = _positive_int(state.get("load_generation")) or 0
        try:
            self._profile_source = self.cfg.path.read_bytes()
        except OSError:
            self._profile_source = None

    @property
    def swapping(self) -> bool:
        return self._task is not None and not self._task.done()

    def _notify_waiters(self) -> None:
        for event in list(self._waiters):
            event.set()

    def _set_phase(self, phase: str, *, code: Optional[str] = None, message: Optional[str] = None) -> None:
        if phase != self.phase:
            now = time.monotonic()
            duration_ms = int((now - self._operation_started) * 1000) if self._operation_started else 0
            self._phase_started = time.monotonic()
            logger.info(
                "Hermes GPU phase=%s desired_profile=%s loaded_profile=%s loaded_model=%r "
                "attempt=%s duration_ms=%s result_code=%s",
                phase,
                _log_profile_name(self.desired),
                _log_profile_name(self.loaded),
                self._observed_model if self.loaded else None,
                self.attempt,
                duration_ms,
                code or "none",
            )
        self.phase = phase
        if code is not None:
            self.failure_code = code
        if message is not None:
            self.error = message
        self._notify_waiters()

    def snapshot(self) -> dict[str, Any]:
        retry_after = None
        if self.next_attempt_at is not None:
            retry_after = max(0, int(self.next_attempt_at - time.time() + 0.999))
        return {
            "desired": self.desired,
            "loaded": self.loaded,
            "last_working": self.last_working,
            "swapping": self.swapping,
            "phase": self.phase,
            "duration_ms": int((time.monotonic() - self._phase_started) * 1000) if self._phase_started else 0,
            "attempt": self.attempt,
            "max_attempts": self.cfg.max_start_attempts,
            "next_attempt_at": (
                datetime.fromtimestamp(self.next_attempt_at, timezone.utc).isoformat()
                if self.next_attempt_at is not None
                else None
            ),
            "retry_after_seconds": retry_after,
            "error": self.error,
            "failure_code": self.failure_code,
            "warning": self.warning,
            "slot_id": self.cfg.slot_id,
            "configured_n_ctx": self.configured_n_ctx,
            "effective_n_ctx": self.effective_n_ctx,
            "context_source": self.context_source,
            "load_generation": self.load_generation,
            "override_profile": self._override_profile,
            "supports_vision": profile_bool(self.cfg.profiles.get(self.loaded or ""), "supports_vision"),
        }

    def retry_response(self) -> Optional[tuple[str, int]]:
        coordination = self._manager().slot_operation_snapshot(self.cfg.slot_id)
        if coordination.get("manual_stop"):
            if coordination.get("lease_reason") == STUDIO_LEASE_REASON:
                return "gpu_leased_by_studio", STUDIO_LEASE_RETRY_AFTER
            return "gpu_slot_stopped", 0
        if self.swapping:
            return "gpu_swap_in_progress", max(1, self.snapshot()["retry_after_seconds"] or 5)
        if self.desired and self.desired != self.loaded:
            if self._blocked_target == self.desired:
                return "gpu_swap_failed", 0
            return "gpu_swap_in_progress", max(
                1, self.snapshot()["retry_after_seconds"] or 5
            )
        return None

    async def wait_while_leased(
        self,
        max_wait_seconds: Optional[float] = None,
    ) -> tuple[Optional[tuple[str, int]], int]:
        """Hold a request while Studio borrows the slot; return the moment the lease ends."""
        budget = _clamp_lease_wait(
            self.cfg.lease_wait_seconds if max_wait_seconds is None else max_wait_seconds
        )
        retry = self.retry_response()
        if retry is None or budget <= 0 or retry[0] != "gpu_leased_by_studio":
            return retry, 0
        started = time.monotonic()
        # ponytail: 1s poll; the lease end is a fleet start call, not an event here.
        while retry is not None and retry[0] == "gpu_leased_by_studio":
            if time.monotonic() - started >= budget:
                break
            await asyncio.sleep(_LEASE_POLL_SECONDS)
            retry = self.retry_response()
        return retry, max(1, int((time.monotonic() - started) * 1000))

    async def wait_while_swapping(
        self,
        max_wait_seconds: Optional[float] = None,
    ) -> tuple[Optional[tuple[str, int]], int]:
        """Wait up to the configured budget only for active GPU swaps (never backoff/leases)."""
        if max_wait_seconds is not None:
            budget = _clamp_swap_wait(max_wait_seconds)
        else:
            env_wait = os.environ.get(_SWAP_WAIT_ENV)
            if env_wait is None:
                env_wait = os.environ.get(_SWAP_WAIT_LEGACY_ENV)
            if env_wait is not None and env_wait.strip() != "":
                budget = _clamp_swap_wait(env_wait)
            else:
                budget = _clamp_swap_wait(getattr(self.cfg, "swap_wait_seconds", 0.0))

        retry = self.retry_response()
        if (
            retry is None
            or budget <= 0
            or retry[0] != "gpu_swap_in_progress"
            or self.phase == "backoff"
        ):
            return retry, 0

        started = time.monotonic()
        deadline = started + budget
        waited = False
        while True:
            event = asyncio.Event()
            self._waiters.append(event)
            try:
                retry = self.retry_response()
                if (
                    retry is None
                    or retry[0] != "gpu_swap_in_progress"
                    or self.phase == "backoff"
                ):
                    elapsed = int((time.monotonic() - started) * 1000)
                    if waited and retry is None:
                        elapsed = max(1, elapsed)
                    return retry, max(0, elapsed)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return retry, max(0, int((time.monotonic() - started) * 1000))
                waited = True
                try:
                    await asyncio.wait_for(event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    current = self.retry_response()
                    elapsed = int((time.monotonic() - started) * 1000)
                    if current is None:
                        elapsed = max(1, elapsed)
                    return current, max(0, elapsed)
            finally:
                if event in self._waiters:
                    self._waiters.remove(event)

    def _manager(self):
        if self.manager_factory is not None:
            return self.manager_factory()
        from local_model_router.helpers.llama_cpp_manager import BackendManager

        return BackendManager.get_instance(str(self.cfg.config_path))

    def prepare_manager(self) -> bool:
        """Give explicit fleet starts a complete profile-backed slot config."""
        manager = self._manager()
        if self.cfg.slot_id not in getattr(manager, "_slot_configs", {}):
            return False
        profile = self.last_working or self.cfg.default_profile
        if profile in self.cfg.profiles:
            manager.set_slot_config(
                self.cfg.slot_id,
                self._profile_config(profile),
            )
        return True

    def reset_retry_budget(self) -> None:
        self._blocked_target = None
        self.failure_code = None
        self.error = None
        self.attempt = 0
        self.next_attempt_at = None
        self._manager().set_auto_restart_suppressed(self.cfg.slot_id, False)

    def _sync_warning(self) -> None:
        self.warning = self._state_warning or self._profile_warning or self._session_warning

    def _refresh_profile_config(self) -> bool:
        """Reload a changed profile file between swaps and reset its retry budget."""
        if self.swapping or not self.cfg.path.is_file():
            return False
        try:
            source = self.cfg.path.read_bytes()
        except OSError:
            self._profile_warning = "profile_reload_failed"
            self._sync_warning()
            return False
        if self._profile_source is None:
            self._profile_source = source
            self._profile_warning = None
            self._sync_warning()
            return False
        if source == self._profile_source:
            self._profile_warning = None
            self._sync_warning()
            return False
        previous_profiles = self.cfg.profiles
        try:
            refreshed = load_hermes_gpu_config(self.cfg.path, self.cfg.config_path)
        except (OSError, yaml.YAMLError):
            refreshed = None
        if refreshed is None or refreshed.slot_id != self.cfg.slot_id:
            self._profile_warning = "profile_reload_failed"
            self._sync_warning()
            logger.warning("Hermes GPU profile reload rejected")
            return False
        profile_keys = {
            key for profile in (*previous_profiles.values(), *refreshed.profiles.values()) for key in profile
        } - _ROUTER_ONLY_PROFILE_KEYS
        current = dict(getattr(self._manager(), "_slot_configs", {}).get(self.cfg.slot_id) or {})
        self._base_slot_config = {
            key: value for key, value in current.items() if key not in profile_keys
        }
        for name in (
            "poll_seconds",
            "hermes_home",
            "profiles",
            "active_window_seconds",
            "session_limit",
            "drain_notice_seconds",
            "max_start_attempts",
            "retry_backoff_seconds",
            "default_profile",
        ):
            setattr(self.cfg, name, getattr(refreshed, name))
        self._profile_source = source
        self._profile_warning = None
        self._sync_warning()
        self.reset_retry_budget()
        logger.info("Hermes GPU profiles reloaded result_code=ok")
        return True

    def _slot_port(self) -> int:
        config = getattr(self._manager(), "_slot_configs", {}).get(self.cfg.slot_id) or {}
        return int(config.get("port") or 8080)

    def _profile_config(self, profile_id: str, *, speculative: bool = True) -> dict[str, Any]:
        manager = self._manager()
        if self._base_slot_config is None:
            current = dict(manager._slot_configs[self.cfg.slot_id])
            profile_keys = {key for profile in self.cfg.profiles.values() for key in profile} - _ROUTER_ONLY_PROFILE_KEYS
            self._base_slot_config = {key: value for key, value in current.items() if key not in profile_keys}
        profile = {
            key: value
            for key, value in self.cfg.profiles[profile_id].items()
            if key not in _LAUNCH_EXCLUDED_KEYS
        }
        template = str(self.cfg.profiles[profile_id].get("chat_template_path") or "").strip()
        if not profile.get("model_id") and profile.get("model_path"):
            stem = display_model_stem(str(profile["model_path"]))
            if stem:
                profile["model_id"] = stem
        args = list(profile.get("extra_args") or [])
        if template and "--chat-template-file" not in args:
            args.extend(["--chat-template-file", template])
        profile["extra_args"] = args
        if not speculative:
            profile["extra_args"] = _without_speculative(list(profile.get("extra_args") or []))
        launch = {**self._base_slot_config, **profile, "hermes_gpu_profile": profile_id}
        sleep_idle = self.cfg.sleep_idle_seconds
        if sleep_idle is not None and sleep_idle > self.cfg.active_window_seconds:
            launch["sleep_idle_seconds"] = sleep_idle
            launch["active_window_seconds"] = self.cfg.active_window_seconds
        return launch

    def _validate_profile(self, profile_id: str) -> None:
        profile = self.cfg.profiles[profile_id]
        model_path = Path(str(profile.get("model_path") or ""))
        if not model_path.is_file():
            raise SwapFailure("model_missing", "The selected model file is unavailable")
        template = str(profile.get("chat_template_path") or "").strip()
        args = list(profile.get("extra_args") or [])
        if template and not Path(template).is_file():
            raise SwapFailure("chat_template_missing", "The selected chat template is unavailable")
        if not template and "--chat-template-file" in args:
            index = args.index("--chat-template-file") + 1
            if index >= len(args) or not Path(str(args[index])).is_file():
                raise SwapFailure("chat_template_missing", "The selected chat template is unavailable")

    async def read_loaded(self) -> Optional[str]:
        port = self._slot_port()
        inspected = (
            self.inspect_fn()
            if self.inspect_fn is not None
            else await asyncio.to_thread(_default_inspect)
        )
        process_hint = str(inspected.get(port, ""))
        if not process_hint:
            self._clear_loaded_runtime()
            return None
        probe = self.probe_fn or _default_probe
        result = probe(port)
        if inspect.isawaitable(result):
            result = await result
        if not result.get("healthy"):
            self._clear_loaded_runtime()
            return None
        matched = match_loaded_profile(process_hint, self.cfg.profiles)
        if not matched:
            matched = match_loaded_profile(str(result.get("model") or ""), self.cfg.profiles)
        if not matched:
            self._clear_loaded_runtime()
            return None
        self._observed_model = display_model_stem(process_hint) or None
        raw_live = str(result.get("model") or "").strip()
        self._live_model_id = raw_live or self._observed_model
        profile = self.cfg.profiles[matched]
        inferred_efforts = extract_template_reasoning_efforts(
            str(result.get("chat_template") or ""),
            list(profile.get("extra_args") or []),
        )
        if inferred_efforts:
            self.cfg.probed_reasoning_efforts[matched] = inferred_efforts
        self.configured_n_ctx = _positive_int(profile.get("context_size"))
        self.effective_n_ctx = _positive_int(result.get("effective_n_ctx"))
        self.context_source = str(result.get("context_source") or "") or None
        return matched

    def _read_recent_desired(self) -> Optional[str]:
        rows, error = _read_sessions(
            self.cfg.hermes_home / "state.db",
            since=time.time() - self.cfg.active_window_seconds,
            limit=self.cfg.session_limit,
        )
        self._session_warning = error
        self._sync_warning()
        return resolve_profile_key(pick_session_model(rows), self.cfg.profiles)

    def _default_desired(self) -> Optional[str]:
        config_path = self.cfg.hermes_home / "config.yaml"
        if config_path.is_file():
            try:
                mapped = resolve_profile_key(
                    default_model_from_yaml(config_path.read_text(encoding="utf-8")),
                    self.cfg.profiles,
                )
            except (OSError, yaml.YAMLError):
                mapped = None
            if mapped in self.cfg.profiles:
                return mapped
        return resolve_profile_key(self.cfg.default_profile, self.cfg.profiles)

    def set_override_profile(self, profile_id: Optional[str]) -> None:
        resolved = resolve_profile_key(profile_id, self.cfg.profiles) if profile_id is not None else None
        if profile_id is not None and resolved not in self.cfg.profiles:
            raise ValueError(f"unknown GPU profile: {profile_id}")
        profile_id = resolved
        was_overridden = self._override_profile is not None
        self._override_profile = profile_id
        if was_overridden and profile_id is None:
            self._release_to_default = True
        elif profile_id is not None:
            self._release_to_default = False
        self._blocked_target = None
        self.failure_code = None
        self.error = None

    def read_desired(self) -> Optional[str]:
        if self._override_profile in self.cfg.profiles:
            return self._override_profile
        recent = self._read_recent_desired()
        if recent:
            self._release_to_default = False
            return recent
        if self._release_to_default:
            default_prof = self._default_desired()
            if self.loaded == default_prof:
                self._release_to_default = False
            return default_prof
        return self.loaded or self._default_desired()

    async def refresh_desired(self, *, probe_loaded: bool = False) -> str:
        # An ingress refresh is allowed to update the desired session while a
        # swap is running, but it must not publish a half-finished load. The
        # swap task owns loaded-state verification until it releases the slot.
        self._refresh_profile_config()
        if probe_loaded or (self.loaded is None and not self.swapping):
            previous_model = self._observed_model
            self.loaded = await self.read_loaded()
            if self.loaded:
                self.last_working = self.loaded
                manager = self._manager()
                current = getattr(manager, "_slot_configs", {}).get(self.cfg.slot_id)
                baseline = self._profile_config(self.loaded)
                self._last_working_config = (
                    {**baseline, **dict(current or {})}
                    if (current or {}).get("hermes_gpu_profile") == self.loaded
                    else baseline
                )
                manager.set_slot_config(self.cfg.slot_id, self._last_working_config)
                self._publish_loaded(self.loaded)
                if self._observed_model != previous_model:
                    logger.info(
                        "Hermes GPU verified loaded_profile=%s loaded_model=%r",
                        _log_profile_name(self.loaded),
                        self._observed_model,
                    )
        coordination = self._manager().slot_operation_snapshot(self.cfg.slot_id)
        if coordination.get("manual_stop"):
            self.desired = self.read_desired()
            self.failure_code = None
            self.error = None
            self._set_phase("stopped")
            return "stopped"
        chosen = self.read_desired()
        if chosen != self.desired:
            self.desired = chosen
            self._blocked_target = None
            self.failure_code = None
            self.error = None
            self._manager().set_auto_restart_suppressed(self.cfg.slot_id, False)
        action = decide_swap(self.desired, self.loaded, self.swapping)
        if action == "swap" and self.desired and self._blocked_target != self.desired:
            self._task = asyncio.create_task(self._swap_loop(self.desired))
            self._task.add_done_callback(lambda _t: self._notify_waiters())
        elif action == "swap" and self.desired == self._blocked_target:
            action = "blocked"
        elif action == "idle":
            if self.failure_code == "slot_operation_in_progress":
                self.failure_code = None
                self.error = None
            if not self.failure_code:
                self._set_phase("idle")
        return action

    async def tick(self) -> str:
        return await self.refresh_desired(probe_loaded=not self.swapping)

    async def _swap_loop(self, initial_target: str) -> None:
        manager = self._manager()
        if not manager.begin_slot_operation(self.cfg.slot_id, "draining"):
            self.failure_code = None
            self.error = None
            self._set_phase("busy")
            return
        self._operation_started = time.monotonic()
        original = self.loaded or self.last_working
        current_config = dict(
            getattr(manager, "_slot_configs", {}).get(self.cfg.slot_id) or {}
        )
        original_config = dict(self._last_working_config or {})
        if original:
            original_config = {
                **self._profile_config(original),
                **original_config,
                **(current_config if self.loaded else {}),
            }
        target = initial_target
        original_stopped = False
        self.attempt = 0
        self.next_attempt_at = None
        try:
            self._validate_profile(target)
            self._set_phase("draining")
            await manager.wait_for_slot_idle(
                self.cfg.slot_id,
                notice_seconds=self.cfg.drain_notice_seconds,
                on_wait=lambda: self._set_phase("waiting_for_requests"),
            )
            self._set_phase("stopping")
            owns_process = bool(
                getattr(manager, "owns_slot_process", lambda _name: False)(self.cfg.slot_id)
            )
            if self.loaded is not None and not owns_process:
                raise SwapFailure(
                    "port_in_use",
                    "The model port belongs to another or unverifiable process",
                )
            if owns_process:
                if not await manager._stop_slot_unlocked(self.cfg.slot_id):
                    code = getattr(
                        manager, "last_slot_failure_code", lambda _name: ""
                    )(self.cfg.slot_id)
                    raise SwapFailure(
                        code or "slot_stop_failed",
                        "Imperium could not stop the running model process safely",
                    )
                self.loaded = None
                self._clear_loaded_runtime()
                original_stopped = True
            elif not await _wait_port_free(self._slot_port(), timeout=0.5):
                raise SwapFailure(
                    "port_in_use",
                    "The model port belongs to another or unverifiable process",
                )
            if not await _wait_port_free(self._slot_port()):
                raise SwapFailure("port_in_use", "The model port is still occupied")
            while self.attempt < self.cfg.max_start_attempts:
                if self.desired and self.desired != target:
                    target = self.desired
                    self.attempt = 0
                    self._validate_profile(target)
                self.attempt += 1
                speculative = self.attempt == 1
                target_config = self._profile_config(target, speculative=speculative)
                manager.set_slot_config(self.cfg.slot_id, target_config)
                self.configured_n_ctx = _positive_int(
                    self.cfg.profiles[target].get("context_size")
                )
                manager.set_slot_phase(self.cfg.slot_id, "loading")
                self._set_phase("loading")
                result = await manager._start_slot_unlocked(self.cfg.slot_id)
                failure = _start_failure(result)
                if failure is None:
                    observed = await self.read_loaded()
                    if observed != target:
                        failure = SwapFailure(
                            "model_identity_mismatch",
                            "The loaded model identity did not match the selected profile",
                            retryable=True,
                        )
                if failure is None:
                    self.loaded = target
                    self.last_working = target
                    self._last_working_config = dict(target_config)
                    self._blocked_target = None
                    self.failure_code = None
                    self.error = None
                    self.next_attempt_at = None
                    manager.set_auto_restart_suppressed(self.cfg.slot_id, False)
                    self.load_generation += 1
                    self._write_state(target)
                    self._publish_loaded(target)
                    self._set_phase("idle")
                    logger.info(
                        "Hermes GPU ready desired_profile=%s loaded_profile=%s loaded_model=%r "
                        "attempts=%s effective_n_ctx=%s duration_ms=%s result_code=ok",
                        _log_profile_name(self.desired),
                        _log_profile_name(self.loaded),
                        self._observed_model,
                        self.attempt,
                        self.effective_n_ctx or "unknown",
                        int((time.monotonic() - self._operation_started) * 1000),
                    )
                    return

                self.failure_code = failure.code
                self.error = str(failure)
                if getattr(manager, "owns_slot_process", lambda _name: False)(
                    self.cfg.slot_id
                ):
                    if not await manager._stop_slot_unlocked(self.cfg.slot_id):
                        self.failure_code = getattr(
                            manager, "last_slot_failure_code", lambda _name: ""
                        )(self.cfg.slot_id) or "slot_stop_failed"
                        self.error = "Imperium could not clean up the failed model process"
                        break
                if not await _wait_port_free(self._slot_port()):
                    self.failure_code = "port_in_use"
                    self.error = "The model port stayed occupied after a failed start"
                    break
                if not failure.retryable or failure.code in _NON_RETRYABLE_START_CODES:
                    break
                if self.attempt >= self.cfg.max_start_attempts:
                    break
                delay_index = min(self.attempt - 1, len(self.cfg.retry_backoff_seconds) - 1)
                delay = self.cfg.retry_backoff_seconds[delay_index] if self.cfg.retry_backoff_seconds else 0
                self.next_attempt_at = time.time() + delay
                manager.set_slot_phase(self.cfg.slot_id, "backoff")
                self._set_phase("backoff", code=failure.code, message=str(failure))
                await self.sleep_fn(delay)
                self.next_attempt_at = None

            await self._restore_original(manager, original, original_config)
            self._blocked_target = target
            self._set_phase("failed", code=self.failure_code or "gpu_swap_failed", message=self.error)
        except SwapFailure as exc:
            if original_stopped:
                self.failure_code = exc.code
                self.error = str(exc)
                await self._restore_original(manager, original, original_config)
            self._blocked_target = target
            self._set_phase(
                "failed",
                code=self.failure_code or exc.code,
                message=self.error or str(exc),
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            self.failure_code = "gpu_swap_failed"
            self.error = f"GPU model swap failed ({type(exc).__name__})"
            if original_stopped:
                await self._restore_original(manager, original, original_config)
            self._blocked_target = target
            self._set_phase(
                "failed",
                code=self.failure_code,
                message=self.error,
            )
            logger.error("Hermes GPU swap failed (%s)", type(exc).__name__)
        finally:
            self.next_attempt_at = None
            if self._blocked_target is not None and self.phase == "failed":
                manager.set_auto_restart_suppressed(self.cfg.slot_id, True)
            manager.finish_slot_operation(self.cfg.slot_id)
            self._operation_started = None
            self._notify_waiters()

    async def _restore_original(
        self,
        manager: Any,
        original: Optional[str],
        original_config: dict[str, Any],
    ) -> bool:
        if not original or original not in self.cfg.profiles:
            return False
        self._set_phase("restoring", code=self.failure_code, message=self.error)
        manager.set_slot_phase(self.cfg.slot_id, "restoring")
        try:
            if getattr(manager, "owns_slot_process", lambda _name: False)(self.cfg.slot_id):
                if not await manager._stop_slot_unlocked(self.cfg.slot_id):
                    raise SwapFailure(
                        "restore_failed", "Imperium could not clean up the failed target"
                    )
            if not await _wait_port_free(self._slot_port()):
                raise SwapFailure(
                    "restore_failed", "The model port stayed occupied during recovery"
                )
            restore_config = original_config or self._profile_config(original)
            manager.set_slot_config(self.cfg.slot_id, restore_config)
            restored = await manager._start_slot_unlocked(self.cfg.slot_id)
            if _start_failure(restored) is not None or await self.read_loaded() != original:
                await manager._stop_slot_unlocked(self.cfg.slot_id)
                raise SwapFailure(
                    "restore_failed", "Imperium could not restore the previous model"
                )
            self.loaded = original
            self.last_working = original
            self._last_working_config = dict(restore_config)
            self.load_generation += 1
            self._write_state(original)
            self._publish_loaded(original)
            return True
        except Exception as exc:
            self.loaded = None
            self._clear_loaded_runtime()
            self.failure_code = "restore_failed"
            self.error = "Imperium could not restore the previous model"
            logger.error("Hermes GPU recovery failed (%s)", type(exc).__name__)
            return False

    def _publish_loaded(self, profile_id: str) -> None:
        published_context = (self.effective_n_ctx, self.context_source)
        if self._published_profile == profile_id and self._published_context == published_context:
            return
        model_id = str(
            self.cfg.profiles[profile_id].get("model_id")
            or self._live_model_id
            or self._observed_model
            or profile_id
        )
        if self.pin is not None:
            self.pin(model_id)
        if self.publish_fn is not None:
            self.publish_fn(profile_id, model_id, self.effective_n_ctx)
        self._published_profile = profile_id
        self._published_context = published_context
        if self.hermes_sync is not None:
            try:
                self.hermes_sync.on_pool_size(self.effective_n_ctx)
            except Exception:
                logger.warning("Hermes context sync failed")

    def _clear_loaded_runtime(self) -> None:
        self._observed_model = None
        self._live_model_id = None
        self.configured_n_ctx = None
        self.effective_n_ctx = None
        self.context_source = None
        if self.clear_fn is not None:
            self.clear_fn(self.cfg.slot_id)
        self._published_profile = None
        self._published_context = (None, None)

    def _write_state(self, profile_id: str) -> None:
        payload = {
            "profile_id": profile_id,
            "load_generation": self.load_generation,
        }
        path = self.cfg.state_path
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, path)
            self._state_warning = None
            self._sync_warning()
        except OSError:
            self._state_warning = "state_write_failed"
            self._sync_warning()
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                self._state_warning = "state_write_failed"
                self._sync_warning()

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                await self.stop()
                raise
            except Exception as exc:
                logger.error("Hermes GPU watcher tick failed (%s)", type(exc).__name__)
            await asyncio.sleep(self.cfg.poll_seconds)

    async def stop(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _without_speculative(args: list[Any]) -> list[Any]:
    cleaned: list[Any] = []
    index = 0
    value_flags = {"--spec-type", "--spec-draft-n-max", "--spec-draft-n-min", "--spec-draft-p-min"}
    while index < len(args):
        flag = str(args[index])
        if flag == "--spec-default":
            index += 1
            continue
        if flag in value_flags:
            index += 2
            continue
        cleaned.append(args[index])
        index += 1
    return cleaned


def _start_failure(result: Any) -> Optional[SwapFailure]:
    if not isinstance(result, dict):
        return SwapFailure("start_failed", "The model process returned an invalid result", retryable=True)
    if result.get("running") and result.get("healthy") and not result.get("error"):
        return None
    code = str(result.get("failure_code") or "start_failed")
    return SwapFailure(code, "The selected model did not become healthy", retryable=code not in _NON_RETRYABLE_START_CODES)


def _positive_int(value: Any) -> Optional[int]:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _read_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Accept the pre-0.12 migration shape once, but normalize it immediately in
    # memory. Every successful write uses only the two recovery fields.
    profile_id = str(data.get("profile_id") or data.get("last_working_profile") or "")
    generation = _positive_int(data.get("load_generation"))
    if not profile_id or generation is None:
        return {}
    return {"profile_id": profile_id, "load_generation": generation}


async def _default_probe(port: int) -> dict[str, Any]:
    result: dict[str, Any] = {"healthy": False}
    timeout = aiohttp.ClientTimeout(total=5)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"http://127.0.0.1:{port}/health") as response:
                data = await response.json(content_type=None)
                result["healthy"] = (
                    response.status == 200
                    and isinstance(data, dict)
                    and data.get("status") == "ok"
                )
            if not result["healthy"]:
                return result
            try:
                async with session.get(f"http://127.0.0.1:{port}/props") as response:
                    props = await response.json(content_type=None)
                    props = props if isinstance(props, dict) else {}
                    settings = props.get("default_generation_settings") or {}
                    settings = settings if isinstance(settings, dict) else {}
                    result["effective_n_ctx"] = _positive_int(settings.get("n_ctx"))
                    if result["effective_n_ctx"]:
                        result["context_source"] = "props"
                    result["model"] = props.get("model_alias")
                    if isinstance(props.get("chat_template"), str) and props["chat_template"]:
                        result["chat_template"] = props["chat_template"]
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                pass
            if not result.get("effective_n_ctx") or not result.get("model"):
                try:
                    async with session.get(f"http://127.0.0.1:{port}/v1/models") as response:
                        listing = await response.json(content_type=None)
                        listing = listing if isinstance(listing, dict) else {}
                        row = next((item for item in listing.get("data", []) if isinstance(item, dict)), {})
                        result["model"] = result.get("model") or row.get("id")
                        if not result.get("effective_n_ctx"):
                            result["effective_n_ctx"] = _positive_int((row.get("meta") or {}).get("n_ctx"))
                            if result["effective_n_ctx"]:
                                result["context_source"] = "v1_models"
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    pass
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return result
    return result


async def _wait_port_free(port: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                pass
        except OSError:
            return True
        await asyncio.sleep(0.1)
    return False


def _default_inspect() -> dict[int, str]:
    from local_model_router.service.readiness import inspect_running_llama_models

    return inspect_running_llama_models()
