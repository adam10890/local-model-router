from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time

import aiohttp

from local_model_router.helpers.backends.base import SlotStatus
from local_model_router.helpers.backends.subprocess_backend import SubprocessBackend


class _Process:
    pid = 1234

    def __init__(self, exit_code=None):
        self.exit_code = exit_code

    def poll(self):
        return self.exit_code


def test_start_records_process_exit_and_restart(tmp_path, monkeypatch):
    model = tmp_path / "model.gguf"
    model.touch()
    backend = SubprocessBackend({"log_dir": str(tmp_path / "logs")})
    monkeypatch.setattr(backend, "_port_open", lambda *_args: False)
    monkeypatch.setattr(backend, "_process_create_time", lambda _pid: 12.5)
    monkeypatch.setattr(backend, "_process_executable", lambda _pid: "llama-server.exe")
    processes = [_Process(17), _Process()]
    monkeypatch.setattr(backend, "_build_command", lambda _config: ["llama-server"])
    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.subprocess.Popen",
        lambda *_args, **_kwargs: processes.pop(0),
    )

    async def first_fails(_port, _timeout, _proc):
        return False

    monkeypatch.setattr(backend, "_wait_healthy", first_fails)
    config = {"model_path": str(model), "model_id": "local", "port": 8080}

    failed = asyncio.run(backend.start_slot("chat", config))

    assert failed.extra == {"failure_code": "process_exited", "exit_code": 17}
    assert failed.error == "Process exited during startup (exit code 17)"

    async def second_succeeds(_port, _timeout, _proc):
        return True

    monkeypatch.setattr(backend, "_wait_healthy", second_succeeds)
    restarted = asyncio.run(backend.start_slot("chat", config))

    assert restarted.healthy is True
    assert restarted.restart_count == 1


def test_health_recovery_clears_stale_failure(monkeypatch):
    backend = SubprocessBackend({})
    backend._processes["chat"] = _Process()
    backend._started_at["chat"] = time.monotonic() - 2
    backend._slots["chat"] = SlotStatus(
        name="chat",
        port=8080,
        error="Process not running",
        extra={"failure_code": "process_exited", "exit_code": 17},
    )

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def json(self):
            return {"status": "ok"}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def get(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(aiohttp, "ClientSession", Session)

    recovered = asyncio.run(backend.health_check("chat"))

    assert recovered.running is True
    assert recovered.healthy is True
    assert recovered.error is None
    assert recovered.extra == {}
    assert recovered.uptime_s >= 2


def test_build_command_reasoning_preserve_is_explicit(tmp_path):
    model = tmp_path / "model.gguf"
    model.touch()
    backend = SubprocessBackend({})
    base = {
        "model_path": str(model),
        "port": 8080,
        "fit": False,
    }

    preserved = backend._build_command({**base, "reasoning_preserve": True})
    overridden = backend._build_command({
        **base,
        "extra_args": ["--reasoning-preserve"],
    })

    assert "--reasoning-preserve" in preserved
    assert "--no-reasoning-preserve" not in preserved
    assert overridden.count("--reasoning-preserve") == 1
    assert "--no-reasoning-preserve" not in overridden


def test_build_command_includes_mmproj(tmp_path):
    model = tmp_path / "model.gguf"
    mmproj = tmp_path / "mmproj.gguf"
    model.touch()
    mmproj.touch()
    backend = SubprocessBackend({})
    cmd = backend._build_command({
        "model_path": str(model),
        "model_id": "ornith",
        "mmproj_path": str(mmproj),
        "port": 8081,
        "context_size": 2048,
        "batch_size": 64,
        "threads": 2,
        "parallel_slots": 1,
        "gpu_layers": 0,
        "fit": False,
    })
    assert "--mmproj" in cmd
    assert str(mmproj) in cmd


def test_build_command_preserves_supported_flags(tmp_path):
    model = tmp_path / "model.gguf"
    mmproj = tmp_path / "mmproj.gguf"
    model.touch()
    mmproj.touch()
    backend = SubprocessBackend({"server_binary": "llama-server"})

    cmd = backend._build_command({
        "model_path": str(model),
        "model_id": "safe-alias",
        "mmproj_path": str(mmproj),
        "port": 8088,
        "host": "127.0.0.1",
        "context_size": 4096,
        "batch_size": 128,
        "threads": 6,
        "parallel_slots": 2,
        "gpu_layers": 12,
        "flash_attention": True,
        "fit": True,
        "fit_target_mib": 768,
        "embedding_mode": True,
        "reasoning_format": "deepseek",
        "jinja": False,
        "extra_args": ["--no-warmup"],
    })

    expected_pairs = {
        "-m": str(model), "--alias": "safe-alias", "--host": "127.0.0.1",
        "--port": "8088", "-c": "4096", "-b": "128", "-t": "6",
        "-np": "2", "-ngl": "12", "--flash-attn": "on",
        "--fit-target": "768", "--reasoning-format": "deepseek",
        "--mmproj": str(mmproj),
    }
    for flag, value in expected_pairs.items():
        assert cmd[cmd.index(flag) + 1] == value
    for flag in ("--fit", "--embedding", "--no-jinja", "--no-warmup", "--no-reasoning-preserve"):
        assert flag in cmd


def test_start_rejects_unsafe_slot_name_without_writing_logs(tmp_path):
    model = tmp_path / "model.gguf"
    model.touch()
    log_dir = tmp_path / "logs"
    backend = SubprocessBackend({"log_dir": str(log_dir)})

    status = asyncio.run(backend.start_slot("../outside", {"model_path": str(model)}))

    assert status.extra["failure_code"] == "invalid_slot_name"
    assert not log_dir.exists()


def test_start_failure_and_missing_model_do_not_expose_paths(tmp_path, monkeypatch):
    backend = SubprocessBackend({"log_dir": str(tmp_path / "logs")})
    missing = asyncio.run(backend.start_slot("chat", {"model_path": str(tmp_path / "secret.gguf")}))
    assert missing.error == "Model file not found"
    assert str(tmp_path) not in missing.error

    model = tmp_path / "model.gguf"
    model.touch()
    monkeypatch.setattr(backend, "_port_open", lambda *_args: False)
    monkeypatch.setattr(backend, "_build_command", lambda _config: ["llama-server"])
    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.subprocess.Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(str(tmp_path / "secret"))),
    )
    failed = asyncio.run(backend.start_slot("chat", {"model_path": str(model)}))

    assert failed.error == "Could not start local model process"
    assert failed.extra == {"failure_code": "start_failed", "exception_type": "OSError"}
    assert str(tmp_path) not in failed.error


