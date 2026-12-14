---
name: delegated-worker
version: 0.5.0
description: >
  Dispatch multi-step coding/research/debug work from chat to a privacy-gated background CLI worker (local Pi by default; Claude/Codex only after the disclosure gate), tracked in maakav (personal task tracker) and Pen & Paper.
tags: [workers, delegation, privacy, pnp, commitments]
metadata:
  hermes:
    requires_toolsets: [terminal]
---

# Delegated worker

Keep chat thin and responsive. Do not run multi-step work in the chat.

Before considering Pi fanout consult [HANDOFF.md](HANDOFF.md) and run
`python <skill-dir>/scripts/worker_dispatch.py advise --workload <class>`.
Default to solo for unknown tasks, missing evidence or any failed check.
A `review_required` result requires independent operator verification and
approval. It never authorizes automatic dispatch. Keep operator experiments
separate. A single background job is not a fanout.

For a stage change or reset, follow [Fellowship](HANDOFF.md#fellowship-resume-one-stage).
Keep the existing commitment and notebook. Check the latest verified step
before launching anything. A handoff alone never calls for parallel workers.

For an authorized new background step:

1. Create or link the commitment (`--create-commitment-title` or `--commitment-id`).
2. Launch with `worker_dispatch.py launch --background`. For a continuation,
   pass the existing `--pnp-session`, a distinct `--step-id` and a checked
   `--brief-file`. Do not relaunch a running or completed step.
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

Parallel Pi work uses `fanout`. It checks `GET /fleet/capacity` before spawning. If the model is asleep, the pool is unknown, or the group is larger than the server, it stops with a plain message. If the slots are only busy, it waits (default 120 seconds) and says what it is waiting for. It then reserves a shared context budget, gives every page its own `PI_CODING_AGENT_DIR`, and releases the reservation when the group finishes. Solo Hermes is unchanged: with no reservation it keeps the full window.

The reservation TTL is 120 seconds. The dispatcher refreshes it, and each member has a lease file (owner pid, heartbeat, attempt) beside the job. A dead owner or an expired heartbeat releases that reservation on the next scan. A dead worker with no result is `dead` or `stale`, not `running`. `list-jobs` counts unreadable manifests and marks the census as a lower bound when any were skipped.

```
python <skill-dir>/scripts/worker_dispatch.py fanout --group <job> --pages a,b,c
python <skill-dir>/scripts/worker_dispatch.py stop --group <job> --member a
python <skill-dir>/scripts/worker_dispatch.py steer --group <job> --member a --message "Look at the tests first"
```

Each worker runs `pi --mode rpc` (not a blocking `pi -p`) against `http://127.0.0.1:9000/harnesses/pi/v1` with `x-agent-id` and `x-parallel-group`. The brief is one RPC `prompt` record, not an argv token. Pi's last answer is the worker output, so a `BLOCKED:` line still marks the job blocked. `stop` sends `abort`, kills the process tree (`taskkill /T /F` on Windows), and releases the lease. A job or page that already ended is not killed, and `stop --job-id` records `cancelled` in maakav and Pen & Paper. A group name can run again once its last run ended; while that run is alive, fanout refuses the name with `group_busy`. `steer` and `follow-up` queue a message for the live turn. `contextWindow` is the budget returned by the reservation. A job has an attempt count; the default is one try, and `--max-attempts` retries a failed attempt. Every job writes one terminal record: `done`, `failed`, `blocked`, `cancelled`, `dead`, or `stale`. Outcomes go to Pen & Paper. Do not pin Pi at the CPU utility model.

Cloud keys stay off the child environment. `ROUTER_API_KEY` defaults when it is unset. `pi.cmd` is resolved with `shutil.which`.

Files: `scripts/worker_dispatch.py` (launch, fanout, stop, steer, follow-up, status, list-jobs), `scripts/pi_rpc.py` (Pi JSONL RPC), `scripts/fanout_lease.py` (leases and the capacity gate), `scripts/scribe_sink.py` (PnP work page, brief packing, outcome recording). Tests: `python -m unittest discover -s tests -v` from this folder. The tests are hermetic: they use `tests/fake_pnp.py`, `tests/fake_worker.py`, `tests/fake_pi_rpc.py` and `tests/fake_maakav.py`.

## Measuring Pi handoff

On return, `fanout` includes monotonic elapsed `timings_ms`. The non-overlapping
intervals are admission (including waiting), reserve, notebook (initial page
and steps), prepare (briefs, local checks, models and manifests), parallel
(through worker outcome recording), and release (including cleanup).
They sum to total. The workers' work_ms (startup through exit including retries)
and record_ms (including notebook lock wait) overlap. Do not sum them or
add them to total. Inspect ok, every worker status and pnp_ok, and verify
answers independently. A failed handoff is a failed sample. Exceptions before
a normal return do not have a timing payload.

For a solo comparison start the outer stopwatch before deciding how to split.
Include planning, writing source briefs, any compaction, dispatcher time,
collection, synthesis and checking the final answer. Measure return to the
original window separately. Alternate order on the same inputs. Test an
unrelated recall question during work and again after the window returns.
Verify the actual Pi pin and observed overlap. A reservation alone proves
neither. Do not enable automatic splitting on a workload without a correct,
faster result and a usable conversation.
