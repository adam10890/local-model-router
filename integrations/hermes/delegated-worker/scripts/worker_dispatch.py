#!/usr/bin/env python3
"""worker_dispatch.py: privacy-gated launch and tracking of background CLI workers.

Every subcommand prints exactly one JSON object. Cloud executors (claude, codex) run only
after the disclosure gate allows the packed brief; secret findings are never overridable.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fanout_lease  # noqa: E402
import pi_rpc  # noqa: E402
import scribe_sink  # noqa: E402

LEASE_TTL_S = fanout_lease.LEASE_TTL_S
FANOUT_TTL_S = LEASE_TTL_S
write_lease = fanout_lease.write_lease
touch_lease = fanout_lease.touch_lease
emit_terminal = fanout_lease.emit_terminal
_existing_result = fanout_lease.existing_result
_lease_beater = fanout_lease.lease_beater
_job_state = fanout_lease.job_state
_read_json = fanout_lease.read_json
_wall = fanout_lease.wall
recover_stale_leases = fanout_lease.recover_stale_leases
before_fanout = fanout_lease.before_fanout
admitting_snapshot = fanout_lease.admitting_snapshot

MAAKAV_DEFAULT = str(
    Path.home() / ".hermes" / "skills" / "personal-dashboard" / "scripts" / "maakav.py"
)


def _local_cfg():
    try:
        return json.loads(
            (HERE.parent / "local_config.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}


def _imperium_default():
    # Inside the repo (integrations/hermes/delegated-worker/scripts) the repo root is three levels up.
    root = HERE.parents[3] if len(HERE.parents) > 3 else None
    if root and (root / "local_model_router" / "__init__.py").is_file():
        return str(root)
    cfg_repo = _local_cfg().get("imperium_repo")
    if cfg_repo and Path(cfg_repo).is_dir():
        return str(cfg_repo)
    for name in ("local-model-router", "LMM ROUTER", "lmm-router"):
        cand = Path.home() / name
        if (cand / "local_model_router" / "__init__.py").is_file():
            return str(cand)
    return str(Path.home() / "local-model-router")


IMPERIUM_DEFAULT = os.environ.get("IMPERIUM_REPO") or _imperium_default()
PNP_URL = "http://127.0.0.1:8775/"
TIMEOUT_S = 7200
PERSONAL_MARKERS = [
    ("about_user", "about_user"),
    ("personal_dashboard", "personal_workspace"),
    ("personal-dashboard", "personal_workspace"),
    (".hermes", "hermes_config"),
    ("private/", "private_dir"),
    ("private\\", "private_dir"),
    (".env", "env_file"),
]


def personal_markers():
    """Generic markers plus operator-local extras that never belong in a public repo."""
    raw = [m for m in _local_cfg().get("personal_markers", []) if isinstance(m, str)]
    raw += os.environ.get("WORKER_PERSONAL_MARKERS", "").split(",")
    extra = [(m.strip(), "operator_marker") for m in raw if m.strip()]
    repo = os.environ.get("PERSONAL_DASHBOARD_REPO", "").strip().rstrip("\\/")
    if repo:  # the tracker's checkout path and its folder name both mark personal work
        extra += [(m, "personal_workspace") for m in (repo, Path(repo).name) if m]
    return PERSONAL_MARKERS + extra


SECRET_PATTERNS = [
    ("openai_style_key", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("slack_token", re.compile(r"\bxox[bp]-[A-Za-z0-9-]{10,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "assigned_secret",
        re.compile(r"(?i)\b(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S{6,}"),
    ),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
BASE_ARGV = {
    "codex": ["codex", "exec"],
}


def now():
    return datetime.now(timezone.utc).isoformat()


def emit(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False))
    sys.exit(code)


def as_text(x):
    if x is None:
        return ""
    return x.decode("utf-8", errors="replace") if isinstance(x, bytes) else x


def redact(text):
    for _, rx in SECRET_PATTERNS:
        text = rx.sub("[redacted]", text)
    return text


def safe_text(text):
    # cmd.exe metacharacters would be interpreted by hermes.cmd; strip them from anything sent to WhatsApp
    return re.sub(r'[&|<>^%"\r\n]', " ", text)


def jobs_dir():
    base = os.environ.get("WORKER_JOBS_DIR")
    if base:
        return Path(base)
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "hermes" / "delegated-worker" / "jobs"


def scan(text):
    low = text.lower()
    personal = list(
        dict.fromkeys(
            f"path_marker:{name}"
            for marker, name in personal_markers()
            if marker.lower() in low
        )
    )
    secrets = [
        f"secret_pattern:{name}" for name, rx in SECRET_PATTERNS if rx.search(text)
    ]
    return personal, secrets


def base_argv(executor, claude_model):
    override = os.environ.get(f"WORKER_CMD_{executor.upper()}")
    if override:
        return json.loads(override)
    if executor == "claude":
        return [
            "claude",
            "-p",
            "--model",
            claude_model,
            "--permission-mode",
            "acceptEdits",
            "--disallowedTools",
            r"Read(*private*),Read(*.env*),Read(*.hermes\config*)",
            "--no-session-persistence",
        ]
    if executor == "pi":
        # Pin the local Imperium provider. A bare `pi` follows the user's default,
        # which may be a cloud provider.
        return [
            "pi",
            "--provider",
            "imperium",
            "--model",
            "local",
            "--mode",
            "rpc",
            "--no-session",
        ]
    return list(BASE_ARGV[executor])


def maakav(args):
    p = subprocess.run(
        [sys.executable, os.environ.get("MAAKAV_PY", MAAKAV_DEFAULT), *args],
        capture_output=True,
        timeout=300,
    )
    try:
        return json.loads(as_text(p.stdout))
    except ValueError:
        return {"ok": False, "error": f"maakav_exit_{p.returncode}"}


def disclosure(brief_path):
    repo = os.environ.get("IMPERIUM_REPO") or IMPERIUM_DEFAULT
    existing = os.environ.get("PYTHONPATH")
    env = {
        **os.environ,
        "PYTHONPATH": repo + (os.pathsep + existing if existing else ""),
    }
    try:
        p = subprocess.run(
            [
                sys.executable,
                "-m",
                "local_model_router",
                "disclosure",
                "--check",
                str(brief_path),
                "--target",
                "other_provider",
                "--json",
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            timeout=120,
        )
        dec = json.loads(as_text(p.stdout) or "null")["decision"]
        return dec.get("outcome"), [str(c) for c in dec.get("reason_codes", [])]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return (
            None,
            [],
        )  # fail closed: caller treats None as disclosure_check_unavailable


def gate(brief_path, personal, secrets, approve):
    """Return (allowed, reason_codes, overridable). Personal, operator_data, security_surface, and secrets are never overridable."""
    outcome, codes = disclosure(brief_path)
    reasons = list(personal) + list(secrets) + codes
    if outcome is None:
        reasons.append("disclosure_check_unavailable")
    blocked = bool(personal or secrets) or outcome != "allow"
    if not blocked:
        return True, reasons, True
    if (
        secrets
        or personal
        or any("operator_data" in c or "security_surface" in c for c in codes)
    ):
        return False, reasons, False
    if approve:
        return True, reasons + ["cloud_approved"], False
    return False, reasons, True


def run_job(mpath):
    mpath = Path(mpath)
    jd = mpath.parent
    m = json.loads(mpath.read_text(encoding="utf-8"))
    brief = (jd / "brief.md").read_text(encoding="utf-8")
    argv = list(m["argv"])
    argv[0] = shutil.which(argv[0]) or argv[0]
    pi = m["executor"] == "pi"  # Pi is a JSONL RPC child; claude/codex read stdin
    child_env = pi_worker_env(os.environ, jd) if pi else None
    if pi:
        # pi.cmd goes through cmd.exe. The brief stays off argv and travels as one
        # RPC prompt record, which is JSON, not a shell line.
        cmd = list(argv)
        if "--mode" not in cmd:
            cmd.extend(["--mode", "rpc", "--no-session"])
        prompt = brief.rstrip() + "\n\nExecute the task brief above.\n"
        lease_path = jd / "lease.json"
        write_lease(
            lease_path,
            group=m["job_id"],
            member="launch",
            owner_pid=os.getpid(),
            attempt=int(m.get("attempt") or 1),
            now_s=_wall(),
            ttl=LEASE_TTL_S,
        )

        def _started(session, path=lease_path):
            touch_lease(path, worker_pid=session.proc.pid, owner_pid=os.getpid())

        try:
            rc, out = pi_rpc.run_prompt(
                cmd,
                child_env,
                m["target_dir"],
                prompt,
                timeout=TIMEOUT_S,
                control_dir=jd,
                on_session=_started,
                beat=_lease_beater(lease_path),
            )
        except OSError:
            if (jd / "stop.request").is_file():
                rc, out = -15, "cancelled"
            else:
                rc, out = 127, "worker did not start"
    else:
        try:
            p = subprocess.run(
                argv,
                cwd=m["target_dir"],
                capture_output=True,
                timeout=TIMEOUT_S,
                input=brief.encode("utf-8"),
            )
            rc, out = p.returncode, as_text(p.stdout) + as_text(p.stderr)
        except subprocess.TimeoutExpired as e:
            rc, out = -1, as_text(e.stdout) + as_text(e.stderr) + "\nTIMEOUT"
        except OSError as e:
            rc, out = 127, f"worker did not start: {type(e).__name__}"
    (jd / "worker.log").write_text(
        out, encoding="utf-8"
    )  # raw output stays local to the job dir

    lines = [ln for ln in out.splitlines() if ln.strip()]
    blocked = next(
        (ln.strip() for ln in lines if ln.lstrip().startswith("BLOCKED:")), None
    )
    if rc == -15:
        status = "cancelled"
    elif blocked:
        status = "blocked"
    elif rc == 0:
        status = "done"
    else:
        status = "failed"
    tail = redact("\n".join(lines[-15:]))
    summary = redact(lines[-1].strip())[:300] if lines else "no output"
    blockers = (
        redact(blocked)[:300]
        if blocked
        else (redact(" | ".join(lines[-15:]))[:500] if status == "failed" else "")
    )
    attempt = int(m.get("attempt") or 1)
    result = {
        "job_id": m["job_id"],
        "exit_code": rc,
        "status": status,
        "tail": tail,
        "finished_at": now(),
        "attempt": attempt,
        "maakav_ok": False,
        "pnp_ok": False,
        "notify_ok": None,
    }
    if not emit_terminal(jd, status, attempt=attempt, extra=result, record=False):
        return _existing_result(jd, result)

    try:
        rec = scribe_sink.record_worker_outcome(
            m["pnp_session"],
            m["step_id"],
            m["executor"],
            status,
            summary,
            [f"job {m['job_id']}"],
            blockers=blockers,
            use_scribe_model=m["use_scribe_model"],
        )
        result["pnp_ok"] = bool(rec["ok"])
    except Exception:  # pnp trouble must not hide the worker result
        result["pnp_ok"] = False

    if status == "done":
        extra = [
            "--agent-status",
            "done",
            "--append-evidence",
            f"pnp:{m['pnp_session']}",
        ]
    elif status == "blocked":
        extra = [
            "--agent-status",
            "blocked",
            "--status",
            "blocked",
            "--reason",
            redact(blocked)[:300],
        ]
    elif status == "cancelled":
        extra = ["--agent-status", "cancelled"]
    else:
        extra = ["--agent-status", "failed"]
    result["maakav_ok"] = bool(
        maakav(
            [
                "update",
                m["commitment_id"],
                *extra,
                "--idempotency-key",
                f"worker-{m['job_id']}-finish",
            ]
        ).get("ok")
    )

    if m.get("notify"):
        result["notify_ok"] = send_whatsapp(
            m["notify"],
            safe_text(f"[#{m['short_id']}] {m['executor']} {status}: {summary}"),
        )
    fanout_lease.atomic_write(
        jd / "result.json", json.dumps(result, ensure_ascii=False, indent=2)
    )
    return result


def send_whatsapp(chat, text):
    hermes = shutil.which("hermes") or "hermes"
    try:
        p = subprocess.run(
            [hermes, "send", "-t", f"whatsapp:{chat}", text],
            capture_output=True,
            timeout=120,
        )
        return p.returncode == 0
    except OSError:
        return False


def cmd_launch(a):
    if not (a.commitment_id or a.create_commitment_title):
        emit({"ok": False, "error": "commitment_required"}, 2)
    if not Path(a.target_dir).is_dir():
        emit({"ok": False, "error": "target_dir_not_found"}, 2)
    if not a.brief_file and (a.task is None or a.acceptance is None):
        emit(
            {
                "ok": False,
                "error": "brief_required: give --brief-file or both --task and --acceptance",
            },
            2,
        )

    job = uuid.uuid4().hex[:12]
    jd = jobs_dir() / job
    jd.mkdir(parents=True)
    session = a.pnp_session or f"worker-{job}"
    try:
        scribe_sink.init_work_page(
            session,
            a.commitment_id or "pending",
            a.goal or "Delegated work step",
            [],
            [a.step_id],
        )
    except RuntimeError:
        emit({"ok": False, "error": "notebook_step_unavailable"}, 1)
    if a.brief_file:
        brief = Path(a.brief_file).read_text(encoding="utf-8")
    else:
        brief = scribe_sink.pack_brief(
            session, a.step_id, a.executor, a.target_dir, a.task, a.acceptance
        )
    brief_path = jd / "brief.md"
    brief_path.write_text(brief, encoding="utf-8")

    personal, secrets = scan(brief + "\n" + a.target_dir)
    if a.personal:
        personal.insert(0, "flag:personal")
    reasons = personal + secrets
    executor = a.executor
    if executor == "auto":
        if reasons:
            executor = "pi"
            reasons.append("route:pi_local_only")
        elif a.heavy_code:
            cloud = "codex" if a.prefer == "codex" else "claude"
            ok, why, _ = gate(brief_path, personal, secrets, a.approve_cloud)
            if ok:
                executor = cloud
                reasons += ["route:heavy_code_cloud"] + why
            else:
                executor = "pi"
                reasons += ["gate_failed_fallback_local"] + why
        else:
            executor = "pi"
            reasons.append("route:default_local")
    elif executor != "pi":
        ok, why, overridable = gate(brief_path, personal, secrets, a.approve_cloud)
        if not ok:
            for f in jd.iterdir():  # blocked: keep nothing that holds the brief
                f.unlink()
            jd.rmdir()
            emit(
                {
                    "ok": False,
                    "blocked_by_disclosure": True,
                    "approval_required": True,
                    "overridable": overridable,
                    "executor": a.executor,
                    "reason_codes": why,
                },
                3,
            )
        reasons += ["route:explicit_cloud"] + why

    if a.create_commitment_title:
        r = maakav(
            [
                "add",
                "--title",
                a.create_commitment_title,
                "--pnp-session",
                session,
                "--active-agent",
                executor,
                "--agent-status",
                "running",
                "--idempotency-key",
                f"worker-{job}-add",
            ]
        )
    else:
        r = maakav(
            [
                "update",
                a.commitment_id,
                "--pnp-session",
                session,
                "--active-agent",
                executor,
                "--agent-status",
                "running",
                "--idempotency-key",
                f"worker-{job}-start",
            ]
        )
    if not r.get("ok"):
        emit(
            {
                "ok": False,
                "error": "maakav_failed",
                "detail": str(r.get("error", ""))[:300],
            },
            1,
        )
    cid, short = r["commitment_id"], r["short_id"]

    scribe_sink.pnp_update(
        session,
        "execution_log",
        json.dumps({"step_id": a.step_id, "status": "running"}),
    )
    if executor == "pi":
        write_pi_models(jd, agent_id="pi-launch", group="")
    manifest = {
        "job_id": job,
        "commitment_id": cid,
        "short_id": short,
        "executor": executor,
        "requested_executor": a.executor,
        "argv": base_argv(executor, a.claude_model),
        "target_dir": a.target_dir,
        "pnp_session": session,
        "step_id": a.step_id,
        "notify": a.notify_whatsapp,
        "use_scribe_model": a.use_scribe_model,
        "route_reasons": reasons,
        "created_at": now(),
    }
    mpath = jd / "manifest.json"
    fanout_lease.atomic_write(mpath, json.dumps(manifest, ensure_ascii=False, indent=2))
    receipt = {
        "job_id": job,
        "commitment_id": cid,
        "short_id": short,
        "executor": executor,
        "pnp_session": session,
        "route_reasons": reasons,
        "pnp_dashboard_url": PNP_URL,
    }

    if a.background:
        flags = (
            (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
            if os.name == "nt"
            else 0
        )
        proc = subprocess.Popen(
            [sys.executable, __file__, "_run-job", str(mpath)],
            cwd=str(jd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
            start_new_session=os.name != "nt",  # stop kills the runner's process group
        )
        try:
            body = json.loads(mpath.read_text(encoding="utf-8"))
            body["runner_pid"] = proc.pid
            body["state"] = "running"
            fanout_lease.atomic_write(
                mpath, json.dumps(body, ensure_ascii=False, indent=2)
            )
        except (OSError, ValueError):
            pass
        emit({"ok": True, "launched": True, "pid": proc.pid, **receipt})
    result = run_job(mpath)
    emit(
        {
            "ok": bool(result["maakav_ok"] and result["pnp_ok"]),
            "launched": True,
            **receipt,
            **result,
        }
    )


def read_jobs(root=None, *, now_s=None, alive=None):
    """Census of job manifests.

    An unreadable manifest is counted. The census is then a lower bound: those
    jobs exist and this list does not include them. A lease whose owner is gone
    is ``dead``. A lease whose heartbeat expired is ``stale``. Neither stays
    ``running``.
    """
    root = Path(root) if root is not None else jobs_dir()
    moment = _wall() if now_s is None else float(now_s)
    alive = pi_rpc.pid_alive if alive is None else alive
    jobs = []
    unreadable = 0
    if root.is_dir():
        for dirpath, _dirs, filenames in os.walk(root):
            if "manifest.json" not in filenames:
                continue
            directory = Path(dirpath)
            try:
                manifest = json.loads(
                    (directory / "manifest.json").read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                unreadable += 1
                continue
            if not isinstance(manifest, dict):
                unreadable += 1
                continue
            result = _read_json(directory / "result.json")
            lease = _read_json(directory / "lease.json")
            state = _job_state(manifest, result, lease, moment, alive)
            # A detached runner can publish its atomic result and exit while
            # the OS checks the PID. Prefer the final receipt in this same poll.
            if state == "dead" and not result and manifest.get("runner_pid"):
                result = _read_json(directory / "result.json")
                if result and result.get("status"):
                    state = str(result["status"])
            row = {**manifest, **(result or {})}
            row["state"] = state
            row["job_dir"] = str(directory)
            jobs.append(row)
    jobs.sort(key=lambda item: str(item.get("job_id") or item.get("member") or ""))
    census = {
        "unreadable_manifests": unreadable,
        "lower_bound": unreadable > 0,
        "job_count": len(jobs),
    }
    return jobs, census


def cmd_status(a):
    jobs, census = read_jobs()
    matched = [
        j for j in jobs if str(j.get("commitment_id", "")).startswith(a.commitment_id)
    ]
    emit({"ok": True, "jobs": matched, **census})


def cmd_list(_a):
    jobs, census = read_jobs()
    emit({"ok": True, "jobs": jobs, **census})


def cmd_run_job(a):
    try:
        result = run_job(a.manifest)
    except (
        Exception
    ) as e:  # a crashed runner must not leave the job looking "running" forever
        jd = Path(a.manifest).parent
        result = {
            "job_id": jd.name,
            "exit_code": -2,
            "status": "failed",
            "tail": f"runner error: {type(e).__name__}",
            "finished_at": now(),
            "maakav_ok": False,
            "pnp_ok": False,
            "notify_ok": None,
        }
        emit_terminal(jd, "failed", attempt=1, extra=result)
        if not (jd / "result.json").is_file():  # it crashed after claiming the job
            fanout_lease.atomic_write(
                jd / "result.json", json.dumps(result, ensure_ascii=False, indent=2)
            )
        result = _existing_result(jd, result)
    emit(result)


PI_TOOLS = "read,edit,write,bash"
_MEMBER_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_OUTCOME_LOCK = threading.Lock()
_CLOUD_ENV = {
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "XAI_API_KEY",
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
    "COHERE_API_KEY",
    "TOGETHER_API_KEY",
    "FIREWORKS_API_KEY",
    "DEEPSEEK_API_KEY",
    "PERPLEXITY_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "NVIDIA_API_KEY",
    "CEREBRAS_API_KEY",
    "ZAI_API_KEY",
    "KIMI_API_KEY",
}
_CLOUD_PREFIXES = (
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_API",
    "XAI_",
    "OPENROUTER_",
    "GROQ_",
    "MISTRAL_",
    "COHERE_",
    "AZURE_OPENAI_",
    "DEEPSEEK_",
    "PERPLEXITY_",
)
_KEEP_ENV = {"IMPERIUM_API_KEY", "ROUTER_API_KEY", "IMPERIUM_URL", "IMPERIUM_REPO"}


def imperium_root():
    """Router origin. A trailing ``/v1`` belongs to the OpenAI prefix, not the fleet API."""
    root = os.environ.get("IMPERIUM_URL", "http://127.0.0.1:9000").strip().rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3].rstrip("/")
    return root


def pi_base_url():
    return imperium_root() + "/harnesses/pi/v1"


def fanout_ttl(requested):
    """Short reservation TTL. The dispatcher refreshes it while the workers live."""
    try:
        ttl = int(requested)
    except (TypeError, ValueError):
        ttl = FANOUT_TTL_S
    if ttl < 30:
        ttl = 30
    return min(ttl, 86400)


def pi_worker_env(source, agent_dir):
    """Child env for a local Pi process. Cloud provider keys are removed."""
    env = {}
    for key, value in source.items():
        if key in _KEEP_ENV:
            env[key] = value
            continue
        if key in _CLOUD_ENV or key.startswith(_CLOUD_PREFIXES):
            continue
        env[key] = value
    if not env.get("ROUTER_API_KEY"):
        env["ROUTER_API_KEY"] = env.get("IMPERIUM_API_KEY") or "local"
    env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    return env


def write_pi_models(agent_dir, *, agent_id, group, context_window=None):
    model = {"id": "local", "name": "Imperium"}
    if context_window:
        model["contextWindow"] = int(context_window)
    headers = {"x-agent-id": agent_id}
    if group:
        headers["x-parallel-group"] = group
    payload = {
        "providers": {
            "imperium": {
                "baseUrl": pi_base_url(),
                "api": "openai-completions",
                "apiKey": "${ROUTER_API_KEY}",
                "headers": headers,
                "models": [model],
            }
        }
    }
    path = Path(agent_dir) / "models.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload


class FanoutError(Exception):
    def __init__(self, code, message=None):
        self.code = code
        self.message = message or code
        super().__init__(self.message)


def _router_json(method, path, body, group, timeout=30):
    base = imperium_root()
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "x-agent-id": "hermes",
        "x-parallel-group": group,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    key = os.environ.get("IMPERIUM_API_KEY")
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(
        base + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if method == "DELETE" and exc.code == 404:
            return {"ok": True, "released": False}
        raise FanoutError("reservation_failed") from None


REFRESH_HTTP_S = 5


def _default_reserve(group, members, ttl):
    return _router_json(
        "POST",
        "/fleet/capacity/reservations",
        {"group": group, "members": members, "ttl_seconds": ttl},
        group,
        timeout=REFRESH_HTTP_S,
    )


def _default_release(group, member):
    _router_json(
        "DELETE", f"/fleet/capacity/reservations/{group}/{member}", None, group
    )


def _pi_prefix():
    raw = os.environ.get("WORKER_PI_PREFIX")
    if raw:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            return [str(item) for item in parsed]
    return ["pi"]


def _default_capacity(group):
    def fetch():
        return _router_json("GET", "/fleet/capacity", None, group, timeout=10)

    return fetch


def _default_fanout_spawn(argv, env, cwd):
    """Speak Pi's RPC mode. The brief is the prompt record, not an argv token."""
    folder = Path(cwd)
    brief = folder / "brief.md"
    text = (
        brief.read_text(encoding="utf-8")
        if brief.is_file()
        else "Execute the task brief.\n"
    )
    if not text.endswith("\n"):
        text += "\n"
    text += "Execute the task brief above.\n"
    lease_path = folder / "lease.json"

    def started(session, path=lease_path):
        touch_lease(path, worker_pid=session.proc.pid, owner_pid=os.getpid())

    return pi_rpc.run_prompt(
        argv,
        env,
        cwd,
        text,
        timeout=TIMEOUT_S,
        control_dir=folder,
        on_session=started,
        beat=_lease_beater(lease_path),
    )