def test_start_timeout_tracks_process_and_closes_parent_log_handle(tmp_path, monkeypatch):
    model = tmp_path / "model.gguf"
    model.touch()
    backend = SubprocessBackend({"log_dir": str(tmp_path / "logs"), "startup_timeout": 0})
    process = _Process()
    captured = {}
    monkeypatch.setattr(backend, "_build_command", lambda _config: ["llama-server"])
    monkeypatch.setattr(backend, "_process_create_time", lambda _pid: 12.5)
    monkeypatch.setattr(backend, "_process_executable", lambda _pid: "llama-server.exe")
    monkeypatch.setattr(backend, "_port_open", lambda *_args: False)

    def popen(*_args, **kwargs):
        captured["stdout"] = kwargs["stdout"]
        return process

    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.subprocess.Popen", popen
    )

    status = asyncio.run(backend.start_slot("chat", {"model_path": str(model), "port": 8080}))

    assert status.running is True
    assert status.healthy is False
    assert status.extra["failure_code"] == "health_timeout"
    assert backend._process_identities == {"chat": 12.5}
    assert captured["stdout"].closed is True


def test_wsl_start_tracks_foreground_process_without_shell_backgrounding(tmp_path, monkeypatch):
    model = tmp_path / "model with space.gguf"
    model.touch()
    backend = SubprocessBackend({"log_dir": str(tmp_path / "logs"), "use_wsl": True})
    captured = {}
    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.sys.platform", "win32"
    )
    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.subprocess.CREATE_NEW_PROCESS_GROUP",
        0,
        raising=False,
    )
    monkeypatch.setattr(
        backend,
        "_convert_wsl_path",
        lambda _path: "/mnt/c/models/model with space.gguf",
    )
    monkeypatch.setattr(backend, "_wait_healthy", lambda *_args: _async_value(True))
    monkeypatch.setattr(backend, "_process_create_time", lambda _pid: 1.0)
    monkeypatch.setattr(backend, "_process_executable", lambda _pid: "llama-server.exe")
    monkeypatch.setattr(backend, "_port_open", lambda *_args: False)

    def popen(cmd, **_kwargs):
        captured["cmd"] = cmd
        return _Process()

    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.subprocess.Popen", popen
    )

    status = asyncio.run(backend.start_slot("chat", {"model_path": str(model)}))

    assert status.healthy is True
    assert captured["cmd"][:3] == ["wsl", "bash", "-lc"]
    assert "nohup" not in captured["cmd"][3]
    assert "&" not in captured["cmd"][3]
    assert "'/mnt/" in captured["cmd"][3]


