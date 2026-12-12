#!/usr/bin/env python3
"""Hermetic Pi --mode rpc peer. One JSON object per LF-terminated line."""

import json
import os
import sys

HOLD = "hold" in sys.argv


def _emit(payload):
    os.write(1, (json.dumps(payload) + "\n").encode("utf-8"))


def reply(msg, kind):
    _emit(
        {
            "id": msg.get("id"),
            "type": "response",
            "command": kind,
            "success": True,
            "data": {"disposition": "started" if kind == "prompt" else "queued"},
        }
    )


def note(kind, message):
    path = os.environ.get("FAKE_PI_SEEN")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"kind": kind, "message": message}) + "\n")


while True:
    raw = sys.stdin.buffer.readline()
    if not raw:
        break
    if not raw.strip():
        continue
    msg = json.loads(raw.decode("utf-8"))
    kind = msg.get("type")
    reply(msg, kind)
    note(kind, msg.get("message", ""))
    if kind == "abort" or (kind == "prompt" and not HOLD):
        _emit({"type": "agent_settled"})
        break
