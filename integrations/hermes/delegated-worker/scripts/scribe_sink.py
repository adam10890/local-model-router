#!/usr/bin/env python3
"""scribe_sink.py: PnP work-page helpers for delegated workers.

Library functions return dicts; the CLI prints exactly one JSON object.
Scribe is optional: any Scribe failure yields None and the deterministic writes still happen.
"""

import argparse
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,120}")
DEFAULT_SCRIBE_URL = "http://127.0.0.1:9000/harnesses/scribe/v1/chat/completions"
SCRIBE_HEADERS = {
    "X-Agent-Id": "scribe",
    "X-Agent-Type": "scribe",
    "X-Priority": "low",
    "X-App-Id": "scribe",
}
SCRIBE_SYSTEM = "You are the Scribe. Summarize the worker outcome in 2-3 factual sentences. Do not invent results."
TEMPLATE_HEAD = "# Agent loop"
INTERFACE = "Work inside the provided working directory. Placeholder names only."
ADDED = "Real names, data, and wiring are attached locally after delivery."


def check_name(name):
    if not NAME_RE.fullmatch(name or ""):
        raise ValueError("invalid session name")


def pnp(*args, stdin=None):
    cmd = json.loads(os.environ.get("PNP_CMD") or '["pnp"]')
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    p = subprocess.run(
        [*cmd, "--json", *args],
        input=None if stdin is None else stdin.encode("utf-8"),
        capture_output=True,
        timeout=120,
    )
    raw = p.stdout.decode("utf-8", errors="replace")
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {"raw": raw[-400:]}
    return p.returncode == 0, data


def pnp_update(session, section, text, force=False):
    extra = ["--force"] if force else []
    ok, data = pnp(
        "session",
        "update",
        session,
        "--section",
        section,
        "--content",
        "-",
        *extra,
        stdin=text,
    )
    return ok or "duplicate_step" in json.dumps(
        data
    )  # an identical replay is already written


def _find(node, section, hits):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == section:
                hits.append(v)
            else:
                _find(v, section, hits)
    elif isinstance(node, list):
        for v in node:
            _find(v, section, hits)


def _content_strings(node, out):
    if isinstance(node, dict):
        if isinstance(node.get("content"), str):
            out.append(node["content"])
        for k, v in node.items():
            if k != "content":
                _content_strings(v, out)
    elif isinstance(node, list):
        for v in node:
            _content_strings(v, out)


def section_entries(data, section):
    """pnp read output shape is undocumented: collect every 'content' string under the section key."""
    hits = []
    _find(data, section, hits)
    out = []
    for h in hits or [data]:
        _content_strings(h, out)
    return out


def init_work_page(session_name, commitment_id, goal, facts, steps, *, restart=False):
    check_name(session_name)
    created, _ = pnp("session", "create", session_name, "--template", "agent-loop")
    if not created and not pnp("session", "status", session_name)[0]:
        raise RuntimeError("pnp session create and status both failed")
    note = f"Commitment-ID: {commitment_id}\nGoal: {goal}\nFacts:\n" + "".join(
        f"- {f}\n" for f in facts
    )
    if not pnp_update(session_name, "notes", note):
        raise RuntimeError("pnp notes write failed")
    for s in steps:
        if not pnp_update(
            session_name,
            "execution_log",
            json.dumps({"step_id": s, "status": "pending"}),
            force=restart,
        ):
            raise RuntimeError("pnp step unavailable or already terminal")
    return {"ok": True, "session": session_name, "created": created}


def pack_brief(
    session_name,
    step_id,
    target_executor,
    target_dir,
    task_instructions,
    acceptance_criteria,
):
    # step_id, target_executor and target_dir are deliberately not embedded: the brief must not identify job or machine.
    check_name(session_name)
    ctx = []
    for section in ("notes", "decisions", "findings"):
        ok, data = pnp("session", "read", session_name, "--section", section)
        if not ok:
            continue
        for text in section_entries(data, section):
            if text.lstrip().startswith(TEMPLATE_HEAD):
                continue
            for line in text.splitlines():
                line = line.strip().removeprefix("- ").strip()
                if line and not line.startswith("Commitment-ID:"):
                    ctx.append(line[:300])
    ctx = list(dict.fromkeys(ctx))[
        :40
    ]  # re-initialised sessions repeat notes; keep first occurrence
    requirements = task_instructions.strip()
    if ctx:
        requirements += "\n\nContext:\n" + "\n".join("- " + c for c in ctx)
    return (
        "content_class: generic_scaffold\n"
        "# Task brief (skeleton_only)\n\n"
        f"## requirements\n{requirements}\n\n"
        f"## interface\n{INTERFACE}\n\n"
        f"## acceptance\n{acceptance_criteria.strip()}\n\n"
        f"## added_locally\n{ADDED}\n"
    )