def test_wsl_path_conversion_is_platform_independent():
    backend = SubprocessBackend({"use_wsl": True})

    assert backend._convert_wsl_path(r"C:\models\model.gguf") == "/mnt/c/models/model.gguf"


async def _async_value(value):
    return value


def test_stop_refuses_recycled_pid_and_keeps_tracking(monkeypatch):
    class Process(_Process):
        def send_signal(self, _signal):
            raise AssertionError("recycled process must not be signalled")

    backend = SubprocessBackend({})
    backend._processes["chat"] = Process()
    backend._slots["chat"] = SlotStatus(name="chat", pid=1234)
    backend._process_identities["chat"] = 1.0
    monkeypatch.setattr(backend, "_process_create_time", lambda _pid: 2.0)

    assert asyncio.run(backend.stop_slot("chat")) is False
    assert "chat" in backend._processes
    assert backend._slots["chat"].extra["failure_code"] == "process_identity_changed"


def test_stop_kills_after_timeout_and_cleanup_removes_only_tracked_processes(monkeypatch):
    class Process(_Process):
        def __init__(self):
            super().__init__()
            self.terminated = 0
            self.killed = 0

        def terminate(self):
            self.terminated += 1

        def wait(self, timeout):
            if not self.killed:
                raise subprocess.TimeoutExpired("llama-server", timeout)

        def kill(self):
            self.killed += 1

    process = Process()
    backend = SubprocessBackend({})
    backend._processes["chat"] = process
    backend._slots["chat"] = SlotStatus(name="chat")
    backend._process_identities["chat"] = 1.0
    backend._process_executables["chat"] = "llama-server.exe"
    monkeypatch.setattr(backend, "_process_create_time", lambda _pid: 1.0)
    monkeypatch.setattr(backend, "_process_executable", lambda _pid: "llama-server.exe")
    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.sys.platform", "linux"
    )

    asyncio.run(backend.cleanup())

    assert process.terminated == 1
    assert process.killed == 1
    assert asyncio.run(backend.list_slots()) == {}
    assert asyncio.run(backend.stop_slot("unknown")) is False


def test_start_refuses_occupied_port_without_spawning(tmp_path, monkeypatch):
    model = tmp_path / "model.gguf"
    model.touch()
    backend = SubprocessBackend({})
    monkeypatch.setattr(backend, "_port_open", lambda *_args: True)
    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.subprocess.Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )

    status = asyncio.run(backend.start_slot("chat", {"model_path": str(model), "port": 8123}))

    assert status.extra["failure_code"] == "port_in_use"
    assert status.running is False


def test_start_stops_exact_process_when_ownership_state_cannot_be_written(tmp_path, monkeypatch):
    model = tmp_path / "model.gguf"
    model.touch()

    class Process(_Process):
        def __init__(self):
            super().__init__()
            self.terminated = 0

        def terminate(self):
            self.terminated += 1
            self.exit_code = 0

        def wait(self, _timeout):
            return self.exit_code

    process = Process()
    backend = SubprocessBackend({"log_dir": str(tmp_path / "logs")})
    backend.configure_process_state(tmp_path / "state" / "runtime-process.json")
    monkeypatch.setattr(backend, "_port_open", lambda *_args: False)
    monkeypatch.setattr(backend, "_process_create_time", lambda _pid: 12.5)
    monkeypatch.setattr(backend, "_process_executable", lambda _pid: "llama-server.exe")
    monkeypatch.setattr(backend, "_build_command", lambda _config: ["llama-server"])
    monkeypatch.setattr(backend, "_wait_healthy", lambda *_args: _async_value(True))
    monkeypatch.setattr(
        backend,
        "_write_process_state",
        lambda *_args: (_ for _ in ()).throw(OSError("disk full")),
    )
    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.subprocess.Popen",
        lambda *_args, **_kwargs: process,
    )

    status = asyncio.run(
        backend.start_slot("chat", {"model_path": str(model), "port": 8123})
    )

    assert status.extra["failure_code"] == "state_write_failed"
    assert status.running is False
    assert status.healthy is False
    assert process.terminated == 1
    assert backend.owns_slot("chat") is False


