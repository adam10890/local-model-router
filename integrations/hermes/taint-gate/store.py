"""Per-session taint state: a small JSON file shared by every Hermes process (gateway, cron, CLI),
plus an append-only JSONL event log. Hermes-free so tests can drive it with a temp directory."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

MAX_REASONS = 10


class TaintStore:
    def __init__(self, state_dir: Path, state_db: Optional[Path] = None, retention_days: int = 30):
        self.dir = Path(state_dir)
        self.path = self.dir / "state.json"
        self.events = self.dir / "events.jsonl"
        self.state_db = Path(state_db) if state_db else None
        self.retention = retention_days * 86400
        self._lock = threading.RLock()
        self._data: dict = {}
        self._sig = None
        self._parent_cache: dict = {}

    # ---- persistence -------------------------------------------------------------------------
    def _load(self) -> None:
        try:
            st = self.path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            self._data, self._sig = {}, None
            return
        if sig == self._sig:
            return
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)  # a corrupt file raises: callers treat that as "unknown" (tainted)
        self._data = data.get("sessions", {}) if isinstance(data, dict) else {}
        self._sig = sig

    def _save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - self.retention
        self._data = {k: v for k, v in self._data.items() if v.get("last", 0) >= cutoff}
        tmp = self.path.with_suffix(f".tmp{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"sessions": self._data}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
        st = self.path.stat()
        self._sig = (st.st_mtime_ns, st.st_size)

    def log(self, event: str, session_id: str, **fields) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, "session": session_id, **fields}
            with open(self.events, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # ---- taint -------------------------------------------------------------------------------
    def taint(self, session_id: str, reasons: list) -> bool:
        """Record reasons; True when this call newly tainted the session."""
        key = session_id or "<unknown>"
        with self._lock:
            self._load()
            now = time.time()
            rec = self._data.get(key)
            new = rec is None
            if new:
                rec = {"since": now, "reasons": [], "staged": 0, "blocked": 0}
            known = rec["reasons"]
            added = [r for r in reasons if r not in known]
            if not new and not added:
                return False
            rec["reasons"] = (known + added)[:MAX_REASONS]
            rec["last"] = now
            self._data[key] = rec
            self._save()
        self.log("taint", key, reasons=added)
        return new

    def count(self, session_id: str, field: str) -> None:
        with self._lock:
            self._load()
            rec = self._data.get(session_id)
            if rec is not None:
                rec[field] = rec.get(field, 0) + 1
                rec["last"] = time.time()
                self._save()

    def clear(self, session_id: str) -> bool:
        with self._lock:
            self._load()
            existed = self._data.pop(session_id, None) is not None
            if existed:
                self._save()
        if existed:
            self.log("clear", session_id)
        return existed

    def get(self, session_id: str) -> Optional[dict]:
        with self._lock:
            self._load()
            return self._data.get(session_id)

    def recent(self, n: int = 10) -> list:
        with self._lock:
            self._load()
            return sorted(self._data.items(), key=lambda kv: kv[1].get("last", 0), reverse=True)[:n]

    def _parent(self, session_id: str) -> Optional[str]:
        """parent_session_id from Hermes' state.db (read-only). Raises on DB trouble."""
        if session_id in self._parent_cache:
            return self._parent_cache[session_id]
        if self.state_db is None or not self.state_db.exists():
            return None
        uri = "file:" + self.state_db.as_posix() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            row = con.execute("select parent_session_id from sessions where id=?", (session_id,)).fetchone()
        finally:
            con.close()
        parent = (row[0] or None) if row else None
        self._parent_cache[session_id] = parent
        return parent

    def tainted_by(self, session_id: str, untrusted_cron_jobs=(), cron_job_of=None) -> Optional[str]:
        """Why this session (or an ancestor: compression child, subagent) is tainted, else None.
        Anything undeterminable answers tainted (fail safe)."""
        if not session_id:
            return "session id unknown"
        try:
            sid, hops = session_id, 0
            while sid and hops < 8:
                rec = self.get(sid)
                if rec is not None:
                    return rec["reasons"][0] if rec.get("reasons") else "tainted"
                job = cron_job_of(sid) if cron_job_of else None
                if job and job in untrusted_cron_jobs:
                    self.taint(sid, [f"cron job {job}"])
                    return f"cron job {job}"
                sid, hops = self._parent(sid), hops + 1
            return None
        except Exception as exc:  # corrupt state, DB locked, ...
            return f"taint state unreadable ({type(exc).__name__})"
