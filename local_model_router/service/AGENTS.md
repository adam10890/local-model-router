# DOX contract — local_model_router/service

## Purpose

The HTTP surface: Starlette app assembly (`app.py`), shared runtime context and
helpers (`context.py`), pooled HTTP session management (`http_client.py`), split
route modules (`routes_setup.py`, `routes_fleet.py`, `routes_harnesses.py`,
`routes_orchestrator.py`, `routes_openai.py`), dry-run routing intent
(`routing_intent.py`), read-only fleet observer (`observer.py`), Fleet Manager
control plane (`fleet_manager.py`), and opt-in fleet lifecycle control
(`fleet_control.py`). Deprecated agent ticket coordination lives in
`agent_orchestrator.py` (gated by `IMPERIUM_ENABLE_LEGACY_ORCHESTRATOR`). Entry
point: `__main__.py` (`python -m local_model_router`).

## Ownership

- `app.py` assembles `create_app()`, `lifespan()`, and compatibility
  re-exports for monkeypatch hooks.
- `context.py` owns `RouterContext`, auth/origin/setup wrappers, `Sunset`
  deprecation headers, and shared OpenAI/routing helper functions.
- `http_client.py` owns `SharedHttpClient` (one pooled `aiohttp.ClientSession`
  per event loop with transparent monkeypatch fallback).
- `routes_setup.py`, `routes_fleet.py`, `routes_harnesses.py`,
  `routes_orchestrator.py`, and `routes_openai.py` own their respective HTTP
  route handlers.
- `openapi_spec.py` generates the OpenAPI `3.1.0` schema served at protected
  `GET /openapi.json`.
- `sse_usage.py` owns bounded passive SSE token-usage extraction for local and
  upstream streaming responses without storing content or prompts.
- `hermes_model_watcher.py` manages single-GPU slot swaps and opt-in bounded
  swap waiting (`IMPERIUM_SWAP_WAIT_SECONDS`).
  The newest recent interactive Hermes session chooses the model. `cron`,
  `kanban` and `subagent` sessions choose only when no interactive one is eligible.
- `harness_triggers.py` owns the in-memory `HarnessTriggerController` and
  `conf/triggers.yaml` policy (`GET /fleet/triggers`, `POST /fleet/triggers/event`).
- `routing_intent.py` owns the Agent Client Contract schema and policy.
- `observer.py` owns read-only fleet views; it never mutates state.
- `fleet_manager.py` owns agent identity, per-slot admission queues, SQLite state.
- `capacity.py` owns the live llama-server capacity poller, EWMA trackers,
  Pi fanout context reservations, and the pure parallel / CPU-overflow /
  GPU-swap decision. Speed and CPU overflow checks are shadow-only at
  admission. Keep KV, slot capacity, swaps, pins and fanout holds authoritative.
  GET /fleet/capacity exposes process-local shadow counters by priority.
  Match cache_n only to its live request, never persist prompt content.
- `hermes_sync.py` owns the optional Hermes restart when the published
  context pool changes. It does not edit Hermes config files.
- `fleet_control.py` owns the opt-in start/stop facade over
  `helpers/llama_cpp_manager.BackendManager`.
- `readiness.py` turns setup, runtime, model, and fleet state into the stable
  Simple-dashboard status and next-action contract.
- `agent_library.py` owns the safe built-in agent catalog and self-routed
  Pydantic AI runner.
- `agent_orchestrator.py` owns observe-first plan/ticket state, workspace
  packets, DOX chain snapshots, and wake markers. It must not launch
  containers or edit `AGENTS.md` files directly.
- `swarm_gate.py` owns the opt-in swarm terminal registry. It grants a
  logical slot; it does not choose the sub-agent's task or spawn a process.
  Heartbeat expiry is `helpers/stale_heartbeat.py`, the same rule the
  executor uses for fanout leases.

## Local Contracts

- `POST /routing/request` is dry-run intent routing.
- `GET /agents` exposes only public metadata for the built-in catalog;
  `POST /agents/{id}/runs` calls this service's `/v1/chat/completions` endpoint
  asynchronously. It must pass configured role/task/local-only intent through
  the normal routing path and must never expose or telemetry-store prompts.
- `GET /routing/models`, `GET /routing/models/{id}`,
  `GET /routing/evaluations`, and `GET /routing/analytics` are safe
  discovery/telemetry surfaces. They must never return API keys, prompt
  bodies, responses, or raw request content.