def test_adopt_slot_accepts_matching_ownership_and_rejects_identity_mismatches(
    tmp_path, monkeypatch
):
    executable = tmp_path / "llama-server.exe"
    executable.touch()
    other_executable = tmp_path / "other-server.exe"
    other_executable.touch()
    model = tmp_path / "model.gguf"
    model.touch()
    other_model = tmp_path / "other.gguf"
    other_model.touch()
    state_path = tmp_path / "runtime-process.json"
    state_path.write_text(
        json.dumps(
            {
                "slot_id": "slot_chat",
                "pid": 4321,
                "port": 8123,
                "process_created_at": 12.5,
                "process_executable": str(executable),
                "model": str(model),
            }
        ),
        encoding="utf-8",
    )
    actual = {
        "created": 12.5,
        "executable": str(executable),
        "model": str(model),
    }

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def exe(self):
            return actual["executable"]

        def cmdline(self):
            return [actual["executable"], "--model", actual["model"], "--port", "8123"]

        def create_time(self):
            return actual["created"]

        def is_running(self):
            return True

    monkeypatch.setattr(
        "local_model_router.helpers.backends.subprocess_backend.psutil.Process",
        Process,
    )
    config = {"port": 8123, "model_path": str(model), "model_id": "ornith"}

    matching = SubprocessBackend({})
    matching.configure_process_state(state_path)
    assert matching.adopt_slot("slot_chat", config) is True
    assert matching.owns_slot("slot_chat") is True
    assert matching._slots["slot_chat"].pid == 4321

    wrong_slot = json.loads(state_path.read_text(encoding="utf-8"))
    wrong_slot["slot_id"] = "slot_other"
    state_path.write_text(json.dumps(wrong_slot), encoding="utf-8")
    rejected_slot = SubprocessBackend({})
    rejected_slot.configure_process_state(state_path)
    assert rejected_slot.adopt_slot("slot_chat", config) is False
    wrong_slot["slot_id"] = "slot_chat"
    state_path.write_text(json.dumps(wrong_slot), encoding="utf-8")

    for mismatch in (
        {"created": 20.0},
        {"executable": str(other_executable)},
        {"model": str(other_model)},
    ):
        actual.update(
            created=12.5,
            executable=str(executable),
            model=str(model),
        )
        actual.update(mismatch)
        rejected = SubprocessBackend({})
        rejected.configure_process_state(state_path)
        assert rejected.adopt_slot("slot_chat", config) is False
        assert rejected.owns_slot("slot_chat") is False


