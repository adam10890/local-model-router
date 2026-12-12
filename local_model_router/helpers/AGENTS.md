# DOX contract — local_model_router/helpers

## Purpose

Orchestration and routing helper layer:
config resolution, context planning, slot management, failover chains, and
async health checks.

## Ownership

- `conf_resolver.py` — single source of truth for `llama_cpp_servers.yaml`
  resolution; env overrides must stay inside safe config roots.
- `llama_cpp_manager.py` — `BackendManager` slot orchestration + failover
  entry point (`select_slot_with_failover_async`).
- `backends/` — pluggable execution layer (`remote` is the production
  default; `docker`/`subprocess` exist for lifecycle-owning setups; docker
  SDK is an optional extra).
- `smart_router/` — failover chains + `SlotHealthChecker`.
- `context_planner.py` / `context_calculator.py` — max-feasible context
  planning for GGUF models. The planner does not cap a window at 262144
  and does not read legacy context env aliases. The utilization ratio
  lives only on the planner.
- `compute_calculator.py` — deterministic closed-form real-time solver for
  unknown compute demand `C(M, T, N)` (VRAM/RAM footprint, hybrid/MoE/SWA KV
  and recurrent state, active-expert union scaling, throughput, wall-clock
  latency, and multi-slot terminal placement). Server-agnostic and stdlib-only.
- `stale_heartbeat.py` — the one stale-heartbeat rule. Fanout leases and
  swarm terminals both use it; neither keeps a second comparison.
- `stats_tracker.py` — failover event recording.
- `compute_monitor.py` — local GPU, CPU, RAM, and active-console input age.
- `tier_observation.py` — read-only tier proposals from fresh readings,
  ready demand, and managed reservations. It does not load or stop a model.
- `workload_forecast.py` — read-only headroom range from bounded local
  workload statistics. It names a preparation step and does not run it.
- `studio_lifecycle.py` — observation of one Studio renderer attempt.
  It follows the intent-before-lease and verified-completion order from
  ImperiumStudio `studio.py`. Prompt ids are retained with the 32-attempt
  window. Terminal completion or failure closes only the matching open
  intent. `accept_event` separates delivery from learning: unknown
  attribution is delivered and stays out of the history. It does not
  import `studio.py`, take the GPU lease, or start ComfyUI.
- `studio_runner.py` — optional in-process evidence for the checkout's
  `cmd_run`, enabled with `IMPERIUM_STUDIO_CMD_RUN=1`. It stubs the
  renderer, lock, and GPU lease. The cross-process contract is
  `POST /fleet/workload-events`, not this driver.

## Local Contracts

- No Agent Zero imports. Ever.
- Keep helper behavior server-agnostic; no Windows/RTX-4090 assumptions.
  Console input age is elapsed milliseconds only. It is unknown off Windows,
  when this process is not in the verified active console session, when that
  session changes during the read, or when the forward tick arc is not
  strictly shorter than the opposite arc. That includes a last tick of 0
  against a current tick of `0xFFFFFFFF`. A verified zero and a genuine
  short rollover stay numeric. Samples are ordered by measurement time; an
  older sample that arrives late does not replace a newer one or count as
  the current reading. A promotion proposal needs three distinct fresh
  samples; a repeated cached timestamp does not add one. The five-second
  foreground yield window is an observation assumption, not the ADR 0009
  promotion budget. A workload forecast uses the same observation mode.
  Studio, game, and Hermes are the approved classes. With no signal, the
  forecast reason is `forecast_unknown`. An announced phase adds its full
  historical demand. A phase already running adds only the increase over the
  demand attributed to it; without that attribution the reason is
  `attribution_unknown` and the baseline is measured capacity. Evidence is
  three distinct completed runs inside the fresh window. Replaying one run
  does not count as three. `slot_operation_snapshot` is not a Studio phase
  source: it has no `studio_phase`, advance notice, completion time, or
  CPU/RAM/GPU/VRAM demand. Usable preparation lead stops at the first
  verified resource-pressure event in that workload and forecast window. A
  prepare forecast followed by unchanged free VRAM is a false alert. A
  finished Studio attempt is not an upcoming signal. Prompt-id dedup stays
  inside the 32-attempt window.   An event can be delivered without becoming
  a learned sample. Unknown resource attribution stays out of the history.
  A wrong field type is rejected. A completion after a recorded failure
  does not enter the history. A replayed intent for a retained failed or
  completed attempt is a duplicate and leaves the newer open intent in place.
  The helper does not prepare files or dispatch work.

## Work Guidance

- New backend adapters subclass `backends/base.py:InferenceBackend` and
  register in `backends/factory.py`; represent capabilities explicitly
  rather than pretending all backends support everything.

## Verification

- `python -m pytest tests/test_select_slot_with_failover.py tests/test_select_slot_with_failover_async.py tests/test_slot_health_checker.py tests/test_conf_resolver.py tests/test_compute_monitor.py tests/test_tier_observation.py tests/test_workload_forecast.py tests/test_compute_calculator.py -q`

## Child DOX Index

No child AGENTS.md files yet.
