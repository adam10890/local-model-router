# 0027. Durable fanout leases and steerable Pi workers

Date: 2026-12-12

## Status

Proposed
Amends [0026. Dynamic context budget for solo Hermes and Pi fanout](0026-dynamic-context-fanout.md)

## Context

ADR-0026 sizes solo Hermes and a Pi fanout from the live pool, and the fanout client kept each reservation alive by refreshing an in-memory TTL of about 7500 seconds. A dead dispatcher therefore inflated `N_eff` for about two hours. `swarm_gate.py` already reaped logical terminals whose heartbeat went stale, but that reaper is off unless `conf/swarm.yaml` enables it, and `worker_dispatch.py` never called it. Pi workers were a blocking `pi -p` that could only end by exiting or by the 7200 second timeout. ADR-0017 keeps attempts, leases, and job state on the executor. Imperium stores the reservation and nothing about the task.

The reservation API (`POST` and `DELETE /fleet/capacity/reservations`, `x-agent-id`, `x-parallel-group`, and `B(N)`) stays. What changes is how long a fanout client asks to hold a member, and how the executor notices that the holder is gone. The choice stays reversible until other clients depend on the 120 second refresh.

The design is ported from Spynel (https://github.com/agent0ai/spynel), which is MIT licensed. No Spynel source was copied or translated. The Pi RPC records are Pi's own protocol (https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/rpc.md).

## Decision

We will keep fanout execution state on the executor and use one stale-heartbeat rule for both that state and swarm terminals.

1. Each fanout member has a lease file: owner pid, heartbeat time, and attempt. The TTL is 120 seconds. The dispatcher refreshes the lease and re-posts the reservation only for members that are still active. On startup and on that same refresh, a scan releases reservations whose owner process is gone. A live owner is in flight and is kept. A long gap since the previous scan is host sleep: `credit_stall` moves that live heartbeat forward so the gap is not a missed beat. `helpers/stale_heartbeat.py` is that rule. `swarm_gate.py` calls `is_stale` and `credit_stall` instead of keeping a private comparison.
2. Fanout and a Pi launch drive `pi --mode rpc`. Records are one JSON object per LF. Completion is `agent_settled`. `stop` sends `abort`, then kills the process tree (`taskkill /T /F` on Windows, the process group elsewhere). `steer` and `follow-up` queue a message on the live turn. `pi.cmd` is resolved with `shutil.which`. The child environment stays `pi_worker_env`.
3. Before `run_fanout` reserves or spawns, it reads `GET /fleet/capacity` and applies `can_admit_parallel`. An asleep model, a missing pool, or a group larger than the server fails immediately with a plain message. A busy slot waits, up to 120 seconds by default, and the message says what is busy.
4. Each job manifest has an attempt count. The default is one try. `--max-attempts` retries a non-zero exit. `waiting` and `cancelled` are real states. The winner of an exclusive `terminal.json` create is the only terminal event (`done`, `failed`, `blocked`, `cancelled`, `dead`, or `stale`).
5. `read_jobs` counts manifests it cannot read and sets `lower_bound` when the count is not zero. A lease whose owner is gone, with no result file, is `dead`. A live owner with an expired heartbeat, and no result file, is `stale`.

Rejected: keeping the 7500 second reservation so a dead dispatcher could not expire it, because that is the bug. Rejected: storing the lease in Imperium, because ADR-0017 forbids task state on the router. Rejected: a second reaper next to `swarm_gate.py`, because the two comparisons would drift. Rejected: leaving `pi -p` in place and killing it without `abort`, because Pi documents `abort` as the way to interrupt a turn.

## Consequences

Positive: a dead dispatcher drops `N_eff` within about two minutes, and a scan can drop it sooner. A worker can be interrupted and steered. Fanout does not start when the live pool cannot hold it. Status does not call a dead worker `running`, and a census says when it is short.

Negative: a dispatcher that misses its refresh loses the reservation while the worker is still up, until the next successful refresh. The 120 second wait holds the chat that launched the fanout. `stop` can kill a `pi.cmd` tree that had already exited, which is a no-op, but a wrong pid would kill the wrong tree; the pid comes from the lease written for that member. Two dispatchers refreshing one group can extend a reservation the operator meant to drop.

Neutral / follow-up: confirm with `tests/test_fanout_leases.py`, `tests/test_dynamic_context.py`, `tests/test_swarm_gate.py`, and `python tools/adr.py lint`. ADR-0025 and ADR-0026 stay Proposed: an agent does not set an ADR to Accepted. Review trigger: a second executor writing fanout leases, or a Pi release that removes `agent_settled`.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-12 | agent | Initial proposal |
| 0.2 | 2026-12-12 | agent | In-flight leases are kept; host sleep uses credit_stall; refresh skips stopped members |
