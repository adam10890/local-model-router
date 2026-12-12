"""Fleet Manager state, agent identity, and admission control.

This module is intentionally Docker-free. It tracks who is using the local
fleet and gates concurrent upstream requests, but container control belongs to
a future host-side worker.
"""
from __future__ import annotations

import asyncio
import configparser
import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from local_model_router.helpers.context_planner import (
    context_status_from_slot,
    effective_ratio_for_role,
    vram_safety_margin_gb,
)

VALID_PRIORITIES = {"low", "normal", "high"}
_PRIORITY_RANK = {"low": 0, "normal": 1, "high": 2}
_STATE_DB_ENV = "A0_FLEET_STATE_DB"
_MAX_QUEUE_ENV = "A0_FLEET_MAX_QUEUE"


@dataclass(frozen=True)
class AgentIdentity:
    agent_id: str = "anonymous"
    agent_type: str = "custom"
    priority: str = "normal"
    parallel_group: str = ""

    def as_dict(self) -> Dict[str, str]:
        return {
            "agent_id": self.agent_id,
            "agent_type": self.agent_type,
            "priority": self.priority,
            "parallel_group": self.parallel_group,
        }


@dataclass(frozen=True)
class Admission:
    queued_ms: int
    queue_depth_at_admit: int
    active_at_admit: int


class QueueFull(Exception):
    def __init__(self, queue_depth: int, max_queue: int) -> None:
        super().__init__("fleet queue is full")
        self.queue_depth = queue_depth
        self.max_queue = max_queue


def _now() -> float:
    return time.time()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _default_db_path() -> str:
    override = os.environ.get("IMPERIUM_HOME", "").strip()
    if override:
        return str(Path(override).expanduser().resolve(strict=False) / "state" / "fleet_state.sqlite3")
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if os.name == "nt" and local:
        return str(Path(local) / "Imperium" / "state" / "fleet_state.sqlite3")
    try:
        return str(Path.home() / ".imperium" / "state" / "fleet_state.sqlite3")
    except (RuntimeError, OSError):
        return str(Path(tempfile.gettempdir()) / "imperium" / "fleet_state.sqlite3")


def _int_from_env(name: str, default: int, minimum: int = 0) -> int:
    try:
        value = int(os.environ.get(name, "").strip())
    except Exception:
        return default
    return max(minimum, value)


def normalize_priority(value: object) -> str:
    priority = str(value or "normal").strip().lower()
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"invalid priority '{priority}'")
    return priority


def identity_from_headers(headers: Any, fallback: Optional[Dict[str, Any]] = None) -> AgentIdentity:
    """Resolve agent identity from HTTP headers, then optional body metadata."""
    fallback = fallback or {}
    routing = fallback.get("routing") if isinstance(fallback.get("routing"), dict) else {}
    metadata = fallback.get("metadata") if isinstance(fallback.get("metadata"), dict) else {}

    def pick(header: str, key: str, default: str) -> str:
        value = headers.get(header) if headers is not None else None
        if value:
            return str(value).strip()
        if key in routing and routing[key]:
            return str(routing[key]).strip()
        if key in fallback and fallback[key]:
            return str(fallback[key]).strip()
        if key in metadata and metadata[key]:
            return str(metadata[key]).strip()
        return default

    agent_id = pick("x-agent-id", "agent_id", "anonymous") or "anonymous"
    agent_type = pick("x-agent-type", "agent_type", "custom") or "custom"
    priority = normalize_priority(pick("x-priority", "priority", "normal"))
    parallel_group = pick("x-parallel-group", "parallel_group", "")
    return AgentIdentity(
        agent_id=agent_id,
        agent_type=agent_type,
        priority=priority,
        parallel_group=parallel_group,
    )


