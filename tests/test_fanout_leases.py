"""Fanout leases, Pi RPC control, capacity gate, and honest job census."""

from __future__ import annotations

import json
import os
import subprocess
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
import handoff_policy as policy  # noqa: E402
import pi_rpc  # noqa: E402
import worker_dispatch  # noqa: E402
from scripts import record_handoff_pair as intake  # noqa: E402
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
    assert ("job", "b") not in stale
    assert not (quiet / "terminal.json").is_file()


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
    while time.monotonic() < deadline:
        if lease.is_file():
            pid = json.loads(lease.read_text(encoding="utf-8")).get("worker_pid")
            if pid:
                break
        time.sleep(0.05)
    assert pid
    result = worker_dispatch.stop_member(
        "job",
        "a",
        jobs_root=tmp_path / "jobs",
        release=lambda g, m: released.append((g, m)),
        kill=kill,
    )
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert result["status"] == "cancelled"
    assert ("job", "a") in released
    assert not pi_rpc.pid_alive(pid) or pid in killed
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
    (folder / "steer.jsonl").write_text(
        json.dumps({"message": "turn left"}) + "\n", encoding="utf-8"
    )
    (folder / "follow_up.jsonl").write_text(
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


def test_detached_runner_finishes_during_pid_check(tmp_path):
    (tmp_path / "manifest.json").write_text(
        json.dumps({"job_id": "test", "state": "running", "runner_pid": 101}),
        encoding="utf-8",
    )

    def finish(pid):
        assert pid == 101
        (tmp_path / "result.json").write_text(
            json.dumps({"status": "done", "maakav_ok": True}), encoding="utf-8"
        )
        return False

    jobs, _ = worker_dispatch.read_jobs(tmp_path, alive=finish)
    assert jobs[0]["state"] == "done"
    assert jobs[0]["maakav_ok"] is True


def test_stop_job_updates_the_tracker(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_JOBS_DIR", str(tmp_path))
    job = tmp_path / "abc"
    job.mkdir()
    (job / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "abc",
                "commitment_id": "c1",
                "pnp_session": "sess",
                "step_id": "s1",
                "executor": "codex",
                "state": "running",
                "attempt": 1,
            }
        ),
        encoding="utf-8",
    )
    calls = []
    monkeypatch.setattr(
        worker_dispatch,
        "maakav",
        lambda args: calls.append(list(args)) or {"ok": True},
    )
    monkeypatch.setattr(worker_dispatch, "emit", lambda obj, code=0: calls.append(obj))
    worker_dispatch.cmd_stop(
        type("A", (), {"job_id": "abc", "group": None, "member": None})()
    )
    assert ["update", "c1", "--agent-status", "cancelled"] == calls[0][:4]


