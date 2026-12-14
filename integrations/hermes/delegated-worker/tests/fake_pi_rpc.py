#!/usr/bin/env python3
"""Hermetic Pi --mode rpc peer. One JSON object per LF-terminated line."""

import json
import os
import sys
import time

HOLD = "hold" in sys.argv
HANG = "hang" in sys.argv
TEXT = os.environ.get("FAKE_PI_TEXT", "ok done")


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
    # Note before replying: the dispatcher may kill this process right after
    # it reads the reply to abort.
    note(kind, msg.get("message", ""))
    reply(msg, kind)
    if kind == "prompt" and HANG:
        _emit(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": TEXT},
            }
        )
        _emit({"type": "agent_settled"})
        time.sleep(30)
        break
    if kind == "abort" or (kind == "prompt" and not HOLD):
        _emit(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": TEXT},
            }
        )
        _emit(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": TEXT}],
                },
            }
        )
        _emit({"type": "agent_settled"})
        if os.environ.get("FAKE_PI_WAIT_EOF"):
            sys.stdin.buffer.read()
        break