class FleetStore:
    """Small SQLite-backed state store for Fleet Manager telemetry."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.environ.get(_STATE_DB_ENV, "").strip() or _default_db_path()
        self._memory_conn: Optional[sqlite3.Connection] = None
        self._memory_lock = threading.Lock()
        self._write_count = 0
        if self.db_path == ":memory:":
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory_conn.row_factory = sqlite3.Row
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _db(self):
        if self._memory_conn is not None:
            with self._memory_lock, self._memory_conn:
                yield self._memory_conn
            return
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._db() as conn:
            if self._memory_conn is None:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    agent_type TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS requests (
                    request_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    agent_type TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    app_id TEXT,
                    requested_model TEXT,
                    resolved_model TEXT,
                    routing_strategy TEXT,
                    selected_source TEXT,
                    upstream_name TEXT,
                    admission_lane TEXT,
                    status TEXT NOT NULL,
                    slot_id TEXT,
                    model TEXT,
                    queued_ms INTEGER,
                    duration_ms INTEGER,
                    error_code TEXT,
                    fallback_used INTEGER NOT NULL DEFAULT 0,
                    reason_codes_json TEXT NOT NULL DEFAULT '[]',
                    cache_status TEXT,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS queue_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT,
                    agent_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    queue_depth INTEGER NOT NULL,
                    active_count INTEGER NOT NULL,
                    admission_lane TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS model_residency_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._ensure_request_columns(conn)
            self._ensure_queue_event_columns(conn)
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_requests_updated_at
                    ON requests(updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_requests_status
                    ON requests(status);
                CREATE INDEX IF NOT EXISTS idx_queue_events_created_at
                    ON queue_events(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_source_id
                    ON model_residency_snapshots(source, id DESC);
                """
            )

    def prune(
        self,
        *,
        max_requests: int = 10000,
        max_queue_events: int = 20000,
        max_snapshots_per_source: int = 100,
    ) -> None:
        """Keep SQLite tables bounded without dropping newest history per source."""
        with self._db() as conn:
            if max_requests >= 0:
                conn.execute(
                    """
                    DELETE FROM requests
                    WHERE rowid NOT IN (
                        SELECT rowid FROM requests
                        ORDER BY updated_at DESC, rowid DESC
                        LIMIT ?
                    )
                    """,
                    (int(max_requests),),
                )
            if max_queue_events >= 0:
                conn.execute(
                    """
                    DELETE FROM queue_events
                    WHERE id NOT IN (
                        SELECT id FROM queue_events
                        ORDER BY id DESC
                        LIMIT ?
                    )
                    """,
                    (int(max_queue_events),),
                )
            if max_snapshots_per_source >= 0:
                sources = [
                    row["source"]
                    for row in conn.execute(
                        "SELECT DISTINCT source FROM model_residency_snapshots"
                    ).fetchall()
                ]
                for source in sources:
                    conn.execute(
                        """
                        DELETE FROM model_residency_snapshots
                        WHERE source = ?
                          AND id NOT IN (
                              SELECT id FROM model_residency_snapshots
                              WHERE source = ?
                              ORDER BY id DESC
                              LIMIT ?
                          )
                        """,
                        (source, source, int(max_snapshots_per_source)),
                    )

    def _maybe_prune(self) -> None:
        self._write_count += 1
        if self._write_count % 200 != 0:
            return
        try:
            self.prune()
        except Exception:
            return

    def _ensure_request_columns(self, conn: sqlite3.Connection) -> None:
        existing = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(requests)").fetchall()
        }
        columns = {
            "app_id": "TEXT",
            "requested_model": "TEXT",
            "resolved_model": "TEXT",
            "routing_strategy": "TEXT",
            "selected_source": "TEXT",
            "upstream_name": "TEXT",
            "admission_lane": "TEXT",
            "fallback_used": "INTEGER NOT NULL DEFAULT 0",
            "reason_codes_json": "TEXT NOT NULL DEFAULT '[]'",
            "cache_status": "TEXT",
            "prompt_tokens": "INTEGER",
            "completion_tokens": "INTEGER",
        }
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE requests ADD COLUMN {name} {ddl}")

    @staticmethod
    def _ensure_queue_event_columns(conn: sqlite3.Connection) -> None:
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(queue_events)").fetchall()}
        if "admission_lane" not in existing:
            conn.execute("ALTER TABLE queue_events ADD COLUMN admission_lane TEXT")

    def upsert_agent(self, agent: AgentIdentity, metadata: Optional[Dict[str, Any]] = None) -> None:
        metadata_json = _json_dumps(metadata or {})
        now = _now_iso()
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO agents (
                    agent_id, agent_type, priority, metadata_json,
                    first_seen_at, last_seen_at, request_count
                )
                VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(agent_id) DO UPDATE SET
                    agent_type=excluded.agent_type,
                    priority=excluded.priority,
                    metadata_json=excluded.metadata_json,
                    last_seen_at=excluded.last_seen_at
                """,
                (agent.agent_id, agent.agent_type, agent.priority, metadata_json, now, now),
            )

    def register_agent(self, agent: AgentIdentity, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.upsert_agent(agent, metadata=metadata)
        return self.get_agent(agent.agent_id) or agent.as_dict()

    def get_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        return self._agent_row(row) if row else None

    def list_agents(self) -> list[Dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM agents ORDER BY last_seen_at DESC, agent_id ASC").fetchall()
        return [self._agent_row(row) for row in rows]

    def _agent_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except Exception:
            metadata = {}
        return {
            "agent_id": row["agent_id"],
            "agent_type": row["agent_type"],
            "priority": row["priority"],
            "metadata": metadata,
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
            "request_count": row["request_count"],
        }

    def create_request(self, agent: AgentIdentity) -> str:
        request_id = f"req_{uuid.uuid4().hex}"
        now = _now_iso()
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO requests (
                    request_id, agent_id, agent_type, priority, status,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'created', ?, ?)
                """,
                (request_id, agent.agent_id, agent.agent_type, agent.priority, now, now),
            )
            conn.execute(
                """
                INSERT INTO agents (
                    agent_id, agent_type, priority, metadata_json,
                    first_seen_at, last_seen_at, request_count
                )
                VALUES (?, ?, ?, '{}', ?, ?, 1)
                ON CONFLICT(agent_id) DO UPDATE SET
                    agent_type=excluded.agent_type,
                    priority=excluded.priority,
                    last_seen_at=excluded.last_seen_at,
                    request_count=request_count + 1
                """,
                (agent.agent_id, agent.agent_type, agent.priority, now, now),
            )
        self._maybe_prune()
        return request_id

    def open_request_count(self, agent_id: str) -> int:
        """In-flight requests for one ``x-agent-id``. Terminal rows are excluded."""
        with self._db() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM requests
                WHERE agent_id = ?
                  AND status NOT IN ('completed', 'failed', 'rejected')
                """,
                (agent_id,),
            ).fetchone()
        return int(row["n"] if row else 0)

    def list_open_requests(self, limit: int = 32) -> list[Dict[str, Any]]:
        """In-flight rows only. No prompt text is stored on this table."""
        capped = max(1, min(int(limit), 64))
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT agent_id, slot_id, model, admission_lane, status, created_at
                FROM requests
                WHERE status NOT IN ('completed', 'failed', 'rejected')
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (capped,),
            ).fetchall()
        return [dict(row) for row in rows]

    def open_request_count_all(self) -> int:
        """Every in-flight request. Hermes often omits ``x-agent-id``."""
        with self._db() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM requests
                WHERE status NOT IN ('completed', 'failed', 'rejected')
                """
            ).fetchone()
        return int(row["n"] if row else 0)

    def update_request(
        self,
        request_id: str,
        *,
        status: str,
        slot_id: Optional[str] = None,
        model: Optional[str] = None,
        queued_ms: Optional[int] = None,
        duration_ms: Optional[int] = None,
        error_code: Optional[str] = None,
        app_id: Optional[str] = None,
        requested_model: Optional[str] = None,
        resolved_model: Optional[str] = None,
        routing_strategy: Optional[str] = None,
        selected_source: Optional[str] = None,
        upstream_name: Optional[str] = None,
        admission_lane: Optional[str] = None,
        fallback_used: Optional[bool] = None,
        reason_codes: Optional[list[str]] = None,
        cache_status: Optional[str] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
    ) -> None:
        reason_codes_json = _json_dumps(reason_codes) if reason_codes is not None else None
        fallback_int = int(bool(fallback_used)) if fallback_used is not None else None
        with self._db() as conn:
            conn.execute(
                """
                UPDATE requests
                SET status = ?,
                    app_id = COALESCE(?, app_id),
                    requested_model = COALESCE(?, requested_model),
                    resolved_model = COALESCE(?, resolved_model),
                    routing_strategy = COALESCE(?, routing_strategy),
                    selected_source = COALESCE(?, selected_source),
                    upstream_name = COALESCE(?, upstream_name),
                    admission_lane = COALESCE(?, admission_lane),
                    slot_id = COALESCE(?, slot_id),
                    model = COALESCE(?, model),
                    queued_ms = COALESCE(?, queued_ms),
                    duration_ms = COALESCE(?, duration_ms),
                    error_code = COALESCE(?, error_code),
                    fallback_used = COALESCE(?, fallback_used),
                    reason_codes_json = COALESCE(?, reason_codes_json),
                    cache_status = COALESCE(?, cache_status),
                    prompt_tokens = COALESCE(?, prompt_tokens),
                    completion_tokens = COALESCE(?, completion_tokens),
                    updated_at = ?
                WHERE request_id = ?
                """,
                (
                    status,
                    app_id,
                    requested_model,
                    resolved_model,
                    routing_strategy,
                    selected_source,
                    upstream_name,
                    admission_lane,
                    slot_id,
                    model,
                    queued_ms,
                    duration_ms,
                    error_code,
                    fallback_int,
                    reason_codes_json,
                    cache_status,
                    prompt_tokens,
                    completion_tokens,
                    _now_iso(),
                    request_id,
                ),
            )

    def record_queue_event(
        self,
        *,
        request_id: Optional[str],
        agent: AgentIdentity,
        event_type: str,
        queue_depth: int,
        active_count: int,
        admission_lane: Optional[str] = None,
    ) -> None:
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO queue_events (
                    request_id, agent_id, event_type, queue_depth, active_count,
                    admission_lane, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id, agent.agent_id, event_type, queue_depth,
                    active_count, admission_lane, _now_iso(),
                ),
            )
        self._maybe_prune()

    def record_model_snapshot(self, source: str, payload: Any) -> None:
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO model_residency_snapshots (source, payload_json, created_at)
                VALUES (?, ?, ?)
                """,
                (source, _json_dumps(payload), _now_iso()),
            )
        self._maybe_prune()

    def latest_model_snapshot(self, source: str) -> Optional[Dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute(
                """
                SELECT payload_json, created_at
                FROM model_residency_snapshots
                WHERE source = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (source,),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            payload = {}
        return {"source": source, "created_at": row["created_at"], "payload": payload}

    def request_summary(self) -> Dict[str, Any]:
        with self._db() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM requests").fetchone()["n"]
            by_status_rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM requests GROUP BY status ORDER BY status"
            ).fetchall()
            recent_rows = conn.execute(
                """
                SELECT request_id, agent_id, priority, status, slot_id, model,
                       upstream_name, admission_lane, error_code, updated_at
                FROM requests
                ORDER BY updated_at DESC, rowid DESC
                LIMIT 10
                """
            ).fetchall()
        return {
            "total": total,
            "by_status": {row["status"]: row["n"] for row in by_status_rows},
            "recent": [dict(row) for row in recent_rows],
        }

    def routing_analytics(self, limit: int = 50) -> Dict[str, Any]:
        with self._db() as conn:
            recent_rows = conn.execute(
                """
                SELECT request_id, agent_id, agent_type, app_id, priority, status,
                       requested_model, resolved_model, routing_strategy,
                       selected_source, slot_id, model, duration_ms, queued_ms,
                       upstream_name, admission_lane,
                       error_code, fallback_used, cache_status, prompt_tokens,
                       completion_tokens, reason_codes_json, updated_at
                FROM requests
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            by_upstream_rows = conn.execute(
                """
                SELECT COALESCE(upstream_name, 'local') AS upstream, COUNT(*) AS n
                FROM requests
                GROUP BY COALESCE(upstream_name, 'local')
                ORDER BY n DESC, upstream ASC
                """
            ).fetchall()
            by_status_rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM requests GROUP BY status ORDER BY status"
            ).fetchall()
            by_app_rows = conn.execute(
                """
                SELECT COALESCE(app_id, agent_type, 'unknown') AS app_id, COUNT(*) AS n
                FROM requests
                GROUP BY COALESCE(app_id, agent_type, 'unknown')
                ORDER BY n DESC, app_id ASC
                """
            ).fetchall()
            by_model_rows = conn.execute(
                """
                SELECT COALESCE(resolved_model, model, 'unknown') AS model, COUNT(*) AS n
                FROM requests
                GROUP BY COALESCE(resolved_model, model, 'unknown')
                ORDER BY n DESC, model ASC
                """
            ).fetchall()
            fallback_count = conn.execute(
                "SELECT COUNT(*) AS n FROM requests WHERE fallback_used = 1"
            ).fetchone()["n"]
            no_slot_count = conn.execute(
                "SELECT COUNT(*) AS n FROM requests WHERE error_code = 'no_slot_available'"
            ).fetchone()["n"]
            cache_rows = conn.execute(
                """
                SELECT COALESCE(cache_status, 'BYPASS') AS cache_status, COUNT(*) AS n
                FROM requests
                GROUP BY COALESCE(cache_status, 'BYPASS')
                """
            ).fetchall()

        recent: list[Dict[str, Any]] = []
        for row in recent_rows:
            item = dict(row)
            try:
                item["reason_codes"] = json.loads(item.pop("reason_codes_json") or "[]")
            except Exception:
                item["reason_codes"] = []
            item["fallback_used"] = bool(item.get("fallback_used"))
            recent.append(item)

        return {
            "recent": recent,
            "by_status": {row["status"]: row["n"] for row in by_status_rows},
            "by_app": {row["app_id"]: row["n"] for row in by_app_rows},
            "by_model": {row["model"]: row["n"] for row in by_model_rows},
            "by_upstream": {row["upstream"]: row["n"] for row in by_upstream_rows},
            "fallback_count": fallback_count,
            "no_slot_count": no_slot_count,
            "cache": {row["cache_status"]: row["n"] for row in cache_rows},
        }


class FleetQueue:
    """Bounded async admission controller.

    ``max_active`` is an explicit concurrency ceiling. ``None`` means the queue
    does not invent one: live slot capacity sets it. High priority requests
    move ahead of lower priority waiters, but running work is never preempted.
    """

    def __init__(self, max_active: Optional[int] = None, max_queue: Optional[int] = None) -> None:
        self.max_active = max_active
        self.max_queue = max_queue if max_queue is not None else _int_from_env(_MAX_QUEUE_ENV, 32, minimum=0)
        self._active = 0
        self._sequence = 0
        self._waiters: list[tuple[int, int, asyncio.Future[None], float]] = []
        self._lock = asyncio.Lock()

    def snapshot(self) -> Dict[str, Any]:
        return {
            "active": self._active,
            "queued": len(self._waiters),
            "max_active": self.max_active,
            "max_queue": self.max_queue,
        }

    async def acquire(self, priority: str) -> Admission:
        priority = normalize_priority(priority)
        started = _now()
        async with self._lock:
            if self._has_room_locked() and not self._waiters:
                self._active += 1
                return Admission(queued_ms=0, queue_depth_at_admit=0, active_at_admit=self._active)

            if len(self._waiters) >= self.max_queue:
                raise QueueFull(queue_depth=len(self._waiters), max_queue=self.max_queue)

            loop = asyncio.get_running_loop()
            future: asyncio.Future[None] = loop.create_future()
            self._sequence += 1
            rank = _PRIORITY_RANK[priority]
            self._waiters.append((rank, self._sequence, future, started))
            self._waiters.sort(key=lambda item: (-item[0], item[1]))

        try:
            await future
            queued_ms = int((_now() - started) * 1000)
            async with self._lock:
                return Admission(
                    queued_ms=queued_ms,
                    queue_depth_at_admit=len(self._waiters),
                    active_at_admit=self._active,
                )
        except asyncio.CancelledError:
            async with self._lock:
                for index, waiter in enumerate(self._waiters):
                    if waiter[2] is future:
                        self._waiters.pop(index)
                        break
                else:
                    # release() already granted this waiter before cancellation.
                    if not future.cancelled():
                        self._release_locked()
            raise

    def _has_room_locked(self) -> bool:
        return self.max_active is None or self._active < self.max_active

    async def apply_max_active(self, max_active: Optional[int]) -> None:
        """Replace the concurrency ceiling from a live slot reading and wake waiters."""
        async with self._lock:
            self.max_active = None if max_active is None else max(0, int(max_active))
            self._grant_waiters_locked()

    async def release(self) -> None:
        async with self._lock:
            self._release_locked()

    def _release_locked(self) -> None:
        if self._active > 0:
            self._active -= 1
        self._grant_waiters_locked()

    def _grant_waiters_locked(self) -> None:
        while self._waiters and self._has_room_locked():
            _rank, _seq, future, _started = self._waiters.pop(0)
            if future.cancelled():
                continue
            self._active += 1
            future.set_result(None)


class SlotQueues:
    """One local admission queue per slot. The ceiling comes from live capacity."""

    def __init__(self, max_queue: int) -> None:
        self.max_queue = max_queue
        self._queues: Dict[str, FleetQueue] = {}

    def queue_for(self, slot_id: str) -> FleetQueue:
        key = f"local:{slot_id}"
        queue = self._queues.get(key)
        if queue is None:
            queue = FleetQueue(max_active=None, max_queue=self.max_queue)
            self._queues[key] = queue
        return queue

    def items(self) -> list[tuple[str, FleetQueue]]:
        return list(self._queues.items())


class LocalLane:
    """Status aggregate for per-slot local queues. Requests acquire the slot queue."""

    def __init__(self, slots: SlotQueues, max_queue: int) -> None:
        self.slots = slots
        self.max_queue = max_queue

    def snapshot(self) -> Dict[str, Any]:
        active = 0
        queued = 0
        limits: list[Optional[int]] = []
        for _name, queue in self.slots.items():
            snap = queue.snapshot()
            active += int(snap["active"])
            queued += int(snap["queued"])
            limits.append(snap["max_active"])
        if not limits or any(limit is None for limit in limits):
            max_active: Optional[int] = None
        else:
            max_active = sum(int(limit) for limit in limits if limit is not None)
        return {
            "active": active,
            "queued": queued,
            "max_active": max_active,
            "max_queue": self.max_queue,
        }


def fleet_config_from_env() -> Dict[str, Any]:
    return {
        "state_db": os.environ.get(_STATE_DB_ENV, "").strip() or _default_db_path(),
        "max_queue": _int_from_env(_MAX_QUEUE_ENV, 32, minimum=0),
        "local_admission": "per_slot_live_capacity",
        "effective_ctx_ratio": effective_ratio_for_role("chat"),
        "vram_safety_margin_gb": vram_safety_margin_gb(),
        "docker_socket_enabled": False,
    }


def vram_unknown_summary() -> Dict[str, Any]:
    return {
        "total_gb": None,
        "used_gb": None,
        "available_gb": None,
        "source": "not_configured",
    }


def slots_model_snapshot(slots: Iterable[Dict[str, Any]]) -> list[Dict[str, Any]]:
    snapshot = []
    for slot in slots:
        context = context_status_from_slot(slot)
        snapshot.append(
            {
                "slot_id": slot.get("id"),
                "role": slot.get("role"),
                "model_id": slot.get("model_id"),
                "enabled": slot.get("enabled"),
                "base_url": slot.get("base_url"),
                "context": context,
            }
        )
    return snapshot


def _role_from_alias(alias: str, fallback: str = "chat") -> str:
    value = (alias or "").strip().lower()
    if value in {"embedding", "embed"}:
        return "embed"
    if value == "utility":
        return "utility"
    if value == "chat":
        return "chat"
    return fallback or "chat"


def _local_preset_path(raw_path: str) -> Optional[Path]:
    path = (raw_path or "").strip()
    if not path:
        return None
    if path == "/etc/llama/preset.ini":
        return Path(__file__).resolve().parents[1] / "conf" / "models_preset.ini"
    candidate = Path(path)
    return candidate if candidate.is_file() else None


def _context_windows_from_preset(slot: Dict[str, Any]) -> list[Dict[str, Any]]:
    preset_path = _local_preset_path(str(slot.get("router_models_preset") or ""))
    if not preset_path or not preset_path.is_file():
        return []
    parser = configparser.ConfigParser()
    parser.read(preset_path, encoding="utf-8")
    windows: list[Dict[str, Any]] = []
    for section in parser.sections():
        if section == "*":
            continue
        alias = parser.get(section, "alias", fallback=section)
        role = _role_from_alias(alias, str(slot.get("role") or "chat"))
        hard_ctx = parser.getint(
            section,
            "ctx-size",
            fallback=parser.getint(section, "ctx_size", fallback=int(slot.get("context_size") or 0)),
        )
        effective = int(hard_ctx * effective_ratio_for_role(role)) if hard_ctx else None
        windows.append(
            {
                "slot_id": slot.get("id"),
                "alias": alias,
                "role": role,
                "model_id": alias,
                "model_path": parser.get(section, "model", fallback=""),
                "min_ctx": context_status_from_slot({"role": role}).get("min_ctx"),
                "hard_ctx": hard_ctx,
                "effective_ctx": effective,
                "response_reserve": context_status_from_slot({"role": role}).get("response_reserve"),
                "effective_ratio": effective_ratio_for_role(role),
                "occupancy": None,
                "resident": None,
                "planned_vram_gb": None,
            }
        )
    return windows


def context_windows_from_slots(slots: Iterable[Dict[str, Any]]) -> list[Dict[str, Any]]:
    windows: list[Dict[str, Any]] = []
    for slot in slots:
        if slot.get("router_mode"):
            alias_windows = _context_windows_from_preset(slot)
            if alias_windows:
                windows.extend(alias_windows)
                continue
        windows.append(context_status_from_slot(slot))
    return windows