- `/orchestrator/*` is a protected coordination surface for multi-agent
  plans and sub-agent instance heartbeats. It stores prompts in ticket
  workspaces, not fleet telemetry; list/summary endpoints must not expose
  prompt bodies. Persona prompts live as workspace files referenced by
  `persona_prompt_path`, not as list payload text. Sub agents submit DOX
  reports or explicit unchanged reasons. Ticket claims are atomic, leases are
  renewable by the owner and reclaimable after expiry, and progress logs are
  append-only. Complete/block actions require the active owner. The surface is
  retained for compatibility, hidden from the dashboard, and returns
  `Deprecation: true`.
- `/setup/*` is loopback-only, protected by an ephemeral setup token, and may
  download or write only after explicit reviewed consent. `GET /ui/status`
  uses `configuration`/`system` issue categories and stable issue/action codes
  instead of asking the UI to infer remedies. `active.model` is the GGUF
  identity from the live llama.cpp process (or the slot's `/v1/models`); it
  must not be a Hermes pin name such as `local`.
- OpenAI-compatible endpoints reuse the routing decision path and forward to
  the selected llama.cpp slot; no duplicate routing policy.
- `POST /v1/embeddings` selects the local `embed` lane through that same
  routing decision path; MCP must call this endpoint rather than a slot directly.
- `/harnesses/{id}/v1` and named-connection variants pin one configured model.
  Client model/role hints cannot escape the path. Connection/timeout/unloaded
  targets return `503 harness_model_unavailable` without cross-model failover.
  Upstream capability gaps (for example missing mmproj / unsupported image
  input) return `upstream_capability_missing` with a sanitized upstream
  message. Upstream Jinja template parameter rejections (such as unsupported
  `reasoning_effort`) return `400 invalid_request_error` rather than `500`.
  `GET .../models` marks the connection `connected` and publishes effective
  capabilities of the pinned target; a successful chat marks `verified`.
  Hermes setup manifests always emit explicit `supports_vision: true|false`
  and generic role flags (`local`, `uncensored`) with `discover_models: true`.
- `POST /harnesses` requires both bearer auth and
  `A0_LMM_ROUTER_ENABLE_CONFIG_WRITES=1`; writes are atomic and backed up.
- `model=auto` is capability-aware: tools, vision payloads, JSON mode,
  estimated tokens, app profile, strategy, health, latency hints, quality
  hints, and local resource cost hints may affect ranking. Preserve
  explainability with reason codes and score inputs.
- Model name contract: recognized aliases (`auto`, `fast`, `coder`, … —
  defined in `local_model_router/routing/aliases.py`) forward the routing
  decision's model; unrecognized names are explicit model requests and pass
  through to the upstream verbatim. Do not silently rewrite explicit ids.
- `<upstream>/<model>` names (e.g. `ollama/llama3.3:70b`) bypass fleet
  routing and forward straight to that upstream with its env-sourced auth.
  They never consume the local lane. A bounded upstream uses its independent
  `upstream:<name>` lane; an unbounded upstream delegates admission to the
  provider.
- Local-only privacy intent survives harness pinning. Explicit upstream targets,
  including upstream-pinned harnesses, return `403 local_only_violation` before
  admission when `local_only` or `privacy_mode: local_only` is requested.
- Requests resolved to a local slot with role `scribe` use `local:scribe`, with
  independent `A0_FLEET_SCRIBE_MAX_ACTIVE` / `A0_FLEET_SCRIBE_MAX_QUEUE` limits
  (defaults 1 / 4). Other local targets use a per-slot queue `local:<slot_id>`
  whose concurrency ceiling is that server's live `total_slots`. Until the
  first successful probe the slot queue does not invent a ceiling, so an
  unreachable server does not block the request path. A request with no token
  budget next to running work waits up to 120 seconds and is checked again
  after every finished request, then gets `429 capacity:wait`. Client identity and
  requested role cannot select a lane. `scribe` keeps its dedicated queue.
  A pinned harness never moves to CPU as an admission overflow; the trigger
  pin is chosen before admission. `/fleet/status` exposes the queues.
  `GET /fleet/capacity` exposes the live snapshot, KV budget, context
  budget, and reason counts (`capacity:parallel`, `capacity:swap`,
  `capacity:cpu_overflow`). `POST /fleet/capacity/reservations` reserves a
  Pi fanout group. `DELETE /fleet/capacity/reservations/{group}/{member}`
  releases one member; expired reservations drop out without a delete.
  `B(N) = (P - M) / N_eff`. `N_eff` is 1 when no fanout reservation is
  active, so solo Hermes receives `P - M`. While reservations are active
  and Hermes is on the CPU standby slot, `N_eff` counts Pi members only.
  Scale-down of that Pi count still waits `T_cool = max(2 * POLL_INTERVAL_S, 30s)`.
  If the CPU shift did not land and Hermes is still on the GPU, `N_eff` is
  the Pi count plus one. `context_budget.fanout_shifts_hermes` is true only
  while that hold has the Hermes pin on the CPU slot.
  `GET /fleet/live` composes that snapshot with fleet slots, the Hermes and
  Pi pins, and the executor's job files (the same root as `worker_dispatch`:
  `WORKER_JOBS_DIR`, else `%LOCALAPPDATA%\hermes\delegated-worker\jobs`).
  A job with `terminal.json` or `result.json` has ended and is not listed.
  It does not store job state (ADR-0017). Its `routing.fanout_shifts_hermes`
  is the capacity flag above. A missing or unreachable source is reported as
  such, not as zero. Prompt bodies, the `notify` field, and local model
  directories stay out of the payload. Job and lease parsing lives only in
  `live_jobs.py`.
  `x-parallel-group` is read next to `x-agent-id`. `sleep_idle_seconds` is
  off unless it is greater than `active_window_seconds` (900). The GPU hot
  path stays `-np 3`, `--kv-unified`, and `--cache-idle-slots`.
