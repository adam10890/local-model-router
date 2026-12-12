"""Hermetic reads of worker_dispatch job files. No fleet and no network."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from local_model_router.service.live_jobs import default_alive, read_live_jobs

_LEAK = "notify-field-must-not-leak"
_BODY = "brief-body-must-not-leak"
_SECRET_TITLE = "hidden-title"


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _alive(pid):
    return int(pid) != 12


def test_missing_root_is_not_an_empty_task_list(tmp_path):
    missing = read_live_jobs(tmp_path / "absent")
    assert missing["status"] == "missing"
    assert missing["groups"] is None
    assert missing["unreadable"] is None
    assert missing["finished_omitted"] is None

    (tmp_path / "file").write_text("nope", encoding="utf-8")
    assert read_live_jobs(tmp_path / "file")["status"] == "unreadable"


def test_main_manifest_lease_and_terminal_shapes(tmp_path):
    started = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    now = started.timestamp() + 90
    root = tmp_path / "jobs"

    launch = root / "job-1"
    _write(
        launch / "manifest.json",
        {
            "job_id": "job-1",
            "executor": "pi",
            "pnp_session": "session-9",
            "created_at": started.isoformat(),
            "notify": _LEAK,
            "argv": ["pi", _BODY],
        },
    )
    (launch / "brief.md").write_text(
        f"# Fix the river crossing\n\n{_BODY}\n",
        encoding="utf-8",
    )

    done = root / "job-done"
    _write(
        done / "manifest.json",
        {"job_id": "job-done", "executor": "pi", "created_at": started.isoformat()},
    )
    _write(done / "result.json", {"status": "done", "tail": _BODY})

    secret = root / "job-secret"
    _write(secret / "manifest.json", {"job_id": "job-secret", "executor": "pi"})
    (secret / "brief.md").write_text(f"# token={_SECRET_TITLE}\n", encoding="utf-8")

    fresh = root / "fanout" / "chapter" / "scene-a"
    _write(
        fresh / "manifest.json",
        {
            "job_id": "chapter-scene-a",
            "group": "chapter",
            "member": "scene-a",
            "executor": "pi",
            "state": "running",
            "attempt": 2,
            "created_at": started.isoformat(),
        },
    )
    _write(
        fresh / "lease.json",
        {
            "group": "chapter",
            "member": "scene-a",
            "owner_pid": 10,
            "heartbeat_at": now - 5,
            "attempt": 2,
            "ttl_seconds": 120,
            "released": False,
        },
    )
    _write(
        fresh / "models.json",
        {
            "providers": {
                "imperium": {
                    "apiKey": "${ROUTER_API_KEY}",
                    "models": [{"id": "local"}],
                    "headers": {"x-agent-id": "pi-scene-a"},
                }
            }
        },
    )
    (fresh / "brief.md").write_text("# Scene A\n", encoding="utf-8")

    stale = root / "fanout" / "chapter" / "scene-b"
    _write(
        stale / "manifest.json",
        {
            "job_id": "chapter-scene-b",
            "group": "chapter",
            "member": "scene-b",
            "executor": "pi",
            "created_at": started.isoformat(),
        },
    )
    _write(
        stale / "lease.json",
        {
            "group": "chapter",
            "member": "scene-b",
            "owner_pid": 11,
            "heartbeat_at": now - 500,
            "attempt": 1,
            "ttl_seconds": 120,
            "released": False,
        },
    )

    dead = root / "fanout" / "chapter" / "scene-c"
    _write(
        dead / "manifest.json",
        {
            "job_id": "chapter-scene-c",
            "group": "chapter",
            "member": "scene-c",
            "executor": "pi",
            "created_at": started.isoformat(),
        },
    )
    _write(
        dead / "lease.json",
        {
            "group": "chapter",
            "member": "scene-c",
            "owner_pid": 12,
            "heartbeat_at": now - 5,
            "attempt": 1,
            "ttl_seconds": 120,
            "released": False,
        },
    )

    cancelled = root / "fanout" / "chapter" / "scene-d"
    _write(
        cancelled / "manifest.json",
        {
            "job_id": "chapter-scene-d",
            "group": "chapter",
            "member": "scene-d",
            "executor": "pi",
            "state": "running",
        },
    )
    _write(
        cancelled / "terminal.json",
        {"status": "cancelled", "attempt": 1, "terminal": True},
    )

    (root / "fanout" / "old" / "page").mkdir(parents=True)
    (root / "fanout" / "old" / "page" / "brief.md").write_text(
        "# Old page\n", encoding="utf-8"
    )
    (root / "broken").mkdir()
    (root / "broken" / "manifest.json").write_text("{", encoding="utf-8")

    body = read_live_jobs(root, now=now, alive=_alive)
    encoded = json.dumps(body)
    assert _LEAK not in encoded
    assert _BODY not in encoded
    assert _SECRET_TITLE not in encoded
    assert "ROUTER_API_KEY" not in encoded
    assert "argv" not in encoded
    assert body["status"] == "ok"
    assert body["lower_bound"] is True
    assert body["unreadable"] == 1
    assert body["untracked_pages"] == 1
    assert body["finished_omitted"] == 2
    assert body["record_format"] == "lease"
    by_id = {item["id"]: item for group in body["groups"] for item in group["members"]}
    assert set(by_id) == {
        "job-1",
        "job-secret",
        "chapter-scene-a",
        "chapter-scene-b",
        "chapter-scene-c",
    }
    assert by_id["job-1"]["title"] == "Fix the river crossing"
    assert by_id["job-1"]["status"] == "running"
    assert by_id["job-1"]["elapsed_s"] == 90.0
    assert by_id["job-1"]["heartbeat_at"] is None
    assert by_id["job-1"]["attempt"] is None
    assert by_id["job-1"]["session"] == "session-9"
    assert by_id["chapter-scene-a"]["status"] == "running"
    assert by_id["chapter-scene-a"]["attempt"] == 2
    assert by_id["chapter-scene-a"]["heartbeat_age_s"] == 5.0
    assert by_id["chapter-scene-a"]["model"] == "local"
    assert by_id["chapter-scene-a"]["agent_id"] == "pi-scene-a"
    assert by_id["chapter-scene-a"]["title"] == "Scene A"
    assert by_id["chapter-scene-b"]["status"] == "stale"
    assert by_id["chapter-scene-c"]["status"] == "dead"
    assert "Old page" not in encoded
    assert "job-done" not in encoded
    assert "scene-d" not in encoded


def test_jobs_root_comes_from_the_worker_env(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    from local_model_router.service.live_jobs import jobs_root

    scripts = Path(__file__).resolve().parents[1] / "integrations" / "hermes"
    sys.path.insert(0, str(scripts / "delegated-worker" / "scripts"))
    import worker_dispatch

    monkeypatch.delenv("WORKER_JOBS_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    # Unset, both sides fall back to the same folder under LOCALAPPDATA.
    assert jobs_root() == worker_dispatch.jobs_dir()
    assert read_live_jobs()["status"] == "missing"
    monkeypatch.setenv("WORKER_JOBS_DIR", str(tmp_path))
    assert read_live_jobs()["status"] == "ok"
    assert read_live_jobs()["groups"] == []


def test_default_alive_checks_this_process():
    assert default_alive(os.getpid()) is True
    assert default_alive(True) is False
    assert default_alive(0) is False
    assert default_alive("nope") is False


def test_ended_folders_are_not_listed_or_capped(tmp_path):
    root = tmp_path / "jobs"
    for index in range(210):  # more ended jobs than the scan cap
        _write(root / f"old-{index:03d}" / "manifest.json", {"job_id": f"old-{index}"})
        _write(root / f"old-{index:03d}" / "result.json", {"status": "done"})
    recovered = root / "fanout" / "g" / "a"
    _write(
        recovered / "manifest.json",
        {"job_id": "g-a", "group": "g", "member": "a", "state": "dead"},
    )
    _write(recovered / "terminal.json", {"status": "dead", "terminal": True})
    launch = root / "zzz-launch"
    _write(
        launch / "manifest.json",
        {"job_id": "zzz-launch", "state": "running", "runner_pid": 12},
    )
    _write(
        launch / "lease.json",
        {"owner_pid": 7, "heartbeat_at": 100.0, "ttl_seconds": 120, "released": True},
    )
    claude = root / "zzz-claude"
    _write(
        claude / "manifest.json",
        {
            "job_id": "zzz-claude",
            "executor": "claude",
            "state": "running",
            "runner_pid": 7,
        },
    )

    body = read_live_jobs(root, now=150.0, alive=_alive)

    states = {
        item["id"]: item["status"]
        for group in body["groups"]
        for item in group["members"]
    }
    # A recovered dead page has a terminal record: it ended, so it is not "now".
    assert states == {"zzz-launch": "dead", "zzz-claude": "running"}
    assert body["finished_omitted"] == 211
    assert body["lower_bound"] is False