def test_health_check_maps_unhealthy_and_unavailable_server(monkeypatch):
    backend = SubprocessBackend({})
    backend._processes["chat"] = _Process()
    backend._slots["chat"] = SlotStatus(name="chat", port=8080)

    class Response:
        status = 503

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def get(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    unhealthy = asyncio.run(backend.health_check("chat"))
    assert unhealthy.error == "Health check failed"
    assert unhealthy.extra["failure_code"] == "health_probe_failed"

    monkeypatch.setattr(
        aiohttp, "ClientSession", lambda: (_ for _ in ()).throw(OSError("private path"))
    )
    unavailable = asyncio.run(backend.health_check("chat"))
    assert unavailable.error == "Health check failed"
    assert "private path" not in unavailable.error

    unknown = asyncio.run(backend.health_check("missing"))
    assert unknown.error == "Unknown slot"


def test_manager_status_exposes_safe_runtime_fields():
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    class Backend:
        async def list_slots(self):
            return {
                "chat": SlotStatus(
                    name="chat",
                    running=True,
                    healthy=True,
                    restart_count=2,
                    uptime_s=4.5,
                )
            }

        async def health_check(self, name):
            assert name == "chat"
            return SlotStatus(
                name="chat",
                running=False,
                healthy=False,
                restart_count=2,
                uptime_s=4.5,
                extra={"failure_code": "process_exited", "exit_code": 9},
            )

    manager = object.__new__(BackendManager)
    manager._backend = Backend()
    manager._slot_configs = {"chat": {}}

    status = asyncio.run(manager.status())["chat"]

    assert status["failure_code"] == "process_exited"
    assert status["exit_code"] == 9
    assert status["restart_count"] == 2
    assert status["uptime_s"] == 4.5


def test_manager_restarts_crashed_subprocess_up_to_limit():
    from local_model_router.helpers.llama_cpp_manager import BackendManager

    class Backend:
        def __init__(self):
            self.starts = 0

        async def list_slots(self):
            return {"chat": SlotStatus(name="chat", running=False, healthy=False)}

        async def health_check(self, _name):
            return SlotStatus(name="chat", running=False, healthy=False)

        async def start_slot(self, name, config):
            assert name == "chat"
            assert config == {"model_path": "model.gguf"}
            self.starts += 1
            return SlotStatus(name=name, running=True, healthy=True)

    backend = Backend()
    manager = object.__new__(BackendManager)
    manager._backend = backend
    manager._slot_configs = {"chat": {"model_path": "model.gguf"}}
    manager.global_config = {"max_restart_attempts": 2}
    manager._restart_attempts = {}
    manager.logger = logging.getLogger("test.restart")

    asyncio.run(manager._restart_unhealthy_slots())
    asyncio.run(manager._restart_unhealthy_slots())
    asyncio.run(manager._restart_unhealthy_slots())

    assert backend.starts == 2
    assert manager._restart_attempts == {"chat": 2}


def test_build_command_locks_ornith_v1_flag_contract(tmp_path):
    model = tmp_path / "Ornith.gguf"
    model.touch()
    backend = SubprocessBackend({"server_binary": "llama-server.exe"})
    ornith_extra = [
        "--cache-type-k",
        "q8_0",
        "--cache-type-v",
        "q8_0",
        "-ub",
        "512",
        "--fit-ctx",
        "65536",
        "--cont-batching",
        "--kv-unified",
        "--cache-reuse",
        "256",
        "--load-mode",
        "mmap+mlock",
        "--spec-default",
        "--spec-type",
        "draft-mtp",
        "--spec-draft-n-max",
        "2",
        "--temp",
        "0.6",
        "--top-p",
        "0.95",
        "--top-k",
        "20",
    ]

    cmd = backend._build_command(
        {
            "model_path": str(model),
            "model_id": "ornith",
            "port": 8080,
            "host": "127.0.0.1",
            "context_size": 131072,
            "gpu_layers": -1,
            "batch_size": 2048,
            "threads": 8,
            "parallel_slots": 1,
            "flash_attention": True,
            "fit": True,
            "fit_target_mib": 1024,
            "jinja": True,
            "router_mode": False,
            "extra_args": ornith_extra,
        }
    )

    pairs = set(zip(cmd, cmd[1:]))
    for expected_pair in (
        ("--flash-attn", "on"),
        ("--fit", "on"),
        ("--fit-target", "1024"),
        ("--cache-type-k", "q8_0"),
        ("--cache-type-v", "q8_0"),
        ("--fit-ctx", "65536"),
        ("--spec-type", "draft-mtp"),
        ("--spec-draft-n-max", "2"),
        ("--host", "127.0.0.1"),
    ):
        assert expected_pair in pairs
    assert "--no-reasoning-preserve" in cmd
    assert "--jinja" in cmd

    for forbidden in (
        "--defrag-thold",
        "--allow-unauthenticated-tools",
        "--media-allow-private-urls",
        "--moe-cache-mib",
        "--moe-cache-cpu-share",
        "--sleep-idle-seconds",
        "-ctk",
        "--shard",
        "--ple",
    ):
        assert forbidden not in cmd
    assert ("--cache-type-k", "f8_e4m3") not in pairs
    assert ("--cache-type-v", "f8_e4m3") not in pairs
    assert all("cuda-13.5" not in token for token in cmd)


def test_multi_slot_process_state_persists_and_removes_independently(tmp_path):
    import json

    state_file = tmp_path / "runtime-process.json"
    # Seed legacy single-slot schema without `slots` dict to cover upgrade path
    state_file.write_text(
        json.dumps({"slot_id": "slot_chat", "pid": 1111, "port": 8080, "process_created_at": 10.0}),
        encoding="utf-8",
    )
    backend = SubprocessBackend({})
    backend._process_state_path = state_file
    backend._write_process_state(
        "utility_cpu",
        {"model_path": "spark.gguf", "port": 8089},
        2222,
        20.0,
        "llama-server",
    )
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert set(saved["slots"].keys()) == {"slot_chat", "utility_cpu"}
    assert saved["pid"] == 1111  # primary stays slot_chat

    # Cover adopt_slot reading from multi-slot `slots` map
    assert backend.adopt_slot("utility_cpu", {"port": 9999}) is False

    backend._remove_process_state(1111)
    after_one = json.loads(state_file.read_text(encoding="utf-8"))
    assert list(after_one["slots"].keys()) == ["utility_cpu"]
    assert after_one["pid"] == 2222

    backend._remove_process_state(2222)
    assert not state_file.exists()
