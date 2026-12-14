#!/usr/bin/env python3
"""Hermetic stand-in for the pnp CLI. State lives in the JSON file named by FAKE_PNP_STATE."""
import json
import os
import sys
from pathlib import Path

TERMINAL = ("done", "failed", "skipped")


def load():
    p = Path(os.environ["FAKE_PNP_STATE"])
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"sessions": {}}


def save(state):
    Path(os.environ["FAKE_PNP_STATE"]).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def out(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.exit(code)


def main(argv):
    if argv[:1] == ["--json"]:
        argv = argv[1:]
    if len(argv) < 3 or argv[0] != "session":
        out({"ok": False, "error": "unsupported"}, 2)
    cmd, name, rest = argv[1], argv[2], argv[3:]

    def opt(flag):
        return rest[rest.index(flag) + 1] if flag in rest else None

    state = load()
    sessions = state["sessions"]
    if cmd == "create":
        if name in sessions:
            out({"ok": False, "error": "exists"}, 1)
        sections = {}
        if opt("--template") == "agent-loop":
            sections["notes"] = [{"content": "# Agent loop\nTemplate entry"}]
        sessions[name] = {"sections": sections}
        save(state)
        out({"ok": True, "session": name})
    if name not in sessions:
        out({"ok": False, "error": "not_found"}, 1)
    sections = sessions[name]["sections"]
    if cmd == "status":
        out({"ok": True, "session": name, "status": "open"})
    if cmd == "update":
        section = opt("--section")
        text = sys.stdin.buffer.read().decode("utf-8")
        entries = sections.setdefault(section, [])
        if section == "execution_log":
            entry = json.loads(text)
            prev = [e for e in entries if e.get("step_id") == entry["step_id"]]
            if prev:
                last = prev[-1]["status"]
                if last == entry["status"] and "--force" not in rest:
                    out({"ok": False, "error": "duplicate_step"}, 1)
                if last in TERMINAL and "--force" not in rest:
                    out({"ok": False, "error": "terminal_step_requires_force"}, 1)
            entries.append(entry)
        else:
            entries.append({"content": text.rstrip("\n")})
        save(state)
        out({"ok": True})
    if cmd == "read":
        section = opt("--section")
        data = {k: v for k, v in sections.items() if section is None or k == section}
        out({"ok": True, "data": data})
    out({"ok": False, "error": "unsupported"}, 2)


if __name__ == "__main__":
    main(sys.argv[1:])
