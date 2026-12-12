#!/usr/bin/env python3
"""Hermetic stand-in for the maakav (personal task tracker) CLI.

State lives in <PERSONAL_DASHBOARD_DATA_DIR>/fake_maakav.json. Each call prints exactly one JSON object.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path

# A slow tracker shows whether status reports an ending before maakav has it.
time.sleep(float(os.environ.get("FAKE_MAAKAV_DELAY") or 0))


def load_state(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"commitments": []}


def save_state(path, state):
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def out(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.exit(code)


def parse(argv):
    """Return (command, positionals, options). Options map name -> list of values; a missing value becomes ''."""
    cmd, rest = argv[0], argv[1:]
    pos, opts = [], {}
    it = iter(rest)
    for tok in it:
        if tok.startswith("--"):
            opts.setdefault(tok[2:], []).append(next(it, ""))
        else:
            pos.append(tok)
    return cmd, pos, opts


def one(opts, name):
    return opts[name][-1] if name in opts else None


def main(argv):
    cmd, pos, opts = parse(argv)
    path = Path(os.environ["PERSONAL_DASHBOARD_DATA_DIR"]) / "fake_maakav.json"
    state = load_state(path)
    items = state["commitments"]
    key = one(opts, "idempotency-key")

    if cmd == "add":
        if key:
            for c in items:
                if key in c["idempotency_keys"]:
                    out({"ok": True, "commitment_id": c["commitment_id"], "short_id": c["short_id"]})
        cid = uuid.uuid4().hex
        c = {"commitment_id": cid, "short_id": cid[:6], "title": one(opts, "title"),
             "pnp_session": one(opts, "pnp-session"), "active_agent": one(opts, "active-agent"),
             "agent_status": one(opts, "agent-status"), "status": "open", "completion_evidence": [],
             "idempotency_keys": [key] if key else []}
        items.append(c)
        save_state(path, state)
        out({"ok": True, "commitment_id": cid, "short_id": c["short_id"]})

    if cmd == "update":
        cid = pos[0] if pos else ""
        c = next((x for x in items if cid and x["commitment_id"].startswith(cid)), None)
        if c is None:
            out({"ok": False, "error": "not_found"}, 1)
        for opt, field in (("pnp-session", "pnp_session"), ("active-agent", "active_agent"),
                           ("agent-status", "agent_status"), ("status", "status"), ("reason", "reason")):
            if one(opts, opt) is not None:
                c[field] = one(opts, opt)
        c["completion_evidence"].extend(opts.get("append-evidence", []))
        if key and key not in c["idempotency_keys"]:
            c["idempotency_keys"].append(key)
        save_state(path, state)
        out({"ok": True, "commitment_id": c["commitment_id"], "short_id": c["short_id"]})

    out({"ok": False, "error": "unsupported"}, 2)


if __name__ == "__main__":
    main(sys.argv[1:])
