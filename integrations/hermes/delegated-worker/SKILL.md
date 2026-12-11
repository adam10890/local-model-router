---
name: delegated-worker
version: 0.3.0
description: >
  Dispatch multi-step coding/research/debug work from chat to a privacy-gated background CLI worker (local Pi by default; Claude/Codex only after the disclosure gate), tracked in maakav (personal task tracker) and Pen & Paper.
tags: [workers, delegation, privacy, pnp, commitments]
metadata:
  hermes:
    requires_toolsets: [terminal]
---

# Delegated worker

Keep chat thin and responsive. Do not run multi-step work in the chat.

For any multi-step coding, research, debugging, or repo work:

1. Create or link the commitment (`--create-commitment-title` or `--commitment-id`).
2. Launch in the background with `worker_dispatch.py launch --background`.
3. Send ONE quiet start message: `[#<short_id>] <executor> started - PnP: http://127.0.0.1:8775/`
4. Free the chat. Do not poll from chat.

Personal, maakav, and about_user work stays on pi (the router does this automatically).

If the launch receipt has `approval_required: true`, ask the user or rerun the job locally.
Pass `--approve-cloud` only after their explicit yes. When `overridable` is false (secrets), never pass it.

Never claim a worker started or finished without a verified JSON receipt: `ok: true` with `launched: true` from `launch`, and `state`/`status` from `status` or `list-jobs` for completion.

Example, start a background coding job (cloud allowed by the gate for clean briefs):

```
python <skill-dir>/scripts/worker_dispatch.py launch --background --create-commitment-title "Fix CSV parser" --target-dir <repo-path> --task "Fix the CSV parser crash on empty rows" --acceptance "Existing tests pass and empty rows are skipped" --heavy-code --notify-whatsapp <chat_id>
```

Example, check a commitment's jobs:

```
python <skill-dir>/scripts/worker_dispatch.py status --commitment-id <commitment_id>
```

## Configuration

Environment variables (all optional unless noted):

- `IMPERIUM_REPO`: router checkout used by the disclosure gate. Auto-detected when this skill sits inside the router repo (`integrations/hermes/delegated-worker`); otherwise `~/local-model-router`. If it is missing the gate fails closed and cloud executors are refused.
- `MAAKAV_PY`: path to the maakav CLI script (default `~/.hermes/skills/personal-dashboard/scripts/maakav.py`).
- `PERSONAL_DASHBOARD_REPO`: checkout path of the personal task tracker. Its full path and folder name are treated as personal markers, so briefs that mention them stay local.
- `WORKER_PERSONAL_MARKERS`: comma-separated extra local-only markers (for example project codenames). Briefs containing them never go to cloud executors.
- `WORKER_JOBS_DIR`: where job folders are kept (default `%LOCALAPPDATA%\hermes\delegated-worker\jobs`).
- `PNP_CMD`: JSON argv for the Pen & Paper CLI (default `["pnp"]`).
- `SCRIBE_URL`: Scribe harness endpoint (default `http://127.0.0.1:9000/harnesses/scribe/v1/chat/completions`).
- `IMPERIUM_API_KEY`: bearer key for the router, if it requires authentication. Never write it into a file.

Parallel Pi work uses `fanout`. It reserves a shared context budget, gives every page its own `PI_CODING_AGENT_DIR`, and releases the reservation when the group finishes. Solo Hermes is unchanged: with no reservation it keeps the full window.

```
python <skill-dir>/scripts/worker_dispatch.py fanout --group <job> --pages a,b,c
```

Each worker runs `pi -p --no-session -ne --tools read,edit,write,bash --append-system-prompt sys.md @brief.md` against `http://127.0.0.1:9000/harnesses/pi/v1` with `x-agent-id` and `x-parallel-group`. `contextWindow` is the budget returned by the reservation. Outcomes go to Pen & Paper. Do not pin Pi at the CPU utility model.

Files: `scripts/worker_dispatch.py` (launch, fanout, status, list-jobs), `scripts/scribe_sink.py` (PnP work page, brief packing, outcome recording). Tests: `python -m unittest discover -s tests -v` from this folder. The tests are hermetic: they use `tests/fake_pnp.py`, `tests/fake_worker.py` and `tests/fake_maakav.py`.
