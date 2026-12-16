import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "pr_review_reminder.py"


def _run(payload: str) -> str:
    return subprocess.run(
        [sys.executable, str(HOOK)], input=payload, capture_output=True, text=True, check=True
    ).stdout


def _cmd(command: str, output: str = "") -> str:
    return json.dumps({"tool_input": {"command": command}, "tool_response": {"stdout": output}})


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title x",
        "git push && gh pr create --fill",
        "cd repo; gh pr create",
        "git push; if ($?) { gh pr create --fill }",
        "GH_TOKEN=x gh pr create",
    ],
)
def test_fires_on_pr_create(command):
    assert "pr-review" in json.loads(_run(_cmd(command)))["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "command,output",
    [
        ("gh pr view 81", ""),
        ("git log", "docs: run it\ngh pr create --fill"),
        ("grep -n 'gh pr create' SKILL.md", ""),
        ("echo `gh pr create`", ""),
    ],
)
def test_silent_otherwise(command, output):
    assert _run(_cmd(command, output)) == ""


@pytest.mark.parametrize("payload", ["", "not json", '{"tool_input": {"command": 5}}'])
def test_bad_payload_is_silent(payload):
    assert _run(payload) == ""
