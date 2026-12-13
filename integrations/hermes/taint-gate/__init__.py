"""taint-gate: per-session write approval for Hermes.

Sessions that touched untrusted content (Moltbook, non-allowlisted sites, web search, the Moltbook
skills or a configured cron job, files from Downloads) get their memory and skill writes staged into Hermes' own
pending store (review with /memory pending, /skills pending). Direct write_file/patch/shell writes
into skills, memory or Hermes control files are blocked in those sessions. Review-only paths also block recognized
direct edits in clean sessions. Native approval settings remain independent.

Hooks: pre_tool_call (taint detection + gating; also fires for the background-review fork, which
shares its parent's session_id, and for tool_call-bridged tools). Command: /taint [status|list|clear].
Fail safe: when taint cannot be determined, the session counts as tainted; when staging fails, the
write is blocked, never let through.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from . import gate
from .store import TaintStore
from .taint import FILE_WRITE_TOOLS, SHELL_TOOLS, SHELL_WRITE_RE, Policy, cron_job_of, detect, write_kind

logger = logging.getLogger(__name__)
PLUGIN = "taint-gate"

_ctx = None
_store: TaintStore | None = None
_seen: dict = {}  # payload key -> pending id (dedupe identical retries)
_lock = threading.Lock()


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path(os.environ.get("LOCALAPPDATA", "~")) / "hermes").expanduser()


def _protected_roots(home: Path) -> list:
    roots = [home / "skills", home / "memories", home / "plugins", home / "plugin-data" / PLUGIN,
             home / "config.yaml", home / "SOUL.md", home / "cron"]
    try:
        from hermes_cli.config import load_config_readonly
        for d in ((load_config_readonly() or {}).get("skills") or {}).get("external_dirs") or []:
            roots.append(Path(str(d)))
    except Exception:
        pass
    return [str(r) for r in roots]


def _policy() -> Policy:
    get = (lambda k, d=None: _ctx.get_config(k, d)) if _ctx is not None else (lambda k, d=None: d)
    return Policy.from_settings(get, _protected_roots(_hermes_home()))


def _get_store() -> TaintStore:
    global _store
    if _store is None:
        home = _hermes_home()
        days = 30
        if _ctx is not None:
            try:
                days = int(_ctx.get_config("retention_days", 30))
            except (TypeError, ValueError):
                pass
        _store = TaintStore(home / "plugin-data" / PLUGIN, home / "state.db", retention_days=days)
    return _store


def on_pre_tool_call(tool_name: str = "", args=None, session_id: str = "", **_):
    args = args if isinstance(args, dict) else {}
    store = None
    try:
        store = _get_store()
        policy = _policy()
        reasons = detect(tool_name, args, policy)
        if reasons:
            if store.taint(session_id, reasons):
                logger.warning("taint-gate: session %s tainted by %s", session_id or "<unknown>", "; ".join(reasons))
        kind = write_kind(tool_name, args, policy)
        if kind is None:
            return None
        if kind == "review":
            return {"action": "block", "message": "Review-only path. Propose the change for operator review. No file was written."}
        reason = store.tainted_by(session_id, policy.untrusted_cron_jobs, cron_job_of)
        if reason is None:
            return None
        if kind in ("memory", "skills"):
            try:
                with _lock:
                    message, pending_id = gate.stage(kind, args, reason, _seen)
            except Exception as exc:
                logger.warning("taint-gate: staging %s failed (%s); write held", kind, type(exc).__name__)
                message, pending_id = gate.held_text(kind, reason), None
            if pending_id:
                store.count(session_id, "staged")
                store.log("staged", session_id, kind=kind, tool=tool_name, pending_id=pending_id, reason=reason)
                logger.warning("taint-gate: %s write staged as %s (session %s: %s)", kind, pending_id, session_id, reason)
            return {"action": "block", "message": message}
        store.count(session_id, "blocked")
        store.log("blocked", session_id, kind=kind, tool=tool_name, reason=reason)
        logger.warning("taint-gate: %s write via %s blocked (session %s: %s)", kind, tool_name, session_id, reason)
        return {"action": "block", "message": gate.held_text(kind, reason)}
    except Exception as exc:  # fail safe: an undecidable persistent write is held
        logger.warning("taint-gate: error (%s) on %s", type(exc).__name__, tool_name)
        if tool_name in ("memory", "skill_manage"):
            return {"action": "block", "message": gate.held_text(tool_name, f"taint-gate error {type(exc).__name__}")}
        if tool_name in FILE_WRITE_TOOLS or (
            tool_name in SHELL_TOOLS and SHELL_WRITE_RE.search(str(args))
        ):
            return {"action": "block", "message": "Write held because the policy could not be checked."}
        return None


def on_taint_command(raw_args: str = "", session_id: str = "", **_) -> str:
    store = _get_store()
    sub = (raw_args or "").strip().split()
    sub = sub[0].lower() if sub else "status"
    if sub == "list":
        rows = store.recent(10)
        if not rows:
            return "taint-gate: no tainted sessions."
        return "taint-gate, recent tainted sessions:\n" + "\n".join(
            f"- {sid}: {', '.join(rec.get('reasons', [])[:3])} (staged {rec.get('staged', 0)}, blocked {rec.get('blocked', 0)})"
            for sid, rec in rows)
    if sub == "clear":
        if not session_id:
            return "taint-gate: no session id here, nothing cleared."
        return ("taint-gate: this session is clean again; native approvals and review-only paths still apply."
                if store.clear(session_id) else "taint-gate: this session was not tainted.")
    reason = store.tainted_by(session_id, _policy().untrusted_cron_jobs, cron_job_of)
    pending = ""
    try:
        from approval import write_approval as wa
        pending = f" Pending: memory {wa.pending_count(wa.MEMORY)}, skills {wa.pending_count(wa.SKILLS)}."
    except Exception:
        pass
    if reason is None:
        return "taint-gate: this session is clean; native approvals and review-only paths still apply." + pending
    rec = store.get(session_id) or {}
    why = ", ".join(rec.get("reasons", [])) or reason
    return (f"taint-gate: this session is TAINTED ({why}). Memory and skill writes are staged for approval."
            f"{pending} /taint clear marks it clean.")


def register(ctx):
    global _ctx
    _ctx = ctx
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_command("taint", handler=on_taint_command,
                         description="Show whether this session touched untrusted content (taint-gate)",
                         args_hint="[status|list|clear]", busy_policy="dispatch")
    logger.info("taint-gate registered")