def _recover_around(root, release, alive):
    moment = _wall()
    found = []
    seen = set()
    candidates = [root, root.parent, jobs_dir() / "fanout"]
    for candidate in candidates:
        key = str(candidate)
        if key in seen or not candidate.is_dir():
            continue
        seen.add(key)
        found.extend(
            recover_stale_leases(candidate, now_s=moment, release=release, alive=alive)
        )
    return found


_DONE_STATES = {"cancelled", "done", "failed", "dead", "stale", "blocked"}
_REUSE_FILES = (
    "terminal.json",
    "result.json",
    "stop.request",
    "steer.json",
    "follow_up.json",
    "steer.jsonl",
    "follow_up.jsonl",
)


def _member_active(directory) -> bool:
    """False once this member has been stopped, finished, or released."""
    directory = Path(directory)
    if (directory / "stop.request").is_file() or (
        directory / "terminal.json"
    ).is_file():
        return False
    if (directory / "result.json").is_file():
        return False
    lease = _read_json(directory / "lease.json")
    if isinstance(lease, dict) and lease.get("released"):
        return False
    manifest = _read_json(directory / "manifest.json")
    state = manifest.get("state") if isinstance(manifest, dict) else None
    return state not in _DONE_STATES


def _reset_member(directory) -> None:
    """Drop the previous run's terminal files so the group can be used again."""
    directory = Path(directory)
    if not directory.is_dir():
        return
    for name in _REUSE_FILES:
        path = directory / name
        if path.is_file():
            path.unlink()
    lease = directory / "lease.json"
    if lease.is_file():
        lease.unlink()
    manifest_path = directory / "manifest.json"
    manifest = _read_json(manifest_path)
    if isinstance(manifest, dict):
        manifest["state"] = "waiting"
        manifest["attempt"] = 1
        fanout_lease.atomic_write(
            manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2)
        )


