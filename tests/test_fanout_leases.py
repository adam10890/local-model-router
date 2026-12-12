"""Fanout leases, Pi RPC control, capacity gate, and honest job census."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "integrations" / "hermes" / "delegated-worker" / "scripts"
FAKE_PNP = (
    ROOT / "integrations" / "hermes" / "delegated-worker" / "tests" / "fake_pnp.py"
)
FAKE_PI = (
    ROOT / "integrations" / "hermes" / "delegated-worker" / "tests" / "fake_pi_rpc.py"
)
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import fanout_lease  # noqa: E402
import pi_rpc  # noqa: E402
import worker_dispatch  # noqa: E402
from local_model_router.helpers.stale_heartbeat import is_stale
from local_model_router.service import swarm_gate


def _pnp(monkeypatch, tmp_path):
    monkeypatch.setenv("PNP_CMD", json.dumps([sys.executable, str(FAKE_PNP)]))
    monkeypatch.setenv("FAKE_PNP_STATE", str(tmp_path / "pnp.json"))
    monkeypatch.setenv("IMPERIUM_REPO", str(ROOT))


def _admit():
    return lambda: worker_dispatch.admitting_snapshot()


def test_lease_refresh_moves_the_heartbeat(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    seen = {}

    def spawn(argv, env, cwd):
        path = Path(cwd) / "lease.json"
        first = json.loads(path.read_text(encoding="utf-8"))["heartbeat_at"]
        time.sleep(0.35)
        second = json.loads(path.read_text(encoding="utf-8"))["heartbeat_at"]
        seen["delta"] = second - first
        seen["attempt"] = json.loads(path.read_text(encoding="utf-8"))["attempt"]
        seen["pid"] = json.loads(path.read_text(encoding="utf-8"))["owner_pid"]
        return 0, "ok"

    worker_dispatch.run_fanout(
        "job",
        ["a"],
        jobs_root=tmp_path / "jobs",
        refresh_s=0.05,
        reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
        release=lambda *_a: None,
        spawn=spawn,
        capacity=_admit(),
    )
    assert seen["delta"] > 0
    assert seen["attempt"] == 1
    assert seen["pid"] == os.getpid()


def test_expired_heartbeat_and_dead_owner_release_the_reservation(tmp_path):
    directory = tmp_path / "fanout" / "job" / "a"
    directory.mkdir(parents=True)
    fanout_lease.write_lease(
        directory / "lease.json",
        group="job",
        member="a",
        owner_pid=4242,
        attempt=2,
        now_s=1_000,
        ttl=120,
    )
    released = []
    found = fanout_lease.recover_stale_leases(
        tmp_path,
        now_s=1_000 + 10,
        release=lambda g, m: released.append((g, m)),
        alive=lambda _pid: False,
    )
    assert released == [("job", "a")]
    assert found == [("job", "a")]
    terminal = json.loads((directory / "terminal.json").read_text(encoding="utf-8"))
    assert terminal["status"] == "dead"
    assert terminal["terminal"] is True
    again = fanout_lease.recover_stale_leases(
        tmp_path,
        now_s=9_000,
        release=lambda g, m: released.append((g, m)),
        alive=lambda _pid: False,
    )
    assert again == []
    assert released == [("job", "a")]

    quiet = tmp_path / "fanout" / "job" / "b"
    quiet.mkdir()
    fanout_lease.write_lease(
        quiet / "lease.json",
        group="job",
        member="b",
        owner_pid=7,
        attempt=1,
        now_s=1_000,
        ttl=120,
    )
    stale = []
    fanout_lease.recover_stale_leases(
        tmp_path,
        now_s=1_000 + 121,
        release=lambda g, m: stale.append((g, m)),
        alive=lambda _pid: True,
    )
    assert ("job", "b") in stale
    body = json.loads((quiet / "terminal.json").read_text(encoding="utf-8"))
    assert body["status"] == "stale"


def test_swarm_sweep_uses_the_same_stale_rule(monkeypatch):
    calls = []
    real = swarm_gate.is_stale

    def wrapped(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(swarm_gate, "is_stale", wrapped)

    async def run():
        clock = {"t": 50.0}
        reg = swarm_gate.SwarmTerminalRegistry(
            swarm_gate.SwarmPolicy(enabled=True, default_ttl_seconds=30),
            lambda: _async_cap(),
            clock=lambda: clock["t"],
        )
        term = await reg.spawn(
            swarm_gate.SwarmTerminalSpec(
                base_url="http://127.0.0.1:9/v1",
                model="local",
            )
        )
        clock["t"] += 31
        assert term.terminal_id in await reg.sweep()

    async def _async_cap():
        return swarm_gate.CapacitySnapshot(available_models=["local"], free_vram_gb=8)

    import asyncio

    asyncio.run(run())
    assert calls
    assert is_stale(0, 121, 120, pid=4, alive=lambda _pid: False) is True
    assert is_stale(0, 10, 120, pid=4, alive=lambda _pid: True) is False


def test_stop_aborts_kills_the_tree_and_releases(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    seen = tmp_path / "seen.jsonl"
    monkeypatch.setenv("FAKE_PI_SEEN", str(seen))
    monkeypatch.setenv(
        "WORKER_PI_PREFIX",
        json.dumps([sys.executable, str(FAKE_PI), "hold"]),
    )
    released = []
    killed = []

    def kill(pid):
        killed.append(int(pid))
        return pi_rpc.kill_process_tree(pid)

    thread = threading.Thread(
        target=lambda: worker_dispatch.run_fanout(
            "job",
            ["a"],
            jobs_root=tmp_path / "jobs",
            refresh_s=0,
            reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
            release=lambda g, m: released.append((g, m)),
            capacity=_admit(),
        )
    )
    thread.start()
    lease = tmp_path / "jobs" / "a" / "lease.json"
    deadline = time.monotonic() + 10
    pid = None
    try:
        while time.monotonic() < deadline and not pid:
            pid = (fanout_lease.read_json(lease) or {}).get("worker_pid")
            time.sleep(0.05)
        assert pid
        result = worker_dispatch.stop_member(
            "job",
            "a",
            jobs_root=tmp_path / "jobs",
            release=lambda g, m: released.append((g, m)),
            kill=kill,
        )
    finally:
        # A failed check must not leave the held worker keeping pytest alive.
        with contextlib.suppress(OSError):
            (tmp_path / "jobs" / "a" / "stop.request").write_text("stop\n")
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert result["status"] == "cancelled"
    assert killed == [pid]
    assert ("job", "a") in released
    terminal = json.loads(
        (tmp_path / "jobs" / "a" / "terminal.json").read_text(encoding="utf-8")
    )
    assert terminal["status"] == "cancelled"
    assert fanout_lease.emit_terminal(tmp_path / "jobs" / "a", "done") is False
    if seen.is_file():
        kinds = [
            json.loads(line)["kind"]
            for line in seen.read_text(encoding="utf-8").splitlines()
        ]
        assert "abort" in kinds or "prompt" in kinds


def test_rpc_steer_and_follow_up_and_which(tmp_path, monkeypatch):
    seen = tmp_path / "seen.jsonl"
    monkeypatch.setenv("FAKE_PI_SEEN", str(seen))
    folder = tmp_path / "worker"
    folder.mkdir()
    (folder / "brief.md").write_text("Say hello\n", encoding="utf-8")
    resolved = {}

    def which(cmd):
        resolved["cmd"] = cmd
        return sys.executable

    monkeypatch.setattr(pi_rpc.shutil, "which", which)
    box = {}

    def run():
        box["result"] = pi_rpc.run_prompt(
            [sys.executable, str(FAKE_PI), "hold"],
            None,
            str(folder),
            "Say hello\n",
            timeout=10,
            control_dir=folder,
        )

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not seen.exists():
        time.sleep(0.05)
    (folder / "steer.json").write_text(
        json.dumps({"message": "turn left"}) + "\n", encoding="utf-8"
    )
    (folder / "follow_up.json").write_text(
        json.dumps({"message": "then stop"}) + "\n", encoding="utf-8"
    )
    while time.monotonic() < deadline:
        text = seen.read_text(encoding="utf-8") if seen.exists() else ""
        if "steer" in text and "follow_up" in text:
            break
        time.sleep(0.05)
    (folder / "stop.request").write_text("stop\n", encoding="utf-8")
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert box["result"][0] == -15
    kinds = [
        json.loads(line)["kind"]
        for line in seen.read_text(encoding="utf-8").splitlines()
    ]
    assert kinds[0] == "prompt"
    assert "steer" in kinds and "follow_up" in kinds and "abort" in kinds
    assert resolved["cmd"] == sys.executable


def test_kill_tree_uses_taskkill_on_windows(monkeypatch):
    monkeypatch.setattr(pi_rpc.os, "name", "nt")
    seen = {}

    def fake_run(argv, **_kwargs):
        seen["argv"] = list(argv)

        class _Done:
            returncode = 0

        return _Done()

    monkeypatch.setattr(pi_rpc.subprocess, "run", fake_run)
    assert pi_rpc.kill_process_tree(42) is True
    assert seen["argv"] == ["taskkill", "/PID", "42", "/T", "/F"]


def test_capacity_fails_fast_and_waits(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    with pytest.raises(worker_dispatch.FanoutError) as asleep:
        worker_dispatch.run_fanout(
            "job",
            ["a"],
            jobs_root=tmp_path / "asleep",
            refresh_s=0,
            reserve=lambda *_a: {"context_budget": 10, "n_eff": 1},
            release=lambda *_a: None,
            spawn=lambda *_a: (0, "ok"),
            capacity=lambda: worker_dispatch.admitting_snapshot(sleeping=True),
            wait_s=30,
        )
    assert asleep.value.code == "capacity_refused"
    assert "asleep" in asleep.value.message

    with pytest.raises(worker_dispatch.FanoutError) as too_many:
        worker_dispatch.run_fanout(
            "job",
            ["a", "b"],
            jobs_root=tmp_path / "wide",
            refresh_s=0,
            reserve=lambda *_a: {"context_budget": 10, "n_eff": 1},
            release=lambda *_a: None,
            spawn=lambda *_a: (0, "ok"),
            capacity=lambda: worker_dispatch.admitting_snapshot(total_slots=1),
            wait_s=30,
        )
    assert "only 1" in too_many.value.message

    clock = {"t": 0.0}
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        if calls["n"] == 1:
            return worker_dispatch.admitting_snapshot(total_slots=1, active=1)
        return worker_dispatch.admitting_snapshot()

    def pause(seconds):
        manifest = json.loads(
            (tmp_path / "wait" / "a" / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["state"] == "waiting"
        clock["t"] += seconds

    result = worker_dispatch.run_fanout(
        "job",
        ["a"],
        jobs_root=tmp_path / "wait",
        refresh_s=0,
        reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
        release=lambda *_a: None,
        spawn=lambda *_a: (0, "ok"),
        capacity=fetch,
        wait_s=5,
        sleep=pause,
        clock=lambda: clock["t"],
    )
    assert result["workers"][0]["status"] == "done"
    assert calls["n"] >= 2


def test_retry_emits_one_terminal_and_cancelled_is_terminal(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    calls = {"n": 0}

    def spawn(_argv, _env, _cwd):
        calls["n"] += 1
        if calls["n"] == 1:
            return 1, "no"
        return 0, "ok"

    result = worker_dispatch.run_fanout(
        "job",
        ["a"],
        jobs_root=tmp_path / "jobs",
        refresh_s=0,
        max_attempts=2,
        reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
        release=lambda *_a: None,
        spawn=spawn,
        capacity=_admit(),
    )
    assert calls["n"] == 2
    assert result["workers"][0]["status"] == "done"
    assert result["workers"][0]["attempt"] == 2
    terminal = json.loads(
        (tmp_path / "jobs" / "a" / "terminal.json").read_text(encoding="utf-8")
    )
    assert terminal["status"] == "done" and terminal["attempt"] == 2
    assert fanout_lease.emit_terminal(tmp_path / "jobs" / "a", "failed") is False

    def cancel_spawn(argv, env, cwd):
        (Path(cwd) / "stop.request").write_text("stop\n", encoding="utf-8")
        return 9, "ignored"

    # The attempt loop checks the stop file before the next spawn. First spawn
    # returns failure, the second attempt sees the stop file.
    cancelled = worker_dispatch.run_fanout(
        "job",
        ["a"],
        jobs_root=tmp_path / "stop",
        refresh_s=0,
        max_attempts=3,
        reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
        release=lambda *_a: None,
        spawn=cancel_spawn,
        capacity=_admit(),
    )
    assert cancelled["workers"][0]["status"] == "cancelled"
    body = json.loads(
        (tmp_path / "stop" / "a" / "terminal.json").read_text(encoding="utf-8")
    )
    assert body["status"] == "cancelled"


def test_unreadable_manifest_is_a_lower_bound_and_dead_is_not_running(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKER_JOBS_DIR", str(tmp_path))
    bad = tmp_path / "broken"
    bad.mkdir()
    (bad / "manifest.json").write_text("{", encoding="utf-8")
    dead = tmp_path / "fanout" / "g" / "a"
    dead.mkdir(parents=True)
    (dead / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "a",
                "member": "a",
                "state": "running",
            }
        ),
        encoding="utf-8",
    )
    fanout_lease.write_lease(
        dead / "lease.json",
        group="g",
        member="a",
        owner_pid=99,
        attempt=1,
        now_s=10,
        ttl=120,
    )
    jobs, census = worker_dispatch.read_jobs(now_s=10_000, alive=lambda _pid: False)
    assert census["unreadable_manifests"] == 1
    assert census["lower_bound"] is True
    assert census["job_count"] == 1
    assert jobs[0]["state"] == "dead"
    assert "result.json" not in os.listdir(dead)


def _fanout(root, spawn, **extra):
    return worker_dispatch.run_fanout(
        "job",
        extra.pop("pages", ["a"]),
        jobs_root=root,
        refresh_s=extra.pop("refresh_s", 0),
        reserve=extra.pop("reserve", lambda *_a: {"context_budget": 1000, "n_eff": 1}),
        release=lambda *_a: None,
        spawn=spawn,
        capacity=_admit(),
        **extra,
    )


def test_pi_answer_is_the_output(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "FAKE_PI_SAY", "Ran the tests.\nBLOCKED: needs the DB password\n"
    )
    code, output = pi_rpc.run_prompt(
        [sys.executable, str(FAKE_PI)], None, str(tmp_path), "go\n", timeout=10
    )
    assert code == 0
    assert output.splitlines() == ["Ran the tests.", "BLOCKED: needs the DB password"]


def test_a_group_name_runs_again_after_its_run_ended(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    root = tmp_path / "jobs"
    assert _fanout(root, lambda *_a: (0, "ok"))["ok"] is True
    (root / "a" / "stop.request").write_text("stop\n", encoding="utf-8")  # an old stop
    worker = _fanout(root, lambda *_a: (1, "boom"))["workers"][0]
    assert (worker["status"], worker["terminal"], worker["pnp_ok"]) == (
        "failed",
        True,
        True,
    )
    ending = json.loads((root / "a" / "terminal.json").read_text(encoding="utf-8"))
    assert ending["status"] == "failed"

    fanout_lease.write_lease(
        root / "a" / "lease.json",
        group="job",
        member="a",
        owner_pid=os.getpid(),
        attempt=1,
        now_s=time.time(),
        ttl=120,
    )
    with pytest.raises(worker_dispatch.FanoutError) as busy:
        _fanout(root, lambda *_a: (0, "ok"))
    assert busy.value.code == "group_busy"


def test_stop_after_the_member_ended_kills_nothing(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    root = tmp_path / "jobs"
    _fanout(root, lambda *_a: (0, "ok"))
    # The finished worker's pid may belong to another process by now.
    fanout_lease.touch_lease(root / "a" / "lease.json", worker_pid=424242)
    killed = []
    receipt = worker_dispatch.stop_member(
        "job", "a", jobs_root=root, release=lambda *_a: None, kill=killed.append
    )
    assert killed == []
    assert (receipt["status"], receipt["terminal"]) == ("done", False)


def test_refresh_does_not_reserve_a_stopped_member_again(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    root = tmp_path / "jobs"
    calls = []

    def reserve(_group, members, _ttl):
        calls.append((time.monotonic(), list(members)))
        return {"context_budget": 1000, "n_eff": 1}

    def spawn(_argv, _env, cwd):
        folder = Path(cwd)
        if folder.name == "a":
            give_up = time.monotonic() + 10  # never hold pytest open
            while (
                not (folder / "stop.request").is_file() and time.monotonic() < give_up
            ):
                time.sleep(0.01)
            return -15, "cancelled"
        time.sleep(1.5)
        return 0, "ok"

    thread = threading.Thread(
        target=lambda: _fanout(
            root, spawn, pages=["a", "b"], refresh_s=0.05, reserve=reserve
        )
    )
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (root / "a" / "lease.json").is_file():
        time.sleep(0.01)
    worker_dispatch.stop_member(
        "job", "a", jobs_root=root, release=lambda *_a: None, kill=lambda _pid: True
    )
    stopped = time.monotonic()
    thread.join(timeout=10)
    later = [members for moment, members in calls if moment > stopped + 0.15]
    assert later and all("a" not in members for members in later)


def test_steer_rejects_names_outside_the_jobs_folder(tmp_path):
    with pytest.raises(worker_dispatch.FanoutError) as bad:
        worker_dispatch.queue_control("..", "x", "steer", "hi", jobs_root=tmp_path)
    assert bad.value.code == "invalid_member"
