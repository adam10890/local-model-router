"""This repo is public. Tracked files must not carry personal or machine-local data.

Provider secrets (API keys, tokens) are blocked on push by GitHub secret
scanning push protection. These checks cover what push protection does not:
personal identifiers and paths from the operator's machine, and the
.gitignore entries that keep local state out of `git add -A`.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Usernames used as placeholders in docs and tests.
PLACEHOLDER_USERS = {"someone", "user", "username", "public", "default", "you", "name"}

PATTERNS = {
    "windows_user_path": re.compile(r"(?i)(?:\b[A-Z]:|(?<![\w.])(?:/mnt|/cygdrive)?/[A-Z])[\\/]{1,2}Users[\\/]{1,2}([A-Za-z0-9_.-]+)"),
    "personal_email": re.compile(
        r"(?i)\b[\w.+-]+@(?:gmail|googlemail|outlook|hotmail|live|yahoo|icloud|walla|proton|protonmail)\.\w+"
    ),
    "phone_number": re.compile(r"(?<![\w.])(?:\+?972[- ]?5\d|05\d)[- ]?\d{3}[- ]?\d{4}(?!\d)"),
    "whatsapp_id": re.compile(r"\b\d{8,15}@(?:s\.whatsapp\.net|c\.us|g\.us|lid)\b"),
    "lan_address": re.compile(
        r"\b(?:192\.168|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b"
    ),
    "machine_name": re.compile(r"\b(?:DESKTOP|LAPTOP)-[A-Z0-9]{5,}\b"),
}

# Paths that must stay ignored, and the one template that must stay tracked.
MUST_IGNORE = [
    ".env",
    ".env.local",
    "conf/llama_cpp_servers.yaml",
    "conf/router_state.json",
    "conf/hermes_gpu_profiles.yaml",
    "logs/router.log",
    "models/model.gguf",
    "state/usage_ledger.jsonl",
    "key.pem",
    "id_ed25519",
    "credentials.json",
    "node_modules/pkg/index.js",
    ".claude/settings.local.json",
    "output/playwright/shot.png",
]
MUST_TRACK = [".env.example", "conf/llama_cpp_servers.example.yaml"]


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)


@pytest.fixture(scope="module")
def tracked() -> list[str]:
    try:
        listed = _git("ls-files", "-z")
    except OSError:
        pytest.skip("git is not available")
    if listed.returncode != 0:
        pytest.skip("not a git checkout (installed bundle)")
    return [name for name in listed.stdout.decode("utf-8").split("\0") if name]


def _leaks(text: str) -> list[str]:
    found = []
    for name, rx in PATTERNS.items():
        for match in rx.finditer(text):
            if name == "windows_user_path" and match.group(1).lower() in PLACEHOLDER_USERS:
                continue
            found.append(name)
    return found


def test_tracked_files_carry_no_personal_or_machine_data(tracked):
    hits = []
    for name in tracked:
        if name == "tests/test_repo_hygiene.py":
            continue  # its own fake samples below
        try:
            text = (ROOT / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for kind in _leaks(text):
            hits.append(f"{name}: {kind}")
    # Report the file and the kind only, never the matched value.
    assert not hits, "personal or machine-local data in tracked files:\n" + "\n".join(sorted(set(hits)))


def test_gitignore_keeps_local_state_out_and_templates_in(tracked):
    for path in MUST_IGNORE:
        assert _git("check-ignore", "-q", "--no-index", path).returncode == 0, f"not ignored: {path}"
    for path in MUST_TRACK:
        assert path in tracked, f"template missing: {path}"
        assert _git("check-ignore", "-q", "--no-index", path).returncode == 1, f"template ignored: {path}"


def test_patterns_catch_real_values_and_spare_placeholders():
    assert _leaks(r"C:\Users\alice\models") == ["windows_user_path"]
    assert _leaks(r"C:\\Users\\alice\\x") == ["windows_user_path"]
    assert _leaks(r"C:\Users\someone\models") == []
    for path in ("C:/Users/alice/x", "/c/Users/alice/x", "/mnt/c/Users/alice/x", "/cygdrive/c/Users/alice/x"):
        assert _leaks(path) == ["windows_user_path"], path
    assert _leaks("/mnt/c/Users/someone/x") == []
    assert _leaks("mail alice.b@gmail.com now") == ["personal_email"]
    assert _leaks("noreply@example.invalid") == []
    assert _leaks("call 054-123-4567") == ["phone_number"]
    assert _leaks("+972 54 123 4567") == ["phone_number"]
    assert "whatsapp_id" in _leaks("972541234567@s.whatsapp.net")
    assert _leaks("http://192.168.1.20:8080") == ["lan_address"]
    assert _leaks("http://127.0.0.1:8080") == []
    assert _leaks("DESKTOP-AB12CD3") == ["machine_name"]