- `GET /fleet/status` `compute.console_input_age_ms` is the elapsed milliseconds
  since the last input in the active Windows console session. `0` is a verified
  reading. `null` means the session or measurement could not be verified. The
  snapshot stores that age only.
- `GET /fleet/status` `tier_proposal` is an observation (`mode: observe`).
  It names a proposed tier change and a reason from distinct fresh readings,
  a verified runtime `compute_tier` when `set_runtime_slot` published
  `warm_weak` or `hot_strong`, a read-only `ready_demand_source` when one is
  configured, and existing managed reservations. No source keeps
  `demand_unknown`. A cached hardware snapshot does not add a stability
  sample. It does not load, stop, pin, or dispatch work. Missing or stale
  readings do not propose a promotion. Samples are ordered by measurement
  time, so a late older sample cannot hide a newer foreground reading. The
  five-second foreground yield window is an observation assumption; ADR
  0009 does not define it.
- `GET /fleet/status` `workload_forecast` is a separate observation. It
  estimates CPU, RAM, GPU, and VRAM headroom from a verified workload
  signal plus bounded local statistics, and it can name
  `stage_scoped_inputs`. It does not prepare files, switch models, or
  dispatch work. No signal stays `forecast_unknown`.
- `GET /fleet/status` `observation_sources` names the live readers:
  `runtime_slot` for a published compute tier, `ready_demand_source` for
  ready work, `slot_operation_snapshot` for a Studio lease, and
  `workload_signal_source` for a generic signal, or `studio_lifecycle` for
  the isolated Studio attempt boundary.
  An unconfigured reader is `absent`. Profile names are not a tier source.
  `publish_hermes_gpu` does not publish `compute_tier`. A Studio GPU lease
  is only `lease_reason` on `slot_operation_snapshot`. That snapshot's
  `phase` is the slot operation. It does not carry a Studio media phase,
  advance notice, completion time, or resource demand, so a live status
  with no `workload_signal_source` stays `forecast_unknown`. An isolated
  `StudioLifecycle` may supply `studio_lifecycle` and its bounded aggregates.
  Terminal completion or failure clears only that attempt, so a finished
  job stays `forecast_unknown`.   `POST /fleet/workload-events` is the
  loopback bearer path a separate process uses for intent, completion,
  failure, and duplicate delivery. The route rejects the write when the
  bearer key is missing or the router has no key configured. Other fleet
  routes keep their existing authentication. An invalid event field type
  is a 4xx response and is not stored. A completion after a recorded
  failure for the same attempt is a duplicate and does not enter the
  learned history. A replayed intent for a retained failed or completed
  attempt is a duplicate and leaves the newer open intent in place. `workload_events` counts accepted, learned, and
  duplicate deliveries. Unknown attribution is accepted and does not
  enter the learned history. The route does not call `studio.py` or
  borrow the GPU.
- Chat lifecycle is `Normalize -> Resolve Target -> Admission -> Forward ->
  Finalize`. New request records finish once as `completed`, `failed`, or
  `rejected`, and only the lane actually acquired may be released. Streaming
  holds admission until completion, upstream failure, or client disconnect.
- Every chat response after request allocation carries `X-A0-Request-ID` and
  `X-A0-Admission-Lane`. A full lane returns 429 with its limits. Pinned
  harness failures remain 503 and never trigger cross-model fallback.
- Model evaluations are explicit CLI runs stored in the existing snapshot
  mechanism. The latest safe snapshot may supply quality, latency, resource,
  and reliability inputs to the existing ranker; do not add a second scoring
  formula or automatically repin harnesses.
- App profile enforcement runs before alias resolution: empty model takes
  the profile default; `auto` is allowed whenever `allow_auto_route` is true;
  disallowed explicit models return 403 with a policy code.
