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
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scribe_sink  # noqa: E402

MAAKAV_DEFAULT = str(Path.home() / ".hermes" / "skills" / "personal-dashboard" / "scripts" / "maakav.py")


def _local_cfg():
    try:
        return json.loads((HERE.parent / "local_config.json").read_text(encoding="utf-8"))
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
PERSONAL_MARKERS = [("about_user", "about_user"), ("personal_dashboard", "personal_workspace"),
                    ("personal-dashboard", "personal_workspace"), (".hermes", "hermes_config"),
                    ("private/", "private_dir"), ("private\\", "private_dir"), (".env", "env_file")]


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
    ("assigned_secret", re.compile(r"(?i)\b(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S{6,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
BASE_ARGV = {
    "pi": ["pi", "--provider", "lmm-coding", "--model", "utility", "-p", "--no-session"],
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
    personal = list(dict.fromkeys(f"path_marker:{name}" for marker, name in personal_markers()
                                  if marker.lower() in low))
    secrets = [f"secret_pattern:{name}" for name, rx in SECRET_PATTERNS if rx.search(text)]
    return personal, secrets


def base_argv(executor, claude_model):
    override = os.environ.get(f"WORKER_CMD_{executor.upper()}")
    if override:
        return json.loads(override)
    if executor == "claude":
        return [
            "claude", "-p", "--model", claude_model,
            "--permission-mode", "acceptEdits",
            "--disallowedTools", r"Read(*private*),Read(*.env*),Read(*.hermes\config*)",
            "--no-session-persistence",
        ]
    return list(BASE_ARGV[executor])


def maakav(args):
    p = subprocess.run([sys.executable, os.environ.get("MAAKAV_PY", MAAKAV_DEFAULT), *args],
                       capture_output=True, timeout=300)
    try:
        return json.loads(as_text(p.stdout))
    except ValueError:
        return {"ok": False, "error": f"maakav_exit_{p.returncode}"}


def disclosure(brief_path):
    repo = os.environ.get("IMPERIUM_REPO") or IMPERIUM_DEFAULT
    existing = os.environ.get("PYTHONPATH")
    env = {**os.environ, "PYTHONPATH": repo + (os.pathsep + existing if existing else "")}
    try:
        p = subprocess.run([sys.executable, "-m", "local_model_router", "disclosure", "--check", str(brief_path),
                            "--target", "other_provider", "--json"],
                           cwd=repo, env=env, capture_output=True, timeout=120)
        dec = json.loads(as_text(p.stdout) or "null")["decision"]
        return dec.get("outcome"), [str(c) for c in dec.get("reason_codes", [])]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None, []  # fail closed: caller treats None as disclosure_check_unavailable


def gate(brief_path, personal, secrets, approve):
    """Return (allowed, reason_codes, overridable). Personal, operator_data, security_surface, and secrets are never overridable."""
    outcome, codes = disclosure(brief_path)
    reasons = list(personal) + list(secrets) + codes
    if outcome is None:
        reasons.append("disclosure_check_unavailable")
    blocked = bool(personal or secrets) or outcome != "allow"
    if not blocked:
        return True, reasons, True
    if secrets or personal or any("operator_data" in c or "security_surface" in c for c in codes):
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
    pi = m["executor"] == "pi"  # pi gets the brief as an @file; claude/codex read stdin
    # pi resolves to pi.cmd, so argv passes through cmd.exe: never put brief text on the
    # command line (& | % ^ would be interpreted). Only a fixed message and our own path go there.
    cmd = argv + ["@" + str(jd / "brief.md"), "Execute the task brief in the attached file."] if pi else argv
    io = {"stdin": subprocess.DEVNULL} if pi else {"input": brief.encode("utf-8")}
    try:
        p = subprocess.run(cmd, cwd=m["target_dir"], capture_output=True, timeout=TIMEOUT_S, **io)
        rc, out = p.returncode, as_text(p.stdout) + as_text(p.stderr)
    except subprocess.TimeoutExpired as e:
        rc, out = -1, as_text(e.stdout) + as_text(e.stderr) + "\nTIMEOUT"
    except OSError as e:
        rc, out = 127, f"worker did not start: {type(e).__name__}"
    (jd / "worker.log").write_text(out, encoding="utf-8")  # raw output stays local to the job dir

    lines = [ln for ln in out.splitlines() if ln.strip()]
    blocked = next((ln.strip() for ln in lines if ln.lstrip().startswith("BLOCKED:")), None)
    status = "blocked" if blocked else ("done" if rc == 0 else "failed")
    tail = redact("\n".join(lines[-15:]))
    summary = redact(lines[-1].strip())[:300] if lines else "no output"
    blockers = redact(blocked)[:300] if blocked else (redact(" | ".join(lines[-15:]))[:500] if status == "failed" else "")

    try:
        rec = scribe_sink.record_worker_outcome(m["pnp_session"], m["step_id"], m["executor"], status, summary,
                                                [f"job {m['job_id']}"], blockers=blockers,
                                                use_scribe_model=m["use_scribe_model"])
        pnp_ok = bool(rec["ok"])
    except Exception:  # pnp trouble must not hide the worker result
        pnp_ok = False

    if status == "done":
        extra = ["--agent-status", "done", "--append-evidence", f"pnp:{m['pnp_session']}"]
    elif status == "blocked":
        extra = ["--agent-status", "blocked", "--status", "blocked", "--reason", redact(blocked)[:300]]
    else:
        extra = ["--agent-status", "failed"]
    maakav_ok = bool(maakav(["update", m["commitment_id"], *extra,
                             "--idempotency-key", f"worker-{m['job_id']}-finish"]).get("ok"))

    notify_ok = None
    if m.get("notify"):
        notify_ok = send_whatsapp(m["notify"], safe_text(f"[#{m['short_id']}] {m['executor']} {status}: {summary}"))

    result = {"job_id": m["job_id"], "exit_code": rc, "status": status, "tail": tail, "finished_at": now(),
              "maakav_ok": maakav_ok, "pnp_ok": pnp_ok, "notify_ok": notify_ok}
    (jd / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def send_whatsapp(chat, text):
    hermes = shutil.which("hermes") or "hermes"
    try:
        p = subprocess.run([hermes, "send", "-t", f"whatsapp:{chat}", text], capture_output=True, timeout=120)
        return p.returncode == 0
    except OSError:
        return False


def cmd_launch(a):
    if not (a.commitment_id or a.create_commitment_title):
        emit({"ok": False, "error": "commitment_required"}, 2)
    if not Path(a.target_dir).is_dir():
        emit({"ok": False, "error": "target_dir_not_found"}, 2)
    if not a.brief_file and (a.task is None or a.acceptance is None):
        emit({"ok": False, "error": "brief_required: give --brief-file or both --task and --acceptance"}, 2)

    job = uuid.uuid4().hex[:12]
    jd = jobs_dir() / job
    jd.mkdir(parents=True)
    session = a.pnp_session or f"worker-{job}"
    scribe_sink.init_work_page(session, a.commitment_id or "pending", a.goal or "Delegated work step", [],
                               [a.step_id])
    if a.brief_file:
        brief = Path(a.brief_file).read_text(encoding="utf-8")
    else:
        brief = scribe_sink.pack_brief(session, a.step_id, a.executor, a.target_dir, a.task, a.acceptance)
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
            emit({"ok": False, "blocked_by_disclosure": True, "approval_required": True,
                  "overridable": overridable, "executor": a.executor, "reason_codes": why}, 3)
        reasons += ["route:explicit_cloud"] + why

    if a.create_commitment_title:
        r = maakav(["add", "--title", a.create_commitment_title, "--pnp-session", session,
                    "--active-agent", executor, "--agent-status", "running",
                    "--idempotency-key", f"worker-{job}-add"])
    else:
        r = maakav(["update", a.commitment_id, "--pnp-session", session, "--active-agent", executor,
                    "--agent-status", "running", "--idempotency-key", f"worker-{job}-start"])
    if not r.get("ok"):
        emit({"ok": False, "error": "maakav_failed", "detail": str(r.get("error", ""))[:300]}, 1)
    cid, short = r["commitment_id"], r["short_id"]

    scribe_sink.pnp_update(session, "execution_log", json.dumps({"step_id": a.step_id, "status": "running"}))
    manifest = {"job_id": job, "commitment_id": cid, "short_id": short, "executor": executor,
                "requested_executor": a.executor, "argv": base_argv(executor, a.claude_model),
                "target_dir": a.target_dir, "pnp_session": session, "step_id": a.step_id,
                "notify": a.notify_whatsapp, "use_scribe_model": a.use_scribe_model,
                "route_reasons": reasons, "created_at": now()}
    mpath = jd / "manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    receipt = {"job_id": job, "commitment_id": cid, "short_id": short, "executor": executor,
               "pnp_session": session, "route_reasons": reasons, "pnp_dashboard_url": PNP_URL}

    if a.background:
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        proc = subprocess.Popen([sys.executable, __file__, "_run-job", str(mpath)], cwd=str(jd),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                close_fds=True, creationflags=flags)
        emit({"ok": True, "launched": True, "pid": proc.pid, **receipt})
    result = run_job(mpath)
    emit({"ok": bool(result["maakav_ok"] and result["pnp_ok"]), "launched": True, **receipt, **result})


def read_jobs():
    root = jobs_dir()
    jobs = []
    if not root.is_dir():
        return jobs
    for d in sorted(root.iterdir()):
        try:
            m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        r = None
        try:
            if (d / "result.json").is_file():
                r = json.loads((d / "result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            r = None
        jobs.append({**m, "state": r["status"] if r else "running", **(r or {})})
    return jobs


def cmd_status(a):
    emit({"ok": True, "jobs": [j for j in read_jobs() if str(j.get("commitment_id", "")).startswith(a.commitment_id)]})


def cmd_list(_a):
    emit({"ok": True, "jobs": read_jobs()})


def cmd_run_job(a):
    try:
        result = run_job(a.manifest)
    except Exception as e:  # a crashed runner must not leave the job looking "running" forever
        jd = Path(a.manifest).parent
        result = {"job_id": jd.name, "exit_code": -2, "status": "failed",
                  "tail": f"runner error: {type(e).__name__}", "finished_at": now(),
                  "maakav_ok": False, "pnp_ok": False, "notify_ok": None}
        (jd / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    emit(result)


def build_parser():
    p = argparse.ArgumentParser(prog="worker_dispatch.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    lp = sub.add_parser("launch")
    lp.add_argument("--executor", choices=["auto", "pi", "claude", "codex"], default="auto")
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
    return p


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    a = build_parser().parse_args(argv)
    handlers = {"launch": cmd_launch, "status": cmd_status, "list-jobs": cmd_list, "_run-job": cmd_run_job}
    try:
        handlers[a.cmd](a)
    except Exception as e:
        emit({"ok": False, "error": f"{type(e).__name__}: {e}"}, 1)


if __name__ == "__main__":
    main()
