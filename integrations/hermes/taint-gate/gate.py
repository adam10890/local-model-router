"""Stage memory / skill writes into Hermes' own pending store (the same records, review commands and
replay path that memory.write_approval / skills.write_approval use), verified against Hermes 1.0.2
(commit 750c82d8c6e): approval/write_approval.py stage_write/current_origin/skill_gist,
tools/memory_tool.py _apply_write_gate/_pin_matched_entries/load_on_disk_store, and
tools/skill_manager_tool.py _apply_skill_write_gate + tools/skill_manager_batch.py batch staging.

Every function returns the text the agent sees instead of the tool result. If staging is not
possible, the write is held (blocked) instead; it is never let through.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

_FLAT_SKILL_KEYS = ("content", "category", "file_path", "file_content", "old_string", "new_string",
                    "replace_all", "absorbed_into")


def _op_line(op: dict) -> str:  # mirrors tools.memory_tool._batch_op_line
    op = op or {}
    act, content, old = op.get("action", "?"), op.get("content") or op.get("new_text") or "", op.get("old_text", "")
    if act == "remove":
        return f"- remove: {old}"
    if act == "patch":
        return f"- patch span '{old}' -> '{content}' (rest of the entry is kept)"
    return f"- {act}: {content}"


def memory_payload(args: dict) -> tuple:
    """(payload, summary) in the exact shape tools.memory_tool._apply_write_gate stages."""
    target = args.get("target") or "memory"
    label = "user profile" if target == "user" else "memory"
    ops = args.get("operations")
    if ops:
        if not isinstance(ops, list):
            raise ValueError("operations must be a list")
        detail = "\n".join(_op_line(op) for op in ops)
        return ({"action": "batch", "target": target, "operations": ops},
                f"apply {len(ops)} op(s) to {label}: {detail[:120]}")
    action = args.get("action")
    content = args.get("content") or args.get("new_text")
    if action not in ("add", "patch", "remove"):
        raise ValueError(f"unsupported memory action {action!r}")
    payload = {"action": action, "target": target, "content": content, "old_text": args.get("old_text")}
    return payload, f"{action} {label}: {(content or args.get('old_text') or '')[:120]}"


def skill_payload(args: dict, skill_gist=None) -> tuple:
    """(payload, gist) in the shape skill_manage stages (flat or batch)."""
    ops = args.get("operations")
    if ops is not None:
        if not isinstance(ops, list) or not ops:
            raise ValueError("operations must be a non-empty list")
        payload: dict[str, Any] = {"action": "batch", "operations": ops}
        if args.get("name"):
            payload["name"] = args["name"]
        names = sorted({str(op.get("name") or args.get("name") or "?") for op in ops if isinstance(op, dict)})
        acts = ", ".join(str(op.get("action")) for op in ops if isinstance(op, dict))
        return payload, f"batch({len(ops)} ops: {acts}) on {', '.join(names)}"
    action, name = str(args.get("action") or ""), str(args.get("name") or "")
    payload = {"action": action, "name": name,
               **{k: args[k] for k in _FLAT_SKILL_KEYS if args.get(k) is not None}}
    if skill_gist is not None:
        gist = skill_gist(action, name, **{k: args.get(k) or "" for k in
                                           ("content", "file_path", "old_string", "new_string")})
    else:
        gist = f"{action} skill '{name}'"
    return payload, gist


def payload_key(subsystem: str, payload: dict) -> str:
    return hashlib.sha256((subsystem + json.dumps(payload, sort_keys=True, default=str)).encode()).hexdigest()[:16]


def stage(kind: str, args: dict, reason: str, seen: dict) -> tuple:
    """Stage via Hermes. Returns (message, pending_id or None). `seen` dedupes identical retries."""
    from approval import write_approval as wa  # Hermes core; ImportError -> caller holds the write
    if kind == "memory":
        payload, summary = memory_payload(args)
        subsystem, review = wa.MEMORY, "/memory pending"
        key = payload_key(subsystem, payload)
        if key in seen and wa.get_pending(subsystem, seen[key]) is not None:
            return _staged_text(subsystem, seen[key], reason, review, repeat=True), seen[key]
        from tools.memory_tool import _pin_matched_entries, load_on_disk_store
        err = _pin_matched_entries(load_on_disk_store(), payload)
        if err is not None:  # old_text matches nothing: the direct write would fail the same way
            return f"Memory write not staged and not saved: {err}", None
    else:
        payload, summary = skill_payload(args, getattr(wa, "skill_gist", None))
        subsystem, review = wa.SKILLS, "/skills pending"
        key = payload_key(subsystem, payload)
        if key in seen and wa.get_pending(subsystem, seen[key]) is not None:
            return _staged_text(subsystem, seen[key], reason, review, repeat=True), seen[key]
    record = wa.stage_write(subsystem, payload, summary=f"[taint-gate] {summary}"[:200], origin=wa.current_origin())
    seen[key] = record["id"]
    return _staged_text(subsystem, record["id"], reason, review), record["id"]


def _staged_text(subsystem: str, pending_id: str, reason: str, review: str, repeat: bool = False) -> str:
    return (f"{'ALREADY STAGED' if repeat else 'STAGED'} for the operator's approval (taint-gate), pending id "
            f"{pending_id}: this session read untrusted content ({reason}), so {subsystem} writes wait for "
            f"review. Nothing was saved yet. Do not retry it or write it another way. In your reply, tell "
            f"the operator in one short line that a {subsystem} change is waiting ({review}, then "
            f"/{subsystem} approve {pending_id}).")


def held_text(kind: str, reason: str) -> str:
    if kind in ("file", "shell"):
        return (f"BLOCKED (taint-gate): this session read untrusted content ({reason}). Direct writes to "
                f"skills, memory or Hermes control files are not allowed here. Use skill_manage or memory "
                f"instead; those are staged for the operator's approval.")
    return (f"BLOCKED (taint-gate): this session read untrusted content ({reason}) and the {kind} write "
            f"could not be staged, so it was not saved. Tell the operator in one line.")
