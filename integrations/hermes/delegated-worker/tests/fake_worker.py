#!/usr/bin/env python3
"""Hermetic stand-in for the pi, claude and codex CLIs.

Appends argv and stdin (cloud executors only) to FAKE_WORKER_MARKER, prints a line,
and exits with FAKE_WORKER_EXIT (default 0).
"""

import json
import os
import sys

name, rest = sys.argv[1], sys.argv[2:]
rpc = name == "pi" and "--mode" in rest and rest[rest.index("--mode") + 1] == "rpc"
if rpc:
    raw = sys.stdin.buffer.readline()
    try:
        stdin_text = json.loads(raw.decode("utf-8")).get("message", "")
    except (ValueError, UnicodeError):
        stdin_text = ""
else:
    stdin_text = (
        sys.stdin.buffer.read().decode("utf-8") if name in ("claude", "codex") else ""
    )
marker = os.environ.get("FAKE_WORKER_MARKER")
if marker:
    with open(marker, "a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {"name": name, "argv": rest, "stdin": stdin_text}, ensure_ascii=False
            )
            + "\n"
        )
if rpc:
    ident = None
    try:
        ident = json.loads(raw.decode("utf-8")).get("id")
    except (ValueError, UnicodeError, NameError):
        ident = None
    os.write(
        1,
        (
            json.dumps(
                {
                    "id": ident,
                    "type": "response",
                    "command": "prompt",
                    "success": True,
                    "data": {"disposition": "started"},
                }
            )
            + "\n"
        ).encode("utf-8"),
    )
    # Pi's answer arrives as text deltas.
    say = os.environ.get("FAKE_WORKER_SAY", "ok done")
    os.write(
        1,
        (
            json.dumps(
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": say},
                }
            )
            + "\n"
        ).encode("utf-8"),
    )
    os.write(1, (json.dumps({"type": "agent_settled"}) + "\n").encode("utf-8"))
else:
    print("ok done")
sys.exit(int(os.environ.get("FAKE_WORKER_EXIT", "0")))
