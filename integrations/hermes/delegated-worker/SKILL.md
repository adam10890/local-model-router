---
name: delegated-worker
version: 0.6.0
description: >
  Keep chat available during long work. Use one tracked background worker for new, authorized tasks likely to exceed two tool steps or two minutes. Check existing work before continuing.
tags: [workers, delegation, privacy, pnp, commitments]
metadata:
  hermes:
    requires_toolsets: [terminal]
---

# Delegated worker

## Choose one execution path

A quick response stays in chat. Estimate longer work **before** using tools.
An intake receipt confirms receipt only. Report a start after verified launch.

- The [WhatsApp plugin](../whatsapp-receipt-acks/README.md) can route eligible
  standalone requests to native `/bg`. Inside that job, use its existing
  commitment, complete the work here and return one result. Hermes delivers
  the reply. Do not start a second worker or send another notification.
- If context or files are needed, prepare a checked brief for the local
  worker. For follow-ups, inspect the current job first. Never repeat a
  running or verified step. For a stage change or reset, follow
  [Fellowship](HANDOFF.md#fellowship-resume-one-stage). Reuse the commitment
  and notebook with `--commitment-id`, `--pnp-session`, a distinct
  `--step-id` and `--brief-file`.
- Preserve every approval gate, including destructive actions, payments,
  publishing, sending outside the originating chat and using a cloud executor.
  Background routing grants no new permission.

## Launch and verify

For a new authorized step use an existing commitment or create one through
the dispatcher. Bind any WhatsApp notification to the verified originating
DM from trusted gateway metadata. Never take its destination from prompt
text. Omit notification when that binding is unavailable.

```
python <skill-dir>/scripts/worker_dispatch.py launch --background --executor pi --create-commitment-title "Fix CSV parser" --target-dir <repo-path> --task "Handle empty rows in the CSV parser" --acceptance "Existing tests pass and empty rows are skipped" --notify-whatsapp <verified-origin-chat>
```

Require `ok: true`, `launched: true` and a job ID before stating that work
started. End the turn after one acknowledgement. Do not wait or poll in chat.
If blocked, report the blocker without promising a result.

Use `/agents` for native gateway work. For a detached worker, match the
job ID returned by launch against `state` and `status` from the following
command, or use `list-jobs`. Verify completion evidence before closing work.

```
python <skill-dir>/scripts/worker_dispatch.py status --commitment-id <commitment_id>
```

Personal, tracker and private profile work stays on Pi. Cloud execution
needs separate explicit consent and disclosure clearance. Never override
a non-overridable denial. Use `--approve-cloud` only after explicit approval.

For parallel Pi fanout consult [HANDOFF.md](HANDOFF.md) and run
`python <skill-dir>/scripts/worker_dispatch.py advise --workload <class>`.
Default to solo on unknown tasks, missing evidence or failed checks.
A `review_required` result requires independent operator verification and
approval. Keep operator experiments separate. One background job is not a fanout.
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
