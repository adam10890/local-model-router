"""Dynamic context budget, Pi fanout reservations, and removed fixed caps."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from starlette.testclient import TestClient

from local_model_router.helpers.backends.subprocess_backend import SubprocessBackend
from local_model_router.helpers.context_planner import (
    DEFAULT_CONTEXT_BUCKETS,
    _round_down_context,
    min_ctx_for_role,
)
from local_model_router.helpers.compute_calculator import extract_slot_geometry
from local_model_router.service.capacity import (
    CapacityMonitor,
    CapacityRequest,
    CapacityView,
    ReservationBook,
    can_admit_parallel,
    context_budget,
    kv_margin,
    scale_down_cooldown_s,
)
from local_model_router.service.fleet_manager import (
    FleetStore,
    SlotQueues,
    identity_from_headers,
)
from local_model_router.service.hermes_model_watcher import (
    HermesModelWatcher,
    load_hermes_gpu_config,
)
from local_model_router.service.hermes_sync import HermesSync, HermesSyncConfig

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "integrations" / "hermes" / "delegated-worker" / "scripts"
FAKE_PNP = (
    ROOT / "integrations" / "hermes" / "delegated-worker" / "tests" / "fake_pnp.py"
)
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import worker_dispatch  # noqa: E402

POOL = 1_048_576


def _monitor(pool: int = POOL) -> CapacityMonitor:
    monitor = CapacityMonitor(SlotQueues(4), lambda: [])
    monitor.seed_slot("slot_chat", total_slots=3, n_ctx=pool, role="chat", active=0)
    return monitor


def test_scale_down_cooldown_matches_poll_interval():
    assert scale_down_cooldown_s() == max(2 * 15.0, 30.0)


def test_solo_hermes_gets_full_pool_minus_margin():
    monitor = _monitor()
    assert monitor.reservations.active_count() == 0
    budget = monitor.context_budget_tokens()
    assert budget == context_budget(POOL, 1)
    assert budget == int((POOL - kv_margin(POOL)) // 1)


def test_fanout_splits_budget_and_scale_down_holds_then_solo_is_full():
    now = [0.0]
    monitor = _monitor()
    monitor.reservations = ReservationBook(clock=lambda: now[0], cooldown_s=30)
    monitor.reservations.reserve("job", ["a", "b", "c"], 600, now=0)
    assert monitor.context_budget_tokens() == context_budget(POOL, 3)
    monitor.reservations.release("job", "a", now=0)
    assert monitor.reservations.n_eff(0) == 3
    assert monitor.context_budget_tokens() == context_budget(POOL, 3)
    now[0] = 29
    assert monitor.context_budget_tokens() == context_budget(POOL, 3)
    now[0] = 30
    assert monitor.context_budget_tokens() == context_budget(POOL, 2)
    monitor.reservations.release("job", "b", now=30)
    monitor.reservations.release("job", "c", now=30)
    assert monitor.reservations.active_count(30) == 0
    assert monitor.context_budget_tokens() == context_budget(POOL, 1)


def test_reservation_ttl_expires_without_delete():
    book = ReservationBook(clock=lambda: 0.0)
    book.reserve("job", ["a"], 10, now=0)
    assert book.active_count(9) == 1
    assert book.active_count(10) == 0
    assert book.n_eff(10) == 1


def test_split_request_cannot_take_more_than_its_share():
    pool = 100_000
    budget = context_budget(pool, 2)
    view = CapacityView(
        total_slots=3,
        active=0,
        pool_tokens=pool,
        used_tokens=0,
        n_eff=2,
        decode_tok_s={1: 80.0},
        prefill_tok_s={1: 4_000.0},
    )
    allowed, _failures = can_admit_parallel(
        CapacityRequest(prompt_uncached=budget, out_est=0, priority="low"),
        view,
    )
    denied, failures = can_admit_parallel(
        CapacityRequest(prompt_uncached=budget + 1, out_est=0, priority="low"),
        view,
    )
    assert allowed is True
    assert denied is False
    assert "kv_budget" in failures


def test_parallel_group_header_and_reservation_lifecycle(tmp_path, monkeypatch):
    from local_model_router.helpers.llama_cpp_manager import BackendManager
    from local_model_router.service.app import create_app

    BackendManager._instance = None
    cfg = tmp_path / "llama_cpp_servers.yaml"
    cfg.write_text(
        "active_slots:\n  - id: slot_chat\n    port: 8080\n    host: 127.0.0.1\n    role: chat\n    enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "local_model_router.helpers.smart_router.health._aiohttp_probe",
        lambda url, timeout: _async_ok(),
    )
    app = create_app(str(cfg), fleet_store=FleetStore(str(tmp_path / "fleet.sqlite3")))
    headers = {"x-agent-id": "pi-a", "x-parallel-group": "job"}
    with TestClient(app) as client:
        monitor = app.state.context.capacity
        monitor.seed_slot("slot_chat", total_slots=3, n_ctx=POOL, role="chat")
        identity = identity_from_headers(headers, {})
        assert identity.agent_id == "pi-a"
        assert identity.parallel_group == "job"
        mismatch = client.post(
            "/fleet/capacity/reservations",
            headers=headers,
            json={"group": "other", "members": ["a"], "ttl_seconds": 60},
        )
        assert mismatch.status_code == 400
        created = client.post(
            "/fleet/capacity/reservations",
            headers=headers,
            json={"group": "job", "members": ["a", "b"], "ttl_seconds": 60},
        )
        assert created.status_code == 200
        body = created.json()
        assert body["context_budget"] == context_budget(POOL, 2)
        assert body["n_eff"] == 2
        assert body["agent_id"] == "pi-a"
        assert body["parallel_group"] == "job"
        listed = client.get("/fleet/capacity").json()
        assert listed["context_budget"]["active_reservations"] == 2
        assert {row["member"] for row in listed["reservations"]} == {"a", "b"}
        removed = client.delete("/fleet/capacity/reservations/job/a")
        assert removed.status_code == 200
        assert removed.json()["released"] is True
        client.delete("/fleet/capacity/reservations/job/b")
        after = client.get("/fleet/capacity").json()
        assert after["context_budget"]["active_reservations"] == 0
        assert after["context_budget"]["budget_tokens"] == context_budget(POOL, 1)
    BackendManager._instance = None


async def _async_ok():
    return True


def test_hermes_sync_restarts_once_only_when_pool_changes_and_command_is_set(tmp_path):
    runs = []
    health = {"ok": False}
    clock = {"t": 0.0}
    inflight = {"n": 1}

    def sleep(seconds):
        clock["t"] += seconds

    sync = HermesSync(
        HermesSyncConfig(restart_command=(), drain_notice_seconds=60),
        inflight=lambda _agent: inflight["n"],
        run=lambda command: runs.append(list(command)),
        health=lambda _url: health["ok"],
        sleep=sleep,
        clock=lambda: clock["t"],
    )
    assert sync.on_pool_size(1000)["reason"] == "restart_unconfigured"
    assert sync.on_pool_size(2000)["triggered"] is False
    assert runs == []

    sync = HermesSync(
        HermesSyncConfig(
            restart_command=("hermes", "gateway", "restart"), drain_notice_seconds=1
        ),
        inflight=lambda _agent: inflight["n"],
        run=lambda command: runs.append(list(command)),
        health=lambda _url: health["ok"],
        sleep=sleep,
        clock=lambda: clock["t"],
    )
    assert sync.on_pool_size(1000)["reason"] == "initial"
    assert sync.on_pool_size(1000)["reason"] == "unchanged"
    clock["t"] = 0.0
    inflight["n"] = 0
    changed = sync.on_pool_size(2000)
    assert changed["triggered"] is True
    assert changed["attempts"] == 1
    assert changed["healthy"] is False
    assert changed["config_edited"] is False
    assert runs == [["hermes", "gateway", "restart"]]
    sentinel = tmp_path / "config.yaml"
    sentinel.write_text("model: local\n", encoding="utf-8")
    before = sentinel.read_text(encoding="utf-8")
    sync.on_pool_size(3000)
    assert sentinel.read_text(encoding="utf-8") == before
    assert len(runs) == 2


def test_publish_loaded_notifies_sync_only_when_the_pool_changes(tmp_path):
    profile = tmp_path / "hermes_gpu_profiles.yaml"
    profile.write_text(
        "slot_id: slot_chat\nprofiles:\n  local:\n    model_path: model.gguf\n",
        encoding="utf-8",
    )
    cfg = load_hermes_gpu_config(profile, tmp_path / "fleet.yaml")
    seen = []

    class Sync:
        def on_pool_size(self, current):
            seen.append(current)

    watcher = HermesModelWatcher(cfg=cfg, hermes_sync=Sync())
    watcher.effective_n_ctx = 1000
    watcher.context_source = "props"
    watcher._publish_loaded("local")
    watcher._publish_loaded("local")
    watcher.effective_n_ctx = 2000
    watcher._publish_loaded("local")
    assert seen == [1000, 2000]


def test_sleep_idle_is_off_unless_it_exceeds_the_active_window(tmp_path):
    short = tmp_path / "short.yaml"
    short.write_text(
        "slot_id: slot_chat\nactive_window_seconds: 900\nsleep_idle_seconds: 100\n"
        "profiles:\n  local:\n    model_path: model.gguf\n",
        encoding="utf-8",
    )
    cfg = load_hermes_gpu_config(short, tmp_path / "fleet.yaml")
    assert cfg.sleep_idle_seconds is None
    assert cfg.hermes_restart_command == ()
    long = tmp_path / "long.yaml"
    long.write_text(
        "slot_id: slot_chat\nactive_window_seconds: 900\nsleep_idle_seconds: 1800\n"
        "hermes_sync:\n  restart_command: [echo, ok]\n"
        "profiles:\n  local:\n    model_path: model.gguf\n",
        encoding="utf-8",
    )
    armed = load_hermes_gpu_config(long, tmp_path / "fleet.yaml")
    assert armed.sleep_idle_seconds == 1800
    assert armed.hermes_restart_command == ("echo", "ok")

    model = tmp_path / "model.gguf"
    model.touch()
    backend = SubprocessBackend({})
    plain = backend._build_command(
        {"model_path": str(model), "port": 8080, "fit": False}
    )
    assert "-c" not in plain
    assert "8192" not in plain
    assert "--sleep-idle-seconds" not in plain
    sleeping = backend._build_command(
        {
            "model_path": str(model),
            "port": 8080,
            "fit": False,
            "context_size": 4096,
            "sleep_idle_seconds": 1800,
            "active_window_seconds": 900,
        }
    )
    assert sleeping[sleeping.index("--sleep-idle-seconds") + 1] == "1800"
    ignored = backend._build_command(
        {
            "model_path": str(model),
            "port": 8080,
            "fit": False,
            "sleep_idle_seconds": 900,
            "active_window_seconds": 900,
        }
    )
    assert "--sleep-idle-seconds" not in ignored


def test_geometry_does_not_invent_a_context_cap_or_per_slot_split():
    missing = extract_slot_geometry(
        {"id": "slot", "parallel_slots": 4, "gpu_layers": 0}
    )
    assert missing.configured_ctx_pool == 0
    assert missing.per_slot_ctx_cap == 0
    unified = extract_slot_geometry(
        {
            "id": "slot",
            "context_size": 131072,
            "parallel_slots": 4,
            "gpu_layers": 0,
            "extra_args": ["--kv-unified", "--kv-unified-per-slot", "65536"],
        }
    )
    assert unified.configured_ctx_pool == 131072
    assert unified.per_slot_ctx_cap == 131072


def test_planner_has_no_fixed_ceiling_or_legacy_env_alias():
    assert 262144 not in DEFAULT_CONTEXT_BUCKETS
    assert _round_down_context(POOL, 1024, None) == POOL
    assert min_ctx_for_role("chat", {"CHAT_CTX_SIZE": "99999"}) == 65536
    assert min_ctx_for_role("chat", {"A0_LMM_MIN_CTX_CHAT": "12000"}) == 12000


def test_obsolete_fixed_context_caps_are_deleted():
    checks = {
        ROOT / "local_model_router/helpers/backends/subprocess_backend.py": (
            'context_size", 8192',
            "context_size', 8192",
        ),
        ROOT / "local_model_router/helpers/backends/docker_backend.py": (
            'context_size", 8192',
            "context_size', 8192",
        ),
        ROOT / "local_model_router/helpers/compute_calculator.py": (
            "or 32768",
            "--kv-unified-per-slot",
            "ctx_pool // parallel",
        ),
        ROOT / "local_model_router/helpers/context_planner.py": (
            "262144",
            "CHAT_CTX_SIZE",
            "LMM_CHAT_CTX_SIZE",
            "UTILITY_CTX_SIZE",
            "EMBED_CTX_SIZE",
        ),
        ROOT / "local_model_router/helpers/context_calculator.py": (
            "\nEFFECTIVE_CTX_RATIO",
        ),
        ROOT / "conf/hermes_gpu_profiles.example.yaml": (
            "context_size:",
            "fit_ctx_min",
            "--fit-ctx",
        ),
        ROOT / "local_model_router/harnesses/setup.py": ("32768",),
        ROOT / "integrations/hermes/delegated-worker/scripts/worker_dispatch.py": (
            "lmm-coding",
        ),
    }
    for path, needles in checks.items():
        text = path.read_text(encoding="utf-8")
        for needle in needles:
            assert needle not in text, f"{needle} still in {path.name}"


def test_fanout_reserves_isolates_records_and_releases(tmp_path, monkeypatch):
    state = tmp_path / "pnp.json"
    monkeypatch.setenv("PNP_CMD", json.dumps([sys.executable, str(FAKE_PNP)]))
    monkeypatch.setenv("FAKE_PNP_STATE", str(state))
    monkeypatch.setenv("IMPERIUM_API_KEY", "not-a-real-token")
    calls = {"reserve": [], "release": [], "spawn": []}

    def reserve(group, members, ttl):
        calls["reserve"].append((group, list(members), ttl))
        return {"ok": True, "context_budget": 332049, "n_eff": len(members)}

    def release(group, member):
        calls["release"].append((group, member))

    def spawn(argv, env, cwd):
        calls["spawn"].append((argv, env["PI_CODING_AGENT_DIR"], cwd))
        models = json.loads(
            (Path(env["PI_CODING_AGENT_DIR"]) / "models.json").read_text(
                encoding="utf-8"
            )
        )
        provider = models["providers"]["imperium"]
        assert provider["baseUrl"] == "http://127.0.0.1:9000/harnesses/pi/v1"
        assert provider["headers"]["x-parallel-group"] == "job"
        assert provider["headers"]["x-agent-id"].startswith("pi-")
        assert provider["models"][0]["contextWindow"] == 332049
        assert "not-a-real-token" not in json.dumps(models)
        assert "lmm-coding" not in argv
        assert "utility" not in argv
        assert "--no-session" in argv and "-ne" in argv and "--tools" in argv
        return 0, "ok"

    result = worker_dispatch.run_fanout(
        "job",
        ["a", "b"],
        jobs_root=tmp_path / "jobs",
        reserve=reserve,
        release=release,
        spawn=spawn,
    )
    assert calls["reserve"] == [("job", ["a", "b"], 3600)]
    assert calls["release"] == [("job", "a"), ("job", "b")]
    assert len({item[1] for item in calls["spawn"]}) == 2
    assert result["ok"] is True
    assert result["context_budget"] == 332049
    sections = json.loads(state.read_text(encoding="utf-8"))["sessions"]["job"][
        "sections"
    ]
    assert sections["findings"]
    assert "pi" not in worker_dispatch.BASE_ARGV


def test_fanout_releases_when_setup_fails(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "PNP_CMD", json.dumps([sys.executable, "-c", "import sys; sys.exit(1)"])
    )
    released = []

    def reserve(group, members, ttl):
        return {"context_budget": 10, "n_eff": 1}

    def release(group, member):
        released.append(member)

    try:
        worker_dispatch.run_fanout(
            "job",
            ["a"],
            jobs_root=tmp_path / "jobs",
            reserve=reserve,
            release=release,
            spawn=lambda *_args: (0, "ok"),
        )
    except Exception:
        pass
    assert released == ["a"]