_GROUP_GUARD = threading.Lock()
_GROUP_OWNERS: dict[str, int] = {}


def _acquire_group(root):
    """One live dispatcher per fanout group. A dead owner's lock is replaced."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    key = str(root.resolve())
    with _GROUP_GUARD:
        owner = _GROUP_OWNERS.get(key)
        if owner is not None and owner != threading.get_ident():
            raise FanoutError(
                "group_busy",
                "That fanout group is already running.",
            )
        _GROUP_OWNERS[key] = threading.get_ident()
    try:
        return _acquire_group_file(root)
    except Exception:
        with _GROUP_GUARD:
            if _GROUP_OWNERS.get(key) == threading.get_ident():
                _GROUP_OWNERS.pop(key, None)
        raise


def _acquire_group_file(root):
    lock = root / ".fanout.lock"
    for _attempt in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            info = _read_json(lock) or {}
            owner = info.get("owner_pid")
            if owner and pi_rpc.pid_alive(owner) and int(owner) != os.getpid():
                raise FanoutError(
                    "group_busy",
                    "That fanout group is already running.",
                )
            try:
                lock.unlink()
            except OSError:
                raise FanoutError(
                    "group_busy",
                    "That fanout group is already running.",
                ) from None
            continue
        os.write(fd, (json.dumps({"owner_pid": os.getpid()}) + "\n").encode("utf-8"))
        os.close(fd)
        return lock
    raise FanoutError("group_busy", "That fanout group is already running.")


def _release_group(lock) -> None:
    if lock is not None:
        info = _read_json(lock) or {}
        if info.get("owner_pid") in (None, os.getpid()):
            try:
                Path(lock).unlink()
            except OSError:
                pass
        key = str(Path(lock).parent.resolve())
    else:
        key = None
    if key is None:
        return
    with _GROUP_GUARD:
        if _GROUP_OWNERS.get(key) == threading.get_ident():
            _GROUP_OWNERS.pop(key, None)


def _tracker_cancelled(manifest, *, session, step) -> None:
    """Tell the tracker and Pen & Paper that this job was cancelled."""
    if not isinstance(manifest, dict):
        return
    cid = manifest.get("commitment_id")
    job = manifest.get("job_id") or step
    if cid:
        try:
            maakav(
                [
                    "update",
                    cid,
                    "--agent-status",
                    "cancelled",
                    "--idempotency-key",
                    f"worker-{job}-cancel",
                ]
            )
        except Exception:
            pass
    if session:
        try:
            with _OUTCOME_LOCK:
                scribe_sink.record_worker_outcome(
                    session,
                    step,
                    manifest.get("executor") or "pi",
                    "cancelled",
                    "cancelled",
                    [f"job {job}"],
                    blockers="cancelled",
                )
        except Exception:
            pass


def _write_member_manifest(
    directory, group, member, *, state, attempt, max_attempts, argv
):
    path = directory / "manifest.json"
    body = {
        "job_id": f"{group}-{member}",
        "group": group,
        "member": member,
        "executor": "pi",
        "state": state,
        "attempt": attempt,
        "max_attempts": max_attempts,
        "argv": argv,
        "created_at": now(),
    }
    fanout_lease.atomic_write(path, json.dumps(body, ensure_ascii=False, indent=2))
    return body


def run_fanout(
    group,
    pages,
    *,
    tools=PI_TOOLS,
    brief_dir=None,
    sys_file=None,
    ttl=None,
    jobs_root=None,
    reserve=None,
    release=None,
    spawn=None,
    refresh_s=None,
    capacity=None,
    before=None,
    wait_s=None,
    sleep=None,
    clock=None,
    max_attempts=1,
    alive=None,
):
    """Gate on capacity, reserve B(N), run isolated Pi pages, then release."""
    started = time.perf_counter_ns()
    if not _MEMBER_NAME.fullmatch(group or ""):
        raise FanoutError("invalid_group")
    members = []
    for page in pages:
        name = str(page).strip()
        if not _MEMBER_NAME.fullmatch(name):
            raise FanoutError("invalid_member")
        if name not in members:
            members.append(name)
    if not members:
        raise FanoutError("pages_required")
    ttl = fanout_ttl(FANOUT_TTL_S if ttl is None else ttl)
    attempts = max(1, int(max_attempts))
    reserve = reserve or _default_reserve
    release = release or _default_release
    spawn = spawn or _default_fanout_spawn
    alive = pi_rpc.pid_alive if alive is None else alive
    root = Path(jobs_root) if jobs_root else jobs_dir() / "fanout" / group
    root.mkdir(parents=True, exist_ok=True)
    group_lock = _acquire_group(root)
    for member in members:
        _reset_member(root / member)
    pause = sleep or time.sleep
    ticks = clock or time.monotonic
    wait = 120 if wait_s is None else wait_s
    fetch = capacity or _default_capacity(group)
    hook = before or before_fanout
    reserve_started = False
    released = []
    stop_refresh = threading.Event()
    refresh_lock = threading.Lock()
    refresher = None

    def _mark_waiting(_message):
        for member in members:
            directory = root / member
            directory.mkdir(parents=True, exist_ok=True)
            if not (directory / "manifest.json").is_file():
                _write_member_manifest(
                    directory,
                    group,
                    member,
                    state="waiting",
                    attempt=1,
                    max_attempts=attempts,
                    argv=[],
                )

    try:
        _recover_around(root, release, alive)
        try:
            fanout_lease.wait_for_capacity(
                fetch,
                hook,
                len(members),
                wait,
                pause,
                ticks,
                on_wait=_mark_waiting,
            )
        except fanout_lease.CapacityDenied as denied:
            for member in members:
                directory = root / member
                if (directory / "manifest.json").is_file():
                    emit_terminal(
                        directory, "cancelled", attempt=1, extra={"reason": "capacity"}
                    )
            raise FanoutError("capacity_refused", denied.message) from None
        live = [member for member in members if _member_active(root / member)]
        if not live:
            for member in members:
                directory = root / member
                if (directory / "manifest.json").is_file() and not (
                    directory / "terminal.json"
                ).is_file():
                    emit_terminal(
                        directory, "cancelled", attempt=1, extra={"reason": "stop"}
                    )
            raise FanoutError(
                "cancelled",
                "The fanout was stopped before it reserved capacity.",
            )
        members = live
        reserve_started = True
        reserving = time.perf_counter_ns()
        payload = reserve(group, members, ttl)
        reserved = time.perf_counter_ns()
        budget = payload.get("context_budget") if isinstance(payload, dict) else None
        if not isinstance(budget, int) or budget <= 0:
            raise FanoutError("context_budget_unavailable")
        interval = refresh_s if refresh_s is not None else min(30, max(5, ttl // 4))

        def _refresh():
            while not stop_refresh.wait(interval):
                with refresh_lock:
                    if stop_refresh.is_set():
                        return
                    moment = _wall()
                    live = [
                        member for member in members if _member_active(root / member)
                    ]
                    if not live:
                        continue
                    for member in live:
                        touch_lease(
                            root / member / "lease.json",
                            heartbeat_at=moment,
                            owner_pid=os.getpid(),
                        )
                    try:
                        reserve(group, live, ttl)
                    except Exception:
                        continue
                    try:
                        recover_stale_leases(
                            root, now_s=moment, release=release, alive=alive
                        )
                    except Exception:
                        continue

        if interval and interval > 0:
            refresher = threading.Thread(target=_refresh, daemon=True)
            refresher.start()

        sys_text = (
            Path(sys_file).read_text(encoding="utf-8")
            if sys_file
            else "Work only inside the attached brief.\n"
        )
        brief_root = Path(brief_dir) if brief_dir else None
        opening = time.perf_counter_ns()
        # Only a newly admitted run under the group lock can reopen its pages.
        scribe_sink.init_work_page(group, group, "Pi fanout", [], members, restart=True)
        opened = time.perf_counter_ns()
        jobs = []
        for member in members:
            agent_dir = root / member
            agent_dir.mkdir(parents=True, exist_ok=True)
            source = brief_root / f"{member}.md" if brief_root else None
            brief = (
                source.read_text(encoding="utf-8")
                if source is not None and source.is_file()
                else f"Page: {member}\n"
            )
            brief_path = agent_dir / "brief.md"
            sys_path = agent_dir / "sys.md"
            brief_path.write_text(brief, encoding="utf-8")
            sys_path.write_text(sys_text, encoding="utf-8")
            personal, secrets = scan(brief + "\n" + sys_text)
            allowed, reasons, _over = gate(brief_path, personal, secrets, False)
            # Fanout is the local path. scan and gate still run: a cloud executor
            # is never selected, and a blocked cloud verdict stays on this Pi.
            if not allowed and (secrets or personal):
                reasons = list(reasons) + ["route:pi_local_only"]
            write_pi_models(
                agent_dir,
                agent_id=f"pi-{member}",
                group=group,
                context_window=budget,
            )
            argv = [
                *_pi_prefix(),
                "--provider",
                "imperium",
                "--model",
                "local",
                "--mode",
                "rpc",
                "--no-session",
                "-ne",
                "--tools",
                tools,
                "--append-system-prompt",
                str(sys_path),
            ]
            _write_member_manifest(
                agent_dir,
                group,
                member,
                state="running",
                attempt=1,
                max_attempts=attempts,
                argv=argv,
            )
            write_lease(
                agent_dir / "lease.json",
                group=group,
                member=member,
                owner_pid=os.getpid(),
                attempt=1,
                now_s=_wall(),
                ttl=ttl,
            )
            jobs.append(
                {
                    "member": member,
                    "agent_dir": agent_dir,
                    "max_attempts": attempts,
                    "reasons": reasons,
                    "cloud_allowed": allowed,
                    "argv": argv,
                    "env": pi_worker_env(os.environ, agent_dir),
                    "cwd": str(agent_dir),
                }
            )

        def _run_one(job):
            worker_start = time.perf_counter_ns()
            code, output, status, attempt = 1, "", "failed", 1
            for attempt in range(1, job["max_attempts"] + 1):
                if (job["agent_dir"] / "stop.request").is_file():
                    code, output, status = -15, "cancelled", "cancelled"
                    break
                manifest = _read_json(job["agent_dir"] / "manifest.json") or {}
                manifest["state"] = "running"
                manifest["attempt"] = attempt
                fanout_lease.atomic_write(
                    job["agent_dir"] / "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                )
                touch_lease(
                    job["agent_dir"] / "lease.json",
                    attempt=attempt,
                    heartbeat_at=_wall(),
                    owner_pid=os.getpid(),
                )
                try:
                    code, output = spawn(job["argv"], job["env"], job["cwd"])
                except Exception:
                    code, output = 127, "worker did not start"
                if code == -15:
                    status = "cancelled"
                    break
                if code == 0:
                    status = "done"
                    break
                if attempt < job["max_attempts"]:
                    manifest["state"] = "waiting"
                    manifest["attempt"] = attempt + 1
                    fanout_lease.atomic_write(
                        job["agent_dir"] / "manifest.json",
                        json.dumps(manifest, ensure_ascii=False, indent=2),
                    )
                    continue
                status = "failed"
            worker_end = time.perf_counter_ns()
            if status == "done" and any(
                line.lstrip().startswith("BLOCKED:")
                for line in (output or "").splitlines()
            ):
                status = "blocked"
            summary = redact(output or "")[:300] or status
            wrote = emit_terminal(
                job["agent_dir"],
                status,
                attempt=attempt,
                extra={"exit_code": code, "tail": summary},
            )
            pnp_ok = False
            if wrote:
                try:
                    with _OUTCOME_LOCK:
                        rec = scribe_sink.record_worker_outcome(
                            group,
                            job["member"],
                            "pi",
                            status,
                            summary,
                            [f"page {job['member']}"],
                            blockers="" if status == "done" else summary,
                        )
                    pnp_ok = bool(rec["ok"])
                except Exception:
                    pnp_ok = False
            return {
                "member": job["member"],
                "work_ms": (worker_end - worker_start) / 1e6,
                "record_ms": (time.perf_counter_ns() - worker_end) / 1e6,
                "status": status,
                "exit_code": code,
                "attempt": attempt,
                "pnp_ok": pnp_ok,
                "agent_dir": str(job["agent_dir"]),
                "reason_codes": job.get("reasons") or [],
                "cloud_allowed": job.get("cloud_allowed", False),
                "terminal": wrote,
            }

        prepared = time.perf_counter_ns()
        with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
            workers = list(pool.map(_run_one, jobs))
        finished = time.perf_counter_ns()
        result = {
            "ok": all(item["status"] == "done" and item["pnp_ok"] for item in workers),
            "group": group,
            "context_budget": budget,
            "n_eff": payload.get("n_eff"),
            "ttl_seconds": ttl,
            "workers": workers,
            "released": released,
        }
    finally:
        stop_refresh.set()
        with refresh_lock:
            pass
        if refresher is not None:
            refresher.join(timeout=REFRESH_HTTP_S + 1)
        if reserve_started:
            for member in members:
                try:
                    release(group, member)
                    released.append(member)
                except Exception:
                    pass
                touch_lease(root / member / "lease.json", released=True)
        _release_group(group_lock)

    ended = time.perf_counter_ns()
    # Elapsed intervals partition wall time. Per-worker intervals overlap.
    result["timings_ms"] = {
        "admission": (reserving - started) / 1e6,
        "reserve": (reserved - reserving) / 1e6,
        "prepare": (prepared - reserved - (opened - opening)) / 1e6,
        "notebook": (opened - opening) / 1e6,
        "parallel": (finished - prepared) / 1e6,
        "release": (ended - finished) / 1e6,
        "total": (ended - started) / 1e6,
    }
    return result


def stop_member(group, member, *, jobs_root=None, release=None, kill=None):
    """Abort one worker, kill its process tree, and drop its reservation."""
    if not _MEMBER_NAME.fullmatch(group or "") or not _MEMBER_NAME.fullmatch(
        member or ""
    ):
        raise FanoutError("invalid_member", "The group and member names are not valid.")
    root = Path(jobs_root) if jobs_root else jobs_dir() / "fanout" / group
    directory = root / member
    if not directory.is_dir():
        raise FanoutError(
            "worker_not_found", "No fanout worker matches that group and member."
        )
    if (directory / "terminal.json").is_file() or (directory / "result.json").is_file():
        return {
            "ok": True,
            "status": "cancelled",
            "group": group,
            "member": member,
            "released": True,
            "terminal": False,
        }
    (directory / "stop.request").write_text("stop\n", encoding="utf-8")
    lease = _read_json(directory / "lease.json") or {}
    killer = kill or pi_rpc.kill_process_tree
    worker_pid = lease.get("worker_pid")
    # Let the dispatcher send abort before the tree is killed.
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not (directory / "terminal.json").is_file():
        if worker_pid and not pi_rpc.pid_alive(worker_pid):
            break
        time.sleep(0.05)
    if worker_pid and not (directory / "terminal.json").is_file():
        if not (directory / "result.json").is_file():
            killer(worker_pid)
    releaser = release or _default_release
    try:
        releaser(group, member)
    except Exception:
        pass
    touch_lease(directory / "lease.json", released=True)
    manifest = _read_json(directory / "manifest.json") or {
        "executor": "pi",
        "member": member,
        "job_id": f"{group}-{member}",
    }
    wrote = emit_terminal(
        directory,
        "cancelled",
        attempt=int(lease.get("attempt") or manifest.get("attempt") or 1),
        extra={"reason": "stop"},
    )
    if wrote:
        _tracker_cancelled(manifest, session=group, step=member)
    return {
        "ok": True,
        "status": "cancelled",
        "group": group,
        "member": member,
        "released": True,
        "terminal": wrote,
    }


def queue_control(group, member, kind, message, *, jobs_root=None):
    if kind not in {"steer", "follow_up"}:
        raise FanoutError("invalid_control", "Control must be steer or follow_up.")
    if not isinstance(message, str) or not message.strip():
        raise FanoutError("message_required", "A steer or follow-up needs a message.")
    root = Path(jobs_root) if jobs_root else jobs_dir() / "fanout" / group
    directory = root / member
    if not directory.is_dir():
        raise FanoutError(
            "worker_not_found", "No fanout worker matches that group and member."
        )
    name = "steer.jsonl" if kind == "steer" else "follow_up.jsonl"
    path = directory / name
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"message": message}) + "\n")
    return {"ok": True, "queued": kind, "group": group, "member": member}


def _handoff_advice(workload):
    import handoff_policy

    def fetch(path):
        return _router_json("GET", path, None, "advice", timeout=2)

    return handoff_policy.advise(
        workload, jobs_dir().parent / "handoff-evidence", fetch, fanout_lease.assess_capacity
    )


def cmd_advise(a):
    emit(_handoff_advice(a.workload))


def cmd_fanout(a):
    pages = [part.strip() for part in a.pages.split(",") if part.strip()]
    try:
        result = run_fanout(
            a.group,
            pages,
            tools=a.tools,
            brief_dir=a.brief_dir,
            sys_file=a.sys_file,
            ttl=a.ttl,
            wait_s=a.capacity_wait,
            max_attempts=a.max_attempts,
        )
    except FanoutError as exc:
        emit({"ok": False, "error": exc.code, "message": exc.message}, 1)
    emit(result)


def cmd_stop(a):
    try:
        if a.job_id:
            jobs, _census = read_jobs()
            match = next(
                (item for item in jobs if item.get("job_id") == a.job_id), None
            )
            if match is None or not match.get("job_dir"):
                raise FanoutError("worker_not_found", "No job matches that id.")
            directory = Path(match["job_dir"])
            manifest = _read_json(directory / "manifest.json") or match
            existing = _read_json(directory / "terminal.json") or _read_json(
                directory / "result.json"
            )
            ended = existing.get("status") if isinstance(existing, dict) else None
            if ended and ended != "cancelled":
                result = {
                    "ok": True,
                    "status": ended,
                    "job_id": a.job_id,
                    "terminal": False,
                }
            else:
                if ended is None:
                    (directory / "stop.request").write_text("stop\n", encoding="utf-8")
                    lease = _read_json(directory / "lease.json") or {}
                    pid = lease.get("worker_pid") or match.get("runner_pid")
                    deadline = time.monotonic() + 2
                    while (
                        time.monotonic() < deadline
                        and not (directory / "terminal.json").is_file()
                    ):
                        if pid and not pi_rpc.pid_alive(pid):
                            break
                        time.sleep(0.05)
                    if (
                        pid
                        and not (directory / "terminal.json").is_file()
                        and not (directory / "result.json").is_file()
                    ):
                        pi_rpc.kill_process_tree(pid)
                else:
                    lease = _read_json(directory / "lease.json") or {}
                wrote = emit_terminal(
                    directory,
                    "cancelled",
                    attempt=int(
                        (lease or {}).get("attempt") or manifest.get("attempt") or 1
                    ),
                )
                _tracker_cancelled(
                    manifest,
                    session=manifest.get("pnp_session") or manifest.get("group"),
                    step=manifest.get("step_id") or manifest.get("member") or "s1",
                )
                result = {
                    "ok": True,
                    "status": "cancelled",
                    "job_id": a.job_id,
                    "terminal": wrote,
                }
        else:
            result = stop_member(a.group, a.member)
    except FanoutError as exc:
        emit({"ok": False, "error": exc.code, "message": exc.message}, 1)
    emit(result)


def cmd_steer(a):
    try:
        result = queue_control(a.group, a.member, "steer", a.message)
    except FanoutError as exc:
        emit({"ok": False, "error": exc.code, "message": exc.message}, 1)
    emit(result)


def cmd_follow(a):
    try:
        result = queue_control(a.group, a.member, "follow_up", a.message)
    except FanoutError as exc:
        emit({"ok": False, "error": exc.code, "message": exc.message}, 1)
    emit(result)


def build_parser():
    p = argparse.ArgumentParser(prog="worker_dispatch.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    lp = sub.add_parser("launch")
    lp.add_argument(
        "--executor", choices=["auto", "pi", "claude", "codex"], default="auto"
    )
    lp.add_argument("--prefer", choices=["claude", "codex"], default="claude")
    lp.add_argument("--claude-model", choices=["opus", "sonnet"], default="opus")
    lp.add_argument("--brief-file")
    lp.add_argument("--task")
    lp.add_argument("--acceptance")
    lp.add_argument("--target-dir", required=True)
    lp.add_argument("--step-id", default="s1")
    lp.add_argument("--personal", action="store_true")
    lp.add_argument("--heavy-code", action="store_true")
    lp.add_argument("--approve-cloud", action="store_true")
    lp.add_argument("--commitment-id")
    lp.add_argument("--create-commitment-title")
    lp.add_argument("--pnp-session")
    lp.add_argument("--goal")
    lp.add_argument("--background", action="store_true")
    lp.add_argument("--notify-whatsapp")
    lp.add_argument("--use-scribe-model", action="store_true")
    sp = sub.add_parser("status")
    sp.add_argument("--commitment-id", required=True)
    sub.add_parser("list-jobs")
    rp = sub.add_parser("_run-job")
    rp.add_argument("manifest")
    advice = sub.add_parser("advise")
    advice.add_argument("--workload", required=True)
    fp = sub.add_parser("fanout")
    fp.add_argument("--group", required=True)
    fp.add_argument("--pages", required=True)
    fp.add_argument("--tools", default=PI_TOOLS)
    fp.add_argument("--brief-dir")
    fp.add_argument("--sys-file")
    fp.add_argument("--ttl", type=int, default=FANOUT_TTL_S)
    fp.add_argument("--capacity-wait", type=float, default=120)
    fp.add_argument("--max-attempts", type=int, default=1)
    stop = sub.add_parser("stop")
    stop.add_argument("--group")
    stop.add_argument("--member")
    stop.add_argument("--job-id")
    steer = sub.add_parser("steer")
    steer.add_argument("--group", required=True)
    steer.add_argument("--member", required=True)
    steer.add_argument("--message", required=True)
    follow = sub.add_parser("follow-up")
    follow.add_argument("--group", required=True)
    follow.add_argument("--member", required=True)
    follow.add_argument("--message", required=True)
    return p


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    a = build_parser().parse_args(argv)
    handlers = {
        "launch": cmd_launch,
        "status": cmd_status,
        "list-jobs": cmd_list,
        "_run-job": cmd_run_job,
        "advise": cmd_advise,
        "fanout": cmd_fanout,
        "stop": cmd_stop,
        "steer": cmd_steer,
        "follow-up": cmd_follow,
    }
    try:
        handlers[a.cmd](a)
    except Exception as e:
        emit({"ok": False, "error": f"{type(e).__name__}: {e}"}, 1)


if __name__ == "__main__":
    main()
