# 0026. Dynamic context budget for solo Hermes and Pi fanout

Date: 2026-12-10

## Status

Proposed
Amends [0025](0025-live-capacity-admission.md)

## Context

ADR-0025 admits local work from the live llama-server pool `P` and reserves margin `M = max(5% * P, 4096)`. The GPU process stays on one hot path: `-np 3`, `--kv-unified`, and `--cache-idle-slots`. Switching that process between one slot and three slots would reload the model.

Hermes reads `n_ctx` from `/props` and `/v1/models` once its own config override is gone. Fixed launch caps (`8192`, `32768`, `131072`, `262144`, `--fit-ctx`, and a per-slot KV split) no longer describe that pool. A parallel Pi group needs a smaller window per worker so the shared KV pool is not oversubscribed. A solo Hermes session does not.

The choice stays reversible until clients depend on `POST /fleet/capacity/reservations`. Putting a fixed context cap back into the launcher would be a new decision.

## Decision

We will size the allocatable context as `B(N) = (P - M) / N_eff`.

`N_eff` is 1 when no fanout reservation is active, so solo Hermes receives `P - M`. Splitting is on only while active reservations are greater than zero. `N_eff` is then the active member count. Scale-up applies on the next read. Scale-down keeps the previous `N_eff` for `T_cool = max(2 * POLL_INTERVAL_S, 30s)`. Dropping to zero reservations returns `N_eff = 1` immediately.

`POST /fleet/capacity/reservations` stores a group, its members, and a TTL. `DELETE /fleet/capacity/reservations/{group}/{member}` removes one member. Expired rows drop out on the next read. Requests may carry `x-parallel-group` next to `x-agent-id`. While `N_eff > 1`, one request may not take more than `B(N)`. A Hermes request that exceeds `B(N)` during an active fanout is not given the solo window: admission refuses it with HTTP 429 and `capacity:wait`.

Pi fanout reserves the group, writes an isolated `PI_CODING_AGENT_DIR` for each page with `contextWindow` set to `B(N)`, runs `pi` without a CPU utility pin, records the outcome, and releases the members when it finishes.

`sleep_idle_seconds` stays off unless it is greater than `active_window_seconds` (900). `hermes_sync.restart_command` stays off unless it is set. A restart runs only when the published pool size changes, and it runs off the request-loop thread: one drain of every open request on the router (Hermes does not send `x-agent-id: hermes`), one command, one health check, and no Hermes config edit.

We rejected keeping the fixed context caps as fallbacks, because they hide the live pool. We rejected retuning `-np` when the fanout count changes, because that reloads the model. We rejected editing Hermes `config.yaml` from the router, because Hermes already reads the live window.

## Consequences

Positive: solo Hermes keeps the full allocatable window. A Pi group gets a deterministic share and an isolated process per page. Launch flags no longer invent a context size the server did not report.

Negative: until the first live `n_ctx` probe, fanout has no budget and does not start workers. Two reservations can both pass the KV check before either books tokens. Scale-down keeps the smaller split until `T_cool` elapses, so a shrinking group does not regain context at once. A Hermes request larger than `B(N)` waits with 429 while the fanout holds the split. A configured Hermes restart does not retry a failed health check, and the drain can still delay that background restart until the notice elapses.

Neutral / follow-up: confirm with `tests/test_dynamic_context.py` and `python tools/adr.py lint`. Review trigger: a second GPU pool that must not share this `N_eff`.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-10 | agent | Initial proposal |
| 0.2 | 2026-12-10 | agent | Fanout stays local and concurrent; restart leaves the event loop; a request over `B(N)` is a 429 |