def call_scribe(summary):
    headers = {"Content-Type": "application/json", **SCRIBE_HEADERS}
    key = os.environ.get("IMPERIUM_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    body = {
        "model": "scribe",
        "messages": [
            {"role": "system", "content": SCRIBE_SYSTEM},
            {"role": "user", "content": summary},
        ],
        "max_tokens": 200,
        "stream": False,
        "routing": {"role": "scribe", "task_type": "documentation", "local_only": True},
    }
    req = urllib.request.Request(
        os.environ.get("SCRIBE_URL", DEFAULT_SCRIBE_URL),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ):
        return None  # no retries; HTTP 429/503, timeouts and bad JSON all skip the note
    if not isinstance(text, str) or not text.strip():
        return None
    return text.strip()


def record_worker_outcome(
    session_name,
    step_id,
    executor,
    status,
    summary,
    artifacts,
    blockers="",
    use_scribe_model=False,
):
    check_name(session_name)
    if status not in ("done", "failed", "blocked", "cancelled", "dead", "stale"):
        raise ValueError(
            "status must be done, failed, blocked, cancelled, dead or stale"
        )
    log_status = "done" if status == "done" else "failed"
    log_ok = pnp_update(
        session_name,
        "execution_log",
        json.dumps({"step_id": step_id, "status": log_status}),
    )
    if not log_ok:
        return {"ok": False, "execution_log_ok": False, "findings_ok": False,
                "backtrack_ok": False, "scribe_used": False}
    arts = ", ".join(artifacts) if artifacts else "none"
    findings_ok = pnp_update(
        session_name,
        "findings",
        f"Worker {executor} finished step {step_id}: {status}. {summary} Artifacts: {arts}.",
    )
    backtrack_ok = True
    if status != "done":
        backtrack_ok = pnp_update(
            session_name, "backtrack", f"Step {step_id} {status}: {blockers or summary}"
        )
    scribe_text = None
    if use_scribe_model:
        scribe_text = call_scribe(
            f"Worker {executor} step {step_id} status {status}. {summary}"
        )
        if scribe_text:
            note_ok = pnp_update(
                session_name, "findings", f"Scribe note: {scribe_text}"
            )
            findings_ok = findings_ok and note_ok
    return {
        "ok": bool(log_ok and findings_ok and backtrack_ok),
        "execution_log_ok": log_ok,
        "findings_ok": findings_ok,
        "backtrack_ok": backtrack_ok,
        "scribe_used": bool(scribe_text),
    }


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="scribe_sink.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--session", required=True)
    i.add_argument("--commitment-id", required=True)
    i.add_argument("--goal", required=True)
    i.add_argument("--fact", action="append", default=[])
    i.add_argument("--step", action="append", default=None)
    b = sub.add_parser("brief")
    b.add_argument("--session", required=True)
    b.add_argument("--step-id", default="s1")
    b.add_argument("--executor", default="pi")
    b.add_argument("--target-dir", default="")
    b.add_argument("--task", required=True)
    b.add_argument("--acceptance", required=True)
    o = sub.add_parser("outcome")
    o.add_argument("--session", required=True)
    o.add_argument("--step-id", default="s1")
    o.add_argument("--executor", required=True)
    o.add_argument("--status", required=True, choices=["done", "failed", "blocked"])
    o.add_argument("--summary", required=True)
    o.add_argument("--artifact", action="append", default=[])
    o.add_argument("--blockers", default="")
    o.add_argument("--use-scribe-model", action="store_true")
    a = p.parse_args(argv)
    try:
        if a.cmd == "init":
            out = init_work_page(
                a.session, a.commitment_id, a.goal, a.fact, a.step or ["s1"]
            )
        elif a.cmd == "brief":
            out = {
                "ok": True,
                "brief": pack_brief(
                    a.session, a.step_id, a.executor, a.target_dir, a.task, a.acceptance
                ),
            }
        else:
            out = record_worker_outcome(
                a.session,
                a.step_id,
                a.executor,
                a.status,
                a.summary,
                a.artifact,
                blockers=a.blockers,
                use_scribe_model=a.use_scribe_model,
            )
    except (
        Exception
    ) as e:  # one JSON object even on failure; no secrets in these messages
        print(
            json.dumps(
                {"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False
            )
        )
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