def test_group_reuse_after_stop_and_concurrent_guard(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    root = tmp_path / "jobs"

    def run(group="job"):
        return worker_dispatch.run_fanout(
            group,
            ["a"],
            jobs_root=root,
            refresh_s=0,
            reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
            release=lambda *_a: None,
            spawn=lambda *_a: (0, "ok"),
            capacity=_admit(),
        )

    first = run()
    assert first["workers"][0]["status"] == "done"
    worker_dispatch.stop_member("job", "a", jobs_root=root, release=lambda *_a: None)
    second = run()
    assert second["workers"][0]["status"] == "done"
    assert second["workers"][0]["terminal"] is True

    started = threading.Event()

    def hold(*_args):
        started.set()
        time.sleep(0.4)
        return 0, "ok"

    thread = threading.Thread(
        target=lambda: worker_dispatch.run_fanout(
            "busy",
            ["a"],
            jobs_root=tmp_path / "busy",
            refresh_s=0,
            reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
            release=lambda *_a: None,
            spawn=hold,
            capacity=_admit(),
        )
    )
    thread.start()
    assert started.wait(5)
    with pytest.raises(worker_dispatch.FanoutError) as err:
        worker_dispatch.run_fanout(
            "busy",
            ["a"],
            jobs_root=tmp_path / "busy",
            refresh_s=0,
            reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
            release=lambda *_a: None,
            spawn=lambda *_a: (0, "ok"),
            capacity=_admit(),
        )
    thread.join(5)
    assert err.value.code == "group_busy"


def test_refresh_skips_a_stopped_member_and_a_waiting_stop(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    later = []
    stopped = threading.Event()

    def reserve(_group, members, _ttl):
        if stopped.is_set():
            later.append(list(members))
        return {"context_budget": 1000, "n_eff": 1}

    hold = threading.Event()

    def spawn(*_args):
        hold.wait(3)
        return 0, "ok"

    thread = threading.Thread(
        target=lambda: worker_dispatch.run_fanout(
            "job",
            ["a"],
            jobs_root=tmp_path / "jobs",
            refresh_s=0.05,
            reserve=reserve,
            release=lambda *_a: None,
            spawn=spawn,
            capacity=_admit(),
        )
    )
    thread.start()
    lease = tmp_path / "jobs" / "a" / "lease.json"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not lease.is_file():
        time.sleep(0.02)
    stopped.set()
    worker_dispatch.stop_member(
        "job",
        "a",
        jobs_root=tmp_path / "jobs",
        release=lambda *_a: None,
        kill=lambda _pid: True,
    )
    time.sleep(0.25)
    hold.set()
    thread.join(5)
    assert all("a" not in members for members in later)

    clock = {"t": 0.0}
    reserved = []

    def fetch():
        return (
            worker_dispatch.admitting_snapshot(total_slots=1, active=1)
            if clock["t"] < 0.2
            else worker_dispatch.admitting_snapshot()
        )

    def pause(seconds):
        (tmp_path / "wait" / "a").mkdir(parents=True, exist_ok=True)
        (tmp_path / "wait" / "a" / "stop.request").write_text(
            "stop\n", encoding="utf-8"
        )
        clock["t"] += seconds

    with pytest.raises(worker_dispatch.FanoutError):
        worker_dispatch.run_fanout(
            "job",
            ["a"],
            jobs_root=tmp_path / "wait",
            refresh_s=0,
            reserve=lambda *_a: (
                reserved.append(1) or {"context_budget": 10, "n_eff": 1}
            ),
            release=lambda *_a: None,
            spawn=lambda *_a: (0, "ok"),
            capacity=fetch,
            wait_s=5,
            sleep=pause,
            clock=lambda: clock["t"],
        )
    assert reserved == []


def test_pi_text_and_blocked_detection(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_PI_TEXT", "BLOCKED: need the key")
    code, out = pi_rpc.run_prompt(
        [sys.executable, str(FAKE_PI)],
        os.environ.copy(),
        str(tmp_path),
        "go\n",
        timeout=5,
    )
    assert code == 0
    assert out == "BLOCKED: need the key"
    monkeypatch.setenv("WORKER_PI_PREFIX", json.dumps([sys.executable, str(FAKE_PI)]))
    result = worker_dispatch.run_fanout(
        "job",
        ["a"],
        jobs_root=tmp_path / "jobs",
        refresh_s=0,
        reserve=lambda *_a: {"context_budget": 1000, "n_eff": 1},
        release=lambda *_a: None,
        capacity=_admit(),
    )
    assert result["workers"][0]["status"] == "blocked"
    times = result["timings_ms"]
    assert all(v >= 0 for v in times.values())
    assert sum(v for k, v in times.items() if k != "total") == pytest.approx(times["total"])


def test_lease_helpers_outside_the_repo_and_small_guards(tmp_path, monkeypatch):
    foreign = tmp_path / "outside"
    foreign.mkdir()
    source = (SCRIPTS / "fanout_lease.py").read_text(encoding="utf-8")
    (foreign / "fanout_lease.py").write_text(source, encoding="utf-8")
    script = foreign / "check.py"
    script.write_text(
        "import fanout_lease\n"
        "print(fanout_lease.repo_root())\n"
        "print(fanout_lease._is_stale(0, 10, 120))\n"
        "ok, fail_fast, _message = fanout_lease.assess_capacity(\n"
        "    fanout_lease.admitting_snapshot(), 1)\n"
        "print(ok, fail_fast)\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["IMPERIUM_REPO"] = str(ROOT)
    env["PYTHONPATH"] = str(foreign)
    done = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        cwd=str(foreign),
    )
    assert done.returncode == 0, done.stderr
    printed = done.stdout.splitlines()
    assert printed[0] == str(ROOT)
    assert printed[1] == "False"
    assert printed[2] == "True False"

    code, text = pi_rpc.run_prompt(
        [sys.executable, str(FAKE_PI), "hang"],
        os.environ.copy(),
        str(tmp_path),
        "go\n",
        timeout=30,
    )
    assert code == -1
    assert text == "ok done"

    kept = tmp_path / "stall" / "a"
    kept.mkdir(parents=True)
    fanout_lease.write_lease(
        kept / "lease.json",
        group="stall",
        member="a",
        owner_pid=3,
        attempt=1,
        now_s=1_000,
        ttl=120,
        worker_pid=4,
    )
    fanout_lease.recover_stale_leases(
        kept.parent,
        now_s=1_000,
        release=lambda *_a: None,
        alive=lambda _pid: True,
        interval_s=30,
    )
    moved = []
    fanout_lease.recover_stale_leases(
        kept.parent,
        now_s=6_000,
        release=lambda *args: moved.append(args),
        alive=lambda _pid: True,
        interval_s=30,
    )
    assert moved == []
    assert (
        json.loads((kept / "lease.json").read_text(encoding="utf-8"))["heartbeat_at"]
        > 1_000
    )

    orphans = []
    gone = tmp_path / "gone" / "a"
    gone.mkdir(parents=True)
    fanout_lease.write_lease(
        gone / "lease.json",
        group="gone",
        member="a",
        owner_pid=8,
        attempt=1,
        now_s=1,
        ttl=120,
        worker_pid=99,
    )
    fanout_lease.recover_stale_leases(
        gone.parent,
        now_s=500,
        release=lambda *_a: None,
        alive=lambda _pid: False,
        kill=lambda pid: orphans.append(pid),
    )
    assert orphans == [99]

    path = tmp_path / "note.txt"
    fanout_lease.atomic_write(path, "hello\n")
    assert path.read_text(encoding="utf-8") == "hello\n"
    assert not path.with_name("note.txt.tmp").exists()

    monkeypatch.setattr(pi_rpc.os, "name", "nt")

    def explode(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="tasklist", timeout=10)

    monkeypatch.setattr(pi_rpc.subprocess, "run", explode)
    assert pi_rpc.pid_alive(5) is True

    class _Done:
        def __init__(self, code):
            self.returncode = code
            self.stdout = ""

    monkeypatch.setattr(pi_rpc.subprocess, "run", lambda *_a, **_k: _Done(1))
    assert pi_rpc.kill_process_tree(4) is False
    monkeypatch.setattr(pi_rpc.subprocess, "run", lambda *_a, **_k: _Done(0))
    assert pi_rpc.kill_process_tree(4) is True

    if hasattr(os, "killpg"):
        monkeypatch.setattr(pi_rpc.os, "name", "posix")
        monkeypatch.setattr(
            pi_rpc.os,
            "killpg",
            lambda *_a: (_ for _ in ()).throw(OSError("not a leader")),
        )
        killed = []
        monkeypatch.setattr(pi_rpc.os, "kill", lambda pid, _sig: killed.append(pid))
        assert pi_rpc.kill_process_tree(9) is True
        assert killed == [9]

    member = tmp_path / "m"
    member.mkdir()
    worker_dispatch.queue_control("g", "m", "steer", "one", jobs_root=tmp_path)
    worker_dispatch.queue_control("g", "m", "steer", "two", jobs_root=tmp_path)
    assert pi_rpc._take_message(member / "steer.jsonl") == "one"
    assert pi_rpc._take_message(member / "steer.jsonl") == "two"


def test_settled_worker_exits_after_stdin_closes(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_PI_WAIT_EOF", "1")
    monkeypatch.setenv("FAKE_PI_TEXT", "complete")
    code, text = pi_rpc.run_prompt(
        [sys.executable, str(FAKE_PI)], os.environ.copy(), tmp_path, "work", timeout=10
    )
    assert (code, text) == (0, "complete")


def test_reservation_error_survives_cleanup_before_timings(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    failure = worker_dispatch.FanoutError("reserve_failed", "fixture reservation failed")
    releases = []

    def fail_reserve(*_):
        raise failure

    with pytest.raises(worker_dispatch.FanoutError) as caught:
        worker_dispatch.run_fanout(
            "job", ["page"], jobs_root=tmp_path / "jobs", refresh_s=0,
            reserve=fail_reserve, release=lambda *args: releases.append(args),
            spawn=lambda *_: pytest.fail("unexpected launch"), capacity=_admit(),
        )
    assert caught.value is failure
    assert releases == [("job", "page")]


def test_fanout_elapsed_partitions_wall_time_including_release(tmp_path, monkeypatch):
    _pnp(monkeypatch, tmp_path)
    # Clock calls are deliberately non-uniform. Setup includes the notebook
    # as a nested operation, and worker time overlaps parallel time.
    moments = iter([0, 2, 5, 7, 18, 22, 23, 36, 40, 42, 49])
    monkeypatch.setattr(worker_dispatch.time, "perf_counter_ns", lambda: next(moments) * 10**6)
    result = worker_dispatch.run_fanout(
        "job", ["page"], jobs_root=tmp_path / "jobs", refresh_s=0,
        reserve=lambda *_: {"context_budget": 1000, "n_eff": 1},
        release=lambda *_: None, spawn=lambda *_: (1, "failed"),
        capacity=_admit(),
    )
    assert not result["ok"]
    assert result["timings_ms"] == {
        "admission": 2, "reserve": 3, "notebook": 11, "prepare": 6,
        "parallel": 20, "release": 7, "total": 49,
    }
    assert result["workers"][0]["work_ms"] == 13
    assert result["workers"][0]["record_ms"] == 4


def _pair_sample():
    return dict(solo_ms=100, fanout_ms=70, solo_reply_ms=300, fanout_reply_ms=550,
                at=100, **dict.fromkeys(policy.CHECKS, True))


def test_handoff_policy_live_recomputation_and_expiry(tmp_path):
    cfg = json.loads(policy.POLICY.read_text())
    assert policy.evaluate(tmp_path, cfg, 101)["action"] == "solo"
    for i in range(cfg["minimum_pairs"]):
        intake.record(tmp_path, str(i), _pair_sample())
    with pytest.raises(FileExistsError):
        intake.record(tmp_path, "0", _pair_sample())
    result = policy.evaluate(tmp_path, cfg, 101)
    assert result["action"] == "review_required" and result["median_gain_pct"] == 30
    intake.record(tmp_path, "bad", dict(_pair_sample(), recalled_after=False))
    assert policy.evaluate(tmp_path, cfg, 101)["action"] == "solo"
    assert policy.evaluate(tmp_path, cfg, 101 + cfg["max_age_days"] * 86400)["pairs"] == 0


@pytest.mark.parametrize("changes", [{"fanout_ms": 180}, {"fanout_reply_ms": 4000},
                                     {"overlap_observed": False}, {"answers_verified": False}])
def test_handoff_rejects_slow_or_incorrect(tmp_path, changes):
    cfg = json.loads(policy.POLICY.read_text())
    for i in range(cfg["minimum_pairs"]):
        intake.record(tmp_path, str(i), dict(_pair_sample(), **changes))
    assert policy.evaluate(tmp_path, cfg, 101)["action"] == "solo"


def test_handoff_does_not_accept_prompts_or_fake_times(tmp_path):
    for changes in ({"prompt": "sample"}, {"at": True}, {"fanout_ms": float("nan")},
                    {"solo_ms": -3}, {"answers_verified": 1}):
        with pytest.raises(ValueError):
            intake.record(tmp_path, "x", dict(_pair_sample(), **changes))
    assert not list(tmp_path.iterdir())


def test_advice_checks_pin_capacity_and_model(tmp_path):
    cfg = json.loads(policy.POLICY.read_text())
    work = next(iter(cfg["workloads"]))
    slot = {"model_path": "test", "reachable": True, "n_ctx": 100}
    conn = {"name": "default", "model": "slot_chat"}
    data = {
        "/harnesses": {"harnesses": [{"harness_id": "pi", "connections": [conn]}]},
        "/fleet/capacity": {"slots": {"slot_chat": slot, "utility_cpu": dict(slot)},
                            "context_budget": {"active_reservations": 0}},
        "/health": {"version": "test"},
        "/fleet/triggers": {"fanout_shifts_hermes": False},
    }
    folder = tmp_path / policy.cohort(cfg, "test", ["test", 100, "test", 100], work)
    for i in range(cfg["minimum_pairs"]):
        intake.record(folder, str(i), dict(_pair_sample(), at=time.time()))

    def run(capacity=True):
        return policy.advise(work, tmp_path, data.__getitem__, lambda *_: (capacity,))["action"]

    assert run() == "review_required"
    assert run(False) == "solo"
    slot["model_path"] = "different"
    assert run() == "solo"
    slot["model_path"] = "test"
    conn["model"] = "utility_cpu"
    assert run() == "solo"
    conn["model"] = "slot_chat"
    (folder / "invalid.json").write_text("{")
    assert run() == "solo"


def test_worker_cannot_record_or_authorize_its_own_pairs(tmp_path):
    with pytest.raises(SystemExit) as err:
        worker_dispatch.build_parser().parse_args(["record-pair"])
    assert err.value.code == 2
    assert not hasattr(worker_dispatch, "cmd_record_pair")
    assert not hasattr(policy, "record")
    cfg = json.loads(policy.POLICY.read_text())
    for i in range(cfg["minimum_pairs"]):
        intake.record(tmp_path, str(i), _pair_sample())
    intake.record(tmp_path, "future", dict(_pair_sample(), at=110, recalled_after=False))
    result = policy.evaluate(tmp_path, cfg, 101)
    assert result["pairs"] == cfg["minimum_pairs"]
    assert result["action"] == "review_required"
    assert policy.evaluate(tmp_path, cfg, 111)["action"] == "solo"


def test_intake_rejects_changed_cohort_before_writing(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(worker_dispatch, "_handoff_advice", lambda _: {"cohort": "new"})
    monkeypatch.setattr(worker_dispatch, "jobs_dir", lambda: tmp_path / "jobs")
    with pytest.raises(SystemExit) as err:
        intake.main(["--workload", "extract-short", "--cohort", "old", "--pair-id", "trial"])
    assert err.value.code == 1
    assert json.loads(capsys.readouterr().out)["error"] == "unverified_cohort"
    assert not list(tmp_path.iterdir())
