#!/usr/bin/env python3
"""Hermetic stand-in for the pi, claude and codex CLIs.

Appends argv and stdin (cloud executors only) to FAKE_WORKER_MARKER, prints a line,
and exits with FAKE_WORKER_EXIT (default 0).
"""
import json
import os
import sys

name, rest = sys.argv[1], sys.argv[2:]
stdin_text = sys.stdin.buffer.read().decode("utf-8") if name in ("claude", "codex") else ""
marker = os.environ.get("FAKE_WORKER_MARKER")
if marker:
    with open(marker, "a", encoding="utf-8") as f:
        f.write(json.dumps({"name": name, "argv": rest, "stdin": stdin_text}, ensure_ascii=False) + "\n")
print("ok done")
sys.exit(int(os.environ.get("FAKE_WORKER_EXIT", "0")))