- `GET /v1/models` lists aliases first; live slot models merge into matching
  alias entries as `meta.live` instead of duplicating ids. Capability/context
  metadata is additive and must remain safe for OpenAI-compatible clients to
  ignore. Hermes ids `ornith`, `uncensored`, and `local` publish the profile's
  tools, vision, and json flags plus reasoning support/default and the
  compaction threshold (ratio and tokens) under the existing `capabilities`
  and `meta` objects. `local` follows the loaded profile when one is loaded,
  and otherwise stays the `ornith` profile. Those values are read from the
  watcher snapshot on each request, so a swap updates them. Session selection
  still maps the name `local` to the `ornith` profile.
- Prompt cache is opt-in via `A0_LMM_ROUTER_PROMPT_CACHE=1`, in-memory only,
  and limited to deterministic non-streaming requests. Cache status is exposed
  in response headers and telemetry, but prompt bodies are not stored.
- Lifecycle is opt-in: `/fleet/start`, `/fleet/stop`, `/fleet/mode` (`POST`),
  and `/fleet/slots/{id}/start|stop` return 403 `fleet_control_disabled` unless
  `A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1` is set at startup. With the flag on,
  what "start" does follows `global.backend` in the fleet config (`docker` /
  `subprocess` / `remote`). The docker backend needs the `[docker]` extra.
  These endpoints always honor the bearer API key like everything else.
  `/fleet/mode` (`balanced` / `a0_uncensored_strong`) and `/fleet/triggers`
  keep `utility_cpu` warm on the CPU in parallel for Hermes standby while
  pinning Agent Zero connections (`chat`, `utility`, `uncensored_strong`) to
  the hot-swapped GPU slot (`slot_chat`). Agent Zero inference automatically
  shifts `hermes/default` to `utility_cpu` (with in-flight request counting and
  bounded idle-TTL restore) without persisting transient pins to disk.
  An active Pi fanout reservation is the same kind of hold (`pi_fanout`):
  Hermes moves to `utility_cpu` when the CPU slot is healthy, and the pin
  stays there until the reservation count has been zero for `T_cool`.
  In-flight Hermes requests finish on the slot they already selected. A
  prompt that does not fit the CPU window is rejected with
  `cpu_context_exceeded`; a completion limit that does not fit is capped.
  The prompt is not trimmed. Pi stays on `slot_chat`.
  When a Studio lease is the only hold, that prompt instead waits for the
  lease to end (`lease_wait_seconds`, else `LEASE_WAIT_CEILING_SECONDS`) and
  runs on the GPU. That budget is one deadline for the whole request. A later
  ingress check, including the one after admission, spends only the time left
  and releases the queue permit and KV booking before it waits. If the
  deadline passes while Studio alone still keeps the CPU pin, including while
  `start_slot` has cleared the manager lease but the backend is not healthy
  yet, the reply is a retryable 503 `gpu_leased_by_studio` with `Retry-After`,
  not `cpu_context_exceeded`.
  The restore may pin a GPU profile name (`local`), so `publish_hermes_gpu`
  publishes `hermes_gpu_profile` and `/slots` rows carry the loaded profile.
- Default posture stays: no Docker socket, no container lifecycle.
  No prompt logging ever.
- Public binds without auth must keep refusing to start.
- `/v1/swarm/*` is an opt-in resource broker (`conf/swarm.yaml` with
  `enabled: true`). It grants a logical terminal on a pinned model and reaps
  slots that stop heartbeating. It does not orchestrate the sub-agent.
- `POST /v1/execution/plan` is an opt-in dry run (`conf/execution.yaml`,
  disabled by default). It filters lanes and returns a heuristic route. It
  does not call Jev, does not execute, and does not spawn a swarm terminal.
  The response must not include prompt bodies.
- `GET /fleet/calculator` and `POST /fleet/calculator` solve closed-form
  memory, throughput, wall-clock latency, and multi-slot terminal allocation
  equations against live or static GPU/RAM budgets without mutating fleet state
  or exposing filesystem paths.

## Work Guidance

- Keep forwarding, auth, and packaging as separate implementation gates.
- New endpoints go into the matching `routes_*.py` module (registered in
  `app.py`), schema in `routing_intent.py` (or a new module), and tests in
  `tests/`.

## Verification

- `python -m pytest tests/test_routing_intent.py tests/test_observer_service.py tests/test_openai_chat_completions.py tests/test_fleet_manager.py tests/test_fleet_control.py tests/test_local_first_plus_api.py tests/test_agent_orchestrator.py tests/test_swarm_gate.py tests/test_execution_plan.py tests/test_service_modularization.py tests/test_sse_usage.py tests/test_openapi_and_contract.py -q`

## Child DOX Index

No child AGENTS.md files yet.
