# Changelog

All notable changes to this project are documented here.

## [Unreleased]

### Fixed

- Scheduled, Kanban and subagent Hermes sessions no longer replace the GPU
  model while an interactive chat is active. They choose the model only when no
  interactive session is eligible. Package version `0.27.4`.

### Changed

- WhatsApp receipts 0.4.0 use Hermes Kanban for recoverable automatic
  background work, report its state even during idle chat and prioritize
  interactive requests on the local Hermes endpoint. Package version `0.27.3`.

- WhatsApp receipts 0.3.0 can route new, self-contained long work through
  Hermes `/bg` at intake. The delegated-worker skill 0.6.0 documents local
  handoff, status and continuation. Package version `0.27.2`.

- The WhatsApp receipt plugin answers a busy session with a live Hebrew status
  (elapsed time, current tool, step, last activity, background workers). A short
  text-only status question skips the queue on confirmed delivery. Reports
  exclude workers from other sessions. Attachments and unconfirmed requests
  stay with Hermes. Missing details produce a status-unavailable notice.
  Package version `0.27.1`.

### Added

- Local handoff advice checks paired speed, continuity, Pi placement and capacity.

- Pi fanout reports wall time for admission, reservation, notebook setup,
  preparation, parallel execution and release, plus individual worker times.

- Per-priority shadow admission counters on GET /fleet/capacity. Per-slot
  measurements and matched cache observations do not change live dispatch.

### Fixed

- Refresh a detached worker's result if it exits during the status check.

- A Hermes prompt too large for the CPU window no longer gets a final 400 while a Studio
  lease holds the GPU. It waits for the lease to end and runs on the GPU, or gets a
  retryable 503 `gpu_leased_by_studio`. The wait is one budget for the request:
  a second lease after admission releases the queue permit before waiting any
  time that is left, and a deadline that expires while the GPU slot is still
  starting is the same retryable 503.
- Preserve terminal notebook steps on replay. Reject a repeated single-worker launch.
- Close Pi RPC input after a settled turn so a completed answer can exit
  cleanly on Windows instead of timing out during shutdown.

### Documentation

- Router hardening proposals: `docs/proposals/router-hardening-2026-12.md`, Proposed ADR-0029, ADR-0030 and ADR-0031, queue entry Q9, a token-estimate measurement script, and three strict expected-failure tests. No runtime behavior changed.

### Security

- The optional Hermes taint-gate plugin can hold direct writes to reviewed files in clean and tainted sessions. Configure repository prefixes and scheduled job IDs locally.

- The repository is public, so tracked files must not carry personal or
  machine-local data. `tests/test_repo_hygiene.py` fails on a real Windows
  user path, a personal email, a phone number, a WhatsApp ID, a LAN address,
  or a machine name in any tracked file, and checks that `.gitignore` keeps
  local state out and templates in. `.gitignore` now covers `.env.*`, key
  and credential files, runtime state, model weights, `node_modules/`, agent
  and editor local settings, and all of `output/`. The optional Studio
  integration test reads `IMPERIUM_STUDIO_PY` or the home folder instead of
  a hardcoded user path. Package version `0.25.1`.

### Added

- While a Pi fanout holds capacity reservations, Hermes (`hermes/default`)
  moves to `utility_cpu` through the existing trigger hold, and returns to
  the GPU slot after the last reservation has been gone for `T_cool`. Pi
  keeps the GPU. `N_eff` counts Pi members only once that shift has landed;
  if Hermes is still on the GPU, it counts as one extra seat. Solo Hermes,
  with no reservations, still receives `P - M`. An in-flight Hermes reply
  finishes on the slot it already selected. A prompt that does not fit the
  CPU window is rejected with `cpu_context_exceeded`; a completion limit
  that does not fit is capped. `context_budget.fanout_shifts_hermes` reports
  the live shift. Proposed ADR-0028. The dashboard's Now page shows
  the shift. Package version `0.25.0`.
- Hermes plugin `whatsapp-receipt-acks`: a short WhatsApp receipt when Hermes
  starts a task, and another when a message is queued behind a running task.
  Tool steps stay hidden. Package version `0.24.1`.
- A live **Now** page in the dashboard and `GET /fleet/live` show running
  Pi and launch jobs, llama-server slots and reservations, and where Hermes
  and the Pi workers are pinned. Missing sources show as unavailable, not as
  zero. Jobs are read from the delegated worker's own folder. Package
  version `0.24.0`.
- Fanout workers keep a 120-second lease (owner pid, heartbeat, attempt) that
  the dispatcher refreshes. A dead owner or an expired heartbeat releases the
  reservation. Pi fanout and Pi launch use `pi --mode rpc`, so `stop` can
  abort the turn and kill the process tree, and `steer` / `follow-up` can
  reach a live worker. Fanout checks `GET /fleet/capacity` before spawn.
  Each job writes one terminal record. Pi's last answer is the job output, so
  `BLOCKED:` still works. `stop` sends abort before it kills, never kills a
  job that already ended, and records `cancelled` in maakav and Pen & Paper.
  A live owner is not treated as stale after host sleep. A fanout group name
  can run again after its run ended, and a second live run of that name is
  refused.
  `list-jobs` counts unreadable manifests and reports a lower bound. Proposed
  ADR-0027. Package version `0.23.0`.
- Reply speed is measured per slot. The router reads llama-server `timings`
  from each finished local reply, streamed or not, and `GET /fleet/capacity`
  shows reading and writing tok/s by the number of parallel requests under
  `speed`. The admission speed checks do not use it yet. Package version
  `0.22.6`.
- Dynamic context budget (Proposed ADR-0026). Solo Hermes keeps
  `B(1) = P - M`. `POST /fleet/capacity/reservations` and
  `DELETE /fleet/capacity/reservations/{group}/{member}` track a Pi fanout
  group. While reservations are active, `B(N) = (P - M) / N_eff`, and
  scale-down holds the previous split for `T_cool`. `worker_dispatch.py fanout`
  isolates each Pi page and releases the reservation when the group finishes.
  Package version `0.22.0`.
- Live capacity admission (Proposed ADR-0025). A background poller reads each
  llama-server's `/props` and `/slots`, and `GET /fleet/capacity` reports the
  snapshot, KV budget, EWMA, VRAM alarms, and reason counts. Local work is
  queued per slot. The three explainable lanes are `capacity:parallel`,
  `capacity:cpu_overflow`, and `capacity:swap`. Package version `0.21.0`.
- Hermes GPU profiles carry optional `reasoning_default` (`off` / `low` /
  `medium` / `high`, default `off`) and `reasoning_efforts`. The built-in map
  sends llama.cpp `chat_template_kwargs.enable_thinking` plus a thinking
  budget of 1024 / 8192 / 32768. `compaction_threshold_ratio` defaults to
  `0.70`. Older profile files still load. `GET /v1/models` reports the
  profile's tools, vision, JSON, reasoning support and default, measured
  context, and compaction threshold in tokens on `ornith`, `uncensored`, and
  `local`. `local` follows the loaded profile and refreshes on every swap.
  The fields stay under `capabilities` and `meta`. Package version `0.19.0`.
  Chat requests do not apply the effort map yet.
- Host `scribe` harness (`/harnesses/scribe/v1`) pinned to the dedicated `scribe`
  slot for Hermes, Pi, and delegated CLI workers; it shares the `local:scribe`
  lane with Docker's `a0_scribe` (`docs/scribe-integration.md`).
- `integrations/hermes/delegated-worker/` skill: privacy-gated background CLI
  workers (Pi local by default; Claude/Codex only after the disclosure gate, with
  secrets, personal, operator-data, and security-surface findings never
  overridable), tracked in the maakav task tracker and Pen & Paper.
- OpenCode harness profile: `conf/harnesses.yaml` gains `opencode`, routed at
  `/harnesses/opencode/v1`, and its setup manifest emits an OpenCode V2
  `opencode.jsonc` provider (`imperium/local`, key from `{env:ROUTER_API_KEY}`)
  with a V1 snippet for 1.x pins. Lets OpenCode and runtimes that drive it
  (e.g. Harness2) run on the local fleet. Package version `0.20.0`.

### Changed

- Pi fanout pins the local Imperium provider, strips cloud provider keys from
  the worker environment, runs pages concurrently, and keeps the reservation
  TTL longer than the worker timeout. A Hermes request larger than `B(N)`
  during an active fanout is refused with HTTP 429. Hermes restart runs off
  the request loop and drains every open request, including ones with no
  `x-agent-id`.
- Fixed launch context caps are removed: the 8192 subprocess/docker default,
  the 32768 calculator fallback and per-slot split, the 262144 planner ceiling
  and legacy context env aliases, the duplicate utilization ratio, the example
  GPU `context_size` / `--fit-ctx` pins, and the harness setup `context_length`
  default. Pi fanout no longer pins the CPU utility model.
- The fixed local concurrency cap is removed. Per-slot queues take their
  ceiling from live `total_slots`. `scribe` and declared upstream lanes keep
  their own bounds. An unreachable probe does not block the request path.
- The committed `pi` harness now pins `slot_chat` instead of `utility_cpu`.
- Managed Windows `llama.cpp` runtime pin updated to `b12359`, the rolling binary
  build corresponding to upstream `llama.cpp` `v1.0.0` (CUDA 12.4 assets, driver
  floor `551.61` preserved):
  - `SetupEngine._tagged_runtime_release` explicitly names `b12359` when source-only
    tag `v1.0.0` is requested (`invalid_release`), and `imperium update --tag`
    help + `docs/PROVIDER.md` document the pinned update/rollback workflow while
    keeping optional Docker backend defaults on upstream floating tags.
  - `local_model_router/setup/runtime_catalog.json` (`cpu`, `vulkan`, `cuda12`)
    and `local_model_router/setup/model_catalog.json` (`min_llama_cpp`) retargeted
    to `b12359` after live RTX 4090 verification with existing server flags locked.

### Fixed

- Imperium starts again after a Windows reboot. `STOP.bat` used to disable the
  `Imperium_Router` autostart task for good; it now pauses it for the session,
  and the next sign-in, boot, or `START.bat` starts Imperium. `START.bat`
  turns autostart back on, `-Action off` is the only persistent off, and the
  launcher `scripts/imperium_autostart.ps1` is now in the repository and the
  Windows bundle. Package version `0.23.1`.

- Capacity admission books realistic request sizes. A request without an output
  limit was booked as 256 output tokens even when the router forwards a default
  of 16,384; tool definitions and tool calls were not counted; and Hebrew text
  was counted about a third too low. The context headers use the same prompt
  estimate. Package version `0.22.5`.
- A local request that has no room yet waits up to 120 seconds instead of
  failing at once with HTTP 429 `capacity:wait`. Every finished request
  recalculates the free capacity, wakes the waiting requests, and triggers a
  fresh reading of the server instead of waiting for the 15 second timer.
  Package version `0.22.4`.
- A server with several slots runs requests in parallel again. Capacity
  admission refused a second normal or high priority request with HTTP 429
  until decode and prefill rates were measured, and nothing measures them yet.
  Live slots and the KV budget still limit parallel work. Package version
  `0.22.3`.
- An idle local slot accepts chat again instead of returning HTTP 429
  `capacity:wait`. The slot census read `id_task`, which llama-server keeps on
  idle slots, so a slot that had served one request counted as busy forever.
  The KV margin used up the packaged 4096-token window, and the speed checks
  needed rates that nothing measures yet. The margin and speed checks now apply
  only next to running work, a request that waited for a single slot
  is no longer refused on an old slot count, and token holds count only against
  their own slot. Package version `0.22.2`.
- Hermes no longer loses its pinned model after Agent Zero, Studio, or a
  fleet-mode change returns the GPU slot to it. The restored pin can be a
  profile name such as `local`; slot rows now carry the loaded
  `hermes_gpu_profile`, so the name resolves instead of returning
  `harness_model_unavailable` until a restart. Package version `0.22.1`.
- Stop attribution and Windows installer recovery hardening (Herdr P05 and P10;
  R34, R46, R47, R48, R51):
  - `SetupEngine`, `POST /setup/cancel`, `POST /fleet/prepare-shutdown`, and
    `imperium shutdown` record the first safe stop cause/actor/request ID
    without letting a second stop overwrite it, scrub secret/prompt-like values,
    and distinguish `cancel_requested`, `transport_lost` (SSE disconnect never
    cancels a running setup), `stopped_confirmed`, and `outcome_unknown`.
  - `installer/windows/Install-Imperium.ps1` and `Rollback-Imperium.ps1`
    enforce strict child-path checks, preserve `Imperium.previous` across
    repeated failed promotions when `Imperium` is absent, restore the prior
    install on promotion failure, and preserve/report the surviving backup path
    when rollback itself fails while leaving raw user `PATH` entries untouched.
- Readiness freshness, generation fences, and chat draft continuity (Herdr P03
  and P02 maintenance slice; R02, R19–R21):
  - `GET /ui/status` (`routes_setup.py`, `readiness.py`) emits monotonic
    `freshness.generation`, `checked_at`, `last_ready_at`, and
    `stale_after_seconds`.
  - Harness connection readiness (`harnesses/setup.py`, `routes_harnesses.py`)
    separates `configured`, `reachable`, `completion_verified`, and
    `client_verified` (`evidence_level`), keeping `/models` from claiming
    completion verification, preventing subsequent `/models` polls from
    downgrading verified state, and clearing stale verification on repin.
  - Dashboard (`dashboard/assets/app.js`, `i18n.js`) fences `/ui/status`
    replies by request and server generation so late replies cannot overwrite
    newer/disconnected state, surfaces stale/unavailable status on disconnect
    and wake (`visibilitychange`/`focus`/`online`), and preserves composer
    drafts, active input focus/caret selection, and chat scroll across updates.
- Setup event stream and polling cursor regression (Herdr P01 / R16–R18):
  `SetupEngine` (`local_model_router/setup/engine.py`) now assigns monotonic
  event IDs across the 200-item retention window and reports `history`
  (`empty`/`retained`/`lost`), `resync_required`, `cursor`, `oldest_id`, and
  `latest_id`. `GET /setup/events` (`local_model_router/service/routes_setup.py`)
  returns `503 setup_events_unavailable` / SSE `event: resync` on store
  failures and handles snapshot-to-stream transitions cleanly alongside
  `state.eventCursor` resync in `local_model_router/dashboard/assets/app.js`.
- Streams longer than 120 seconds are no longer cut mid-generation: streaming
  forwards are bounded by `sock_read` silence (`_STREAM_TIMEOUT`) instead of a
  `total` timeout.
- The usage-only SSE chunk (`"choices": []`) that the router requests for
  token accounting is now hidden from clients that did not ask for
  `stream_options.include_usage`, so `choices[0]` parsers no longer break.
- Streaming forwards to declared upstreams now request
  `stream_options.include_usage` too, so streamed cloud spend reaches
  `usage_ledger` and the compute budget instead of being skipped.

### Added

- `GET /fleet/status` reports `compute.console_input_age_ms`, the milliseconds
  since the last input in the active Windows console session. A verified `0`
  stays `0`. `null` means the session or measurement could not be verified,
  including an ambiguous tick pair in either direction across zero and a
  console session that changes during the read. `last_tick=0` with
  `now_tick=0xFFFFFFFF` stays `null`. A genuine short rollover stays numeric.
  The snapshot stores that age only.
- `GET /fleet/status` `tier_proposal` reports the tier change Imperium would
  propose and the reason, in observation mode. Inputs are distinct fresh
  hardware samples, a verified runtime compute tier when published, a
  read-only ready-work source when configured, and managed reservations such
  as a Studio lease. No demand source stays `demand_unknown`. A cached
  snapshot does not count as a new stable sample. The five-second foreground
  yield window is an observation assumption; ADR 0009 does not define it.
  The router does not apply the proposal. Samples are ordered by
  measurement time, so an older sample that arrives late does not hide a
  newer foreground reading or advance promotion.
- `GET /fleet/status` `workload_forecast` estimates a CPU, RAM, GPU, and
  VRAM headroom range from bounded local statistics and can name
  `stage_scoped_inputs`. Studio job intent and phase events are the first
  signal. Game launch and long Hermes jobs are recognized only from a
  verified signal. No signal stays `forecast_unknown`. Replay compares the
  range with a later reading and reports an overly optimistic estimate and
  its lead time. `observation_sources` names the configured readers and
  stays `absent` when a reader is not wired. The forecast does not prepare
  files, switch models, or dispatch work. A running phase adds only the
  increase over its measured contribution. One replayed run, a single
  recent run, and an expired signal stay unconfirmed. Usable preparation
  lead is the observed interval after forecast time, and only when the
  forecast names a preparation step. `slot_operation_snapshot` does not
  supply Studio phase demand, so an unwired status stays `forecast_unknown`.
  Usable preparation lead stops at the first verified resource-pressure
  event. A prepare forecast whose free VRAM is still 20,000 MiB 600 seconds
  later is a false alert and earns no usable lead. An isolated
  `StudioLifecycle` can learn bounded renderer aggregates from a simulated
  completion and feed a later intent. Prompt-id deduplication stays inside
  the 32-attempt window. Terminal completion or failure closes only the
  matching intent, so a finished job is not an upcoming forecast. An
  isolated test drives ImperiumStudio `cmd_run` with the renderer and GPU
  lease stubbed. The active Studio checkout is unchanged. The route does
  not run `studio.py` or take the GPU lease.
- Protected `POST /fleet/workload-events` accepts Studio intent, completion,
  failure, and duplicate events from a separate local process. Delivery is
  counted apart from learning. Unknown resource attribution does not enter
  the learned history. `GET /fleet/status` `workload_events` reports the
  accepted, learned, and duplicate counts. The package version for this
  additive surface is `0.17.0`. The workload-event route rejects a write
  when the bearer key is missing or unconfigured, returns 4xx for an
  invalid event field type, and does not learn a completion after a
  recorded failure of the same attempt. A replayed intent for a retained
  failed or completed attempt is a duplicate and leaves the newer open
  intent in place. Other fleet routes keep their existing authentication.
- Optional `harness_pin_drift` configuration alert in `GET /ui/status`
  (`local_model_router/service/readiness.py`, `routes_setup.py`) surfacing
  pinned harness connections whose target model is not currently loaded or
  routed, without downgrading `overall: ready`.
- Read-only MCP harness resources (`harnesses://list` and
  `harnesses://{harness_id}/setup` in `local_model_router/mcp/resources.py`
  and `router_bridge.py`) exposing sanitized harness manifests.
- Generated OpenAPI `3.1.0` schema served at protected `GET /openapi.json`
  (`local_model_router/service/openapi_spec.py`, `routes_fleet.py`) and HTTP
  OpenAI/harness/pin-drift contract tests (`tests/test_openapi_and_contract.py`).
- Bounded SSE token-usage extraction (`SseUsageExtractor` in
  `local_model_router/service/sse_usage.py`) for streaming `/v1/chat/completions`
  and `/harnesses/*/v1/chat/completions`, injecting
  `stream_options.include_usage` (when absent) on local llama.cpp streams and
  recording streaming `prompt_tokens` / `completion_tokens` into `FleetStore`
  and `usage_ledger`.
- Opt-in bounded wait during active Hermes GPU swaps
  (`swap_wait_seconds` in `hermes_gpu_profiles.yaml` or
  `IMPERIUM_SWAP_WAIT_SECONDS` with `A0_LMM_ROUTER_SWAP_WAIT_SECONDS`
  fallback, default `0.0`, capped at `60.0`), emitting
  `x-a0-router-swap-wait-ms` on resolved requests while fast-failing leases,
  manual stops, failed swaps, and retry backoff (`docs/adr/0021-...`).
- Modular static dashboard asset serving at `GET /ui/assets/{name}`
  (`styles.css`, `i18n.js`, `app.js` under
  `local_model_router/dashboard/assets/`) with strict filename validation and
  package-data packaging (`pyproject.toml`).
- Pooled HTTP client (`SharedHttpClient` in
  `local_model_router/service/http_client.py`) sharing one
  `aiohttp.ClientSession` per event loop across forwarding, embeddings, slot
  `/models` discovery, async slot health probes, and the MCP HTTP bridge, with
  transparent test monkeypatch fallback and clean lifespan shutdown.
- Proposed ADR-0020
  (`docs/adr/0020-isolate-and-schedule-removal-of-legacy-orchestrator-api.md`)
  recording the `/orchestrator/*` isolation and sunset schedule.
- GitHub governance & CI quality gates: added `SECURITY.md`,
  `.github/dependabot.yml` (`pip` and `github-actions`),
  `.github/PULL_REQUEST_TEMPLATE.md`, `ruff` static syntax/undefined-name
  checks (`pyproject.toml`), and an unconditional `quality` job in
  `.github/workflows/tests.yml` running `ruff`, `tools/adr.py lint`,
  `tests/test_dashboard_static_contract.py`, and advisory `pip-audit`.
- Standardized all GitHub Actions workflows on `actions/checkout@v7` and
  `actions/setup-python@v6`.

### Changed

- Extracted inline `<style>` and `<script>` blocks out of
  `local_model_router/dashboard/index.html` into static assets (`styles.css`,
  `i18n.js`, `app.js`), passing setup token and version via `<meta>` tags,
  tightening `/ui` Content-Security-Policy to `script-src 'self'`, and moving
  browser-stored `imperium.apiKey` to `sessionStorage`.
- Split the monolithic `local_model_router/service/app.py` into
  `context.py`, `routes_setup.py`, `routes_fleet.py`, `routes_harnesses.py`,
  `routes_orchestrator.py`, `routes_openai.py`, and a slim `app.py` entrypoint
  while preserving existing test and helper re-exports.
- Gated legacy `/orchestrator/*` routes and default `AgentOrchestrator`
  startup behind `IMPERIUM_ENABLE_LEGACY_ORCHESTRATOR` (with
  `A0_LMM_ROUTER_ENABLE_LEGACY_ORCHESTRATOR` fallback, default `"1"`) and
  emitted `Sunset: Wed, 31 Dec 2026 23:59:59 GMT` alongside
  `Deprecation: true`.

- Cleaned up obsolete historical `a0_lmm_router` plugin comments, links,
  docstrings, and default workspace/ledger paths (`usage_ledger.py` now defaults
  to Imperium's state directory with `IMPERIUM_USAGE_LEDGER_PATH` and backward-
  compatible `A0_USAGE_LEDGER_PATH` overrides; `README.md` foregrounds Hermes
  while retaining Agent Zero client harness links).
- Updated `docs/1.0-beta-evidence.md` with verified CI run IDs for
  `Windows validation` (`45149757341`, `45253894169`) and `Dashboard browser`
  (`45159790750`, `45253894314`) and synced `README.md` status version.

- `scripts/connect_agent_zero.py`: one command that connects a running Agent
  Zero container to Imperium. It detects the container, reads the `agent_zero`
  harness connections, writes an `Imperium (local)` model preset into Agent
  Zero's bind-mounted `usr` directory, and selects it only when the pinned
  model reports ready. Idempotent, backs up the presets file first, and never
  overwrites an existing API key. Replaces hand-copying the Settings snippet.
- `scripts/branch_guard.py` and a single authoritative one-branch rule in
  `docs/development/git-workflow.md`. The rule was already written in four
  places and `origin` still carried ten stale branches, nine merged and one
  squash-merged that git reported as open, so the check is the enforcement and
  the prose now has one home. It classifies a branch by whether any file it
  changed exists only on it, which is what separates a squash-merged leftover
  from work to merge. Not a CI job, by design.
- `docs/future-improvements.md` is now the single FIFO idea queue: `Q<n>`
  entries that are never renumbered, a fold-in rule so an idea that advances a
  queued idea joins that entry instead of queueing behind it, and `Shipped` /
  `Declined` as the only ways out. Other planning docs keep their detail and no
  longer imply an order.
- Structured-output checking. When a request carries `response_format`, the
  reply is parsed before it is returned or cached, and the verdict rides in
  `x-a0-router-structured-output` and telemetry. A model that ignored the
  field and answered with prose previously produced a 200 with a body the
  client could not load. Default is observe — the body is returned unchanged;
  `A0_LMM_ROUTER_STRUCTURED_OUTPUT=1` repairs once and then returns 422.
  Validation is JSON well-formedness, not schema conformance, and adds no
  dependency. A reply that fails validation is never cached.

- Dedicated `local:scribe` admission for resolved local Scribe slots, with
  configurable capacity, a pinned `a0_scribe` harness, and a structured
  factuality evaluation whose suite version invalidates old cached results.
- Explicit local-only privacy intent now rejects direct or pinned upstream
  targets before forwarding or admission, rather than bypassing that policy.

- Opt-in swarm terminal heartbeat, plus a dry-run `POST /v1/execution/plan`
  that filters lanes and picks a route with a local heuristic. The planner
  does not call Jev and does not spawn a terminal.
- Safe single-GPU Hermes profile switching for `slot_chat`, including recent
  session selection, shared request draining, bounded retries, MTP fallback,
  verified recovery, measured context metadata, detailed `hermes_gpu` state in
  `/ui/status`, and measured model metadata in `/v1/models`.
- A verified `imperium shutdown` path and `POST /fleet/prepare-shutdown` hook
  for Windows launchers to stop the watcher, drain managed requests, and stop
  only processes whose PID, creation time, and executable still match.
- Harness compatibility evidence schema v2 separates endpoint, installed
  version, current stable version, and real-client results. The first isolated
  Hermes canary runs without storing prompts, responses, keys, or local paths;
  verifies a matching router request, and fails closed when required runtime
  evidence is missing without making official release lookup a network gate.
- A protected `GET /diagnostics/report` support surface and dashboard export
  now collect the same capability, configuration, readiness, slot, runtime,
  and hardware checks as `imperium doctor` while emitting only allowlisted,
  sanitized operational fields. Partial collection failures remain HTTP 200
  with stable failure codes.
- A path-filtered Windows validation workflow now separates PR clean-install
  checks, nightly CPU offline lifecycle evidence, and opt-in packaged NVIDIA
  evidence. Provider and harness smoke commands can emit sanitized JSON, and
  RC mode requires live chat, stream, and actual tool-call results.
- A separate `browser` development extra and real-Chromium dashboard gate for
  navigation, localization, persistence, degraded states, responsive layout,
  keyboard behavior, and guarded Hermes model pinning. Failure screenshots and
  traces are retained only by the dedicated browser workflow.
- Task disclosure (`local_model_router/disclosure/`, ADR 0013/0014): an
  executor trust ladder (`local_uncensored` → `local_aligned` →
  `private_cloud` → `other_provider`) declared per slot, upstream, or agent,
  and a content-class map that caps which executors may receive what and in
  which form. Undeclared executors resolve to the least-trusted rung.
- `local-model-router disclosure` — brief templates, classification, and
  `--check` validation with an optional `--target` executor, for writing task
  briefs that carry product requirements without the purpose behind them.
- An observe-only runtime gate on declared-upstream forwards, reporting
  `x-a0-router-trust-tier` / `x-a0-router-disclosure` headers and an
  `executor_tier:<tier>` routing reason code. Enforcement is opt-in via
  `A0_LMM_ROUTER_DISCLOSURE_ENFORCE=1`; disclosure findings never quote the
  text they matched.
- Beta 1.0 gate program (repo-side): Windows uninstall path guards, living
  evidence log (`docs/1.0-beta-evidence.md`), G4 config-preview redaction
  attestation, first-run/recovery operator checklists, harness version matrix
  + expanded smoke scripts, and hermetic dashboard EN/HE smoke.
- Machine-local opt-in for declared upstream providers through
  `A0_LMM_ROUTER_ENABLED_UPSTREAMS`, without editing committed defaults.
- Declared per-upstream usage `limits` (rolling `"5h"`/`"7d"` windows,
  `max_tokens`/`max_requests`) and a `subscription` provider `type` for
  CLI-driven providers with no HTTP surface (Codex, Ollama Cloud's CLI path),
  in `conf/upstreams.yaml`.
- A live Codex/ChatGPT usage reader (`~/.codex/auth.json`, read-only,
  percent-of-window only) and an append-only local usage ledger
  (`A0_USAGE_LEDGER_PATH`, 35-day retention) as the accounting fallback for
  other declared-limit providers.
- `GET /compute/budget` — local hardware headroom plus every provider's
  budget status (`ok`/`warn`/`exhausted`/`unknown`/`tracked`).
- Budget-aware `POST /routing/request`: exhausted upstream candidates are
  dropped, near-limit ones are flagged, and the response carries a `budget`
  status map plus new `est_input_tokens`/`est_output_tokens`/`quality`
  request fields.
- MCP `compute_budget()` and `route_task()` tools — both recommend-only, like
  the rest of the routing MCP surface.
- A "Compute Providers" tab in the Advanced dashboard showing live/estimated
  usage windows per provider plus this computer's own hardware headroom.
- The dashboard now has a persistent alert button with a count and a bilingual
  drawer that separates configuration faults from system faults and links to
  the existing remediation screens.
- The protected Work Pages pilot now supports atomic ticket leases, owned
  progress/completion, a Hermes planning skill, and a Pi worker extension.

### Changed

- Managed Hermes model paths, templates, load flags, capabilities, and output
  defaults now live in `conf/hermes_gpu_profiles.yaml`; `slot_chat` keeps only
  infrastructure settings and a default-profile reference. Automatic swaps
  update the connection pin in memory and persist only the last working
  profile generation in a separate atomic state file.
- Ornith uses a 16,384-token completion default only when the client omits both
  OpenAI output-limit fields. Explicit limits remain unchanged, and length
  truncation is preserved and surfaced to clients and the dashboard.

### Fixed

- `tools/adr.py index` now omits blockquote rationale lines under `## Status`
  so `docs/adr/README.md` renders clean single-line statuses (fixing ADR-0016's
  row).
- Non-streaming upstream forwards now run `check_structured_output()` before
  request finalization, so `422 structured_output_invalid` responses release the
  admission lane afterward, omit rejected usage from the ledger, and record
  `failed` telemetry accurately.
- Upstream SSE streaming now uses `_ManagedStreamingResponse` so early ASGI
  client disconnects release the `upstream:<name>` admission lane and close the
  upstream HTTP session, and `_stream_upstream_response()` scans across chunk
  boundaries so split `data: [DONE]` / `finish_reason` markers are not missed.
- `POST /v1/embeddings` now participates in `FleetQueue` admission (`local`),
  slot swap/operation phase checks (`503 gpu_swap_in_progress`), timeout/JSON
  error mapping (`504`/`502`), and `FleetStore` request telemetry.
- `FleetStore` now closes on-disk SQLite connections deterministically, enables
  `PRAGMA journal_mode=WAL` and `busy_timeout=5000`, adds table indexes,
  breaks timestamp ties by `rowid DESC`, bounds historical growth with periodic
  pruning, deduplicates unchanged `observer_slots` snapshots from
  `GET /fleet/status`, moves default state out of temp into Imperium's state
  directory, and offloads `/cookbook` and analytics DB reads from the event
  loop. `stats_tracker` now defaults to Imperium's state directory outside the
  installed package and writes atomically.
- `scripts/connect_agent_zero.py` now reads the context window of a harness
  pinned to a slot id (`slot_chat`) from that slot. It used to match model ids
  only, so a slot-id pin, the one that survives a model swap, fell back to
  32,768 tokens.
- The managed-runtime release lookup retries transient failures with a bounded
  backoff, and authenticates when `IMPERIUM_GITHUB_TOKEN` is set. An
  unauthenticated GitHub API is capped at 60 requests/hour per IP, which
  CI runners share — it failed the nightly Windows lifecycle job twice on
  unchanged code. Settled answers (401, 404, malformed body) are still reported
  on the first attempt. The conventional `GITHUB_TOKEN` is deliberately not
  read, so an operator's personal credential is never attached to a request
  they did not ask for.
- The Windows cleanroom lifecycle prints each failing command's payload before
  throwing, so a CI log names the cause instead of only the generic message.

- Requests targeting a slot during drain, load, backoff, or recovery now get
  an OpenAI-compatible `503 gpu_swap_in_progress` response with `Retry-After`.
  Existing normal and streaming requests keep their slot lease until they
  finish or disconnect, while auto-restart and fleet actions share the same
  per-slot operation lock. Hermes selection is checked again after queue
  admission, while unrelated explicit upstream requests remain available.
- Slot draining closes ingress and waits until every accepted normal or
  streaming request finishes or disconnects, and never cancels one. After the
  notice threshold the operation reports `waiting_for_requests` and keeps
  waiting without a server-side deadline. The Windows shutdown CLI retains its
  separate 180-second client timeout and leaves the router running if that
  request has not completed.
- Request preparation, admission telemetry failures, and client cancellation
  while queued now release their admission lane and close telemetry exactly
  once. Hermes session timestamps accept numeric epochs or ISO-8601 text;
  transient operation races, sticky warnings, and runtime model/context
  overlays settle to verified state instead of remaining stale. Null output
  limits use the selected profile default; numeric client limits are preserved.
- Failed model starts no longer loop every poll or silently answer with a
  restored model. Imperium tries at most three starts with 15/60-second
  backoff, removes speculative flags after the first failure, restores the
  exact last working in-process configuration once, then requires operator
  action for the failed target.
- A Hermes profile that references a missing or disabled managed slot no
  longer prevents the router from starting; the watcher stays off and emits a
  sanitized configuration warning.
- A valid runtime profile-file change now resets an exhausted target budget,
  and swap state logs include elapsed time and a sanitized result code.
- `imperium shutdown` now recognizes every documented router entry point and
  bounds the CLI's wait for the drain request while leaving a still-draining
  router running; a router that exits during successful drain is treated as
  already stopped.
  Bulk fleet actions retain per-slot results when one slot fails, and an
  intentional manual stop clears stale failure state and reports
  `gpu_slot_stopped`.
- Hermes setup manifests now use the pinned local slot's real context window
  instead of a stale 32K default. The committed Hermes selection pin now names
  Ornith; selection, connection pin, and the verified loaded GGUF remain
  separate runtime fields.
- `setup --repair --yes` now re-applies a saved, non-secret managed setup plan;
  cleanroom validation exercises controlled recovery, scoped rollback and
  uninstall while proving model/settings and outside sentinels are preserved.
  Tag-triggered release publication was removed from bundle assembly, and the
  development extra now carries the build backend required by offline wheel assembly.
- Runtime update discovery now selects the newest compatible llama.cpp rolling
  release with the complete expected asset set and GitHub SHA-256 digests,
  skipping unrelated semantic “latest” releases. Update and rollback also keep
  the managed configuration pointed at the selected runtime.
- Dashboard dialogs now manage focus, mobile navigation exposes its expanded
  state, and Hermes pin writes require both API authentication and the explicit
  config-write opt-in.
- Backend lifecycle control now refuses unknown configurations and recycled
  processes, keeps Docker access lazy and opt-in, sanitizes remote/MCP
  failures, and omits raw task text from routing bridge metadata. The main CI
  gate now enforces 75% total coverage and 70% for backends, MCP, and CLI/setup.
- `imperium doctor` now verifies the callable dependency capabilities used by
  the router, reports sanitized recovery guidance for broken namespace
  packages, and preserves its existing machine-readable dependency codes.
- The Windows bundle workflow now tests Python 3.12 and validates tag builds
  against package metadata instead of a stale hard-coded release version.
- Advanced dashboard navigation is always available, simple model choices stay
  filtered, pinned tool-path labels replace the older custom-harness wording,
  and leftover local debug telemetry has been removed.
- Managed subprocess fleet status now probes live process health, automatically
  retries crashed slots within the configured limit, and closes the alert
  drawer before navigating to recovery controls.
- Remote fleets now fail lifecycle requests immediately instead of waiting for
  a startup probe, and the dashboard shows external-server recovery guidance
  instead of non-functional start/stop controls.
- Agent Zero is now present in the canonical harness configuration, and its
  generated setup uses the supported Agent Zero 2.7 `other` provider with
  separate Docker-reachable Main and Utility Chat Completions URLs.
- Optional MCP installs now stay on the compatible 1.x SDK after 2.0 removed
  the FastMCP import surface used by Imperium.
- Docker Model Runner now declares tool support, so its Ornith Q8 model is no
  longer reported as tool-incapable.
- Managed llama.cpp processes now report stable startup/health failure codes,
  exit codes, restarts, and uptime, and clear stale errors after recovery.

### Security

- `GET /health` omits `config_path` for unauthenticated requests when
  `A0_LMM_ROUTER_API_KEY` is configured or when accessed from non-loopback hosts.
- `/harnesses/.../v1/...` unauthorized responses now use the OpenAI error JSON
  envelope.
- `/ui` now emits `Content-Security-Policy`, `X-Content-Type-Options`,
  `X-Frame-Options`, and `Referrer-Policy` headers, and unauthenticated
  localhost mutating routes reject cross-origin and simple form/plain-text CSRF
  requests.
- `Dockerfile` now installs non-editably, runs as non-root user `imperium`, and
  defines a `HEALTHCHECK`; `docker-compose.yml` pins persistent `/app/data`
  paths for `A0_FLEET_STATE_DB` and `A0_LMM_ROUTER_STATS_PATH`.

## [0.9.0] - 2026-07-17

### Added

- Per-target admission lanes with optional upstream `max_active` and
  `max_queue` limits, plus lane telemetry in fleet and routing APIs.
- Deterministic local-model evaluation through `imperium evaluate-models`,
  reusable ranking hints, and `GET /routing/evaluations`.
- The Models page can persist and rescan a shared GGUF directory; installed
  files from that directory are available in first-run setup and the local
  chat model selector.

### Changed

- Chat requests now share one final lifecycle across local, explicit,
  auto-selected, and harness-pinned targets; streaming holds admission until
  completion, failure, or client disconnect.
- The dashboard now renders real harness connections and lane capacity,
  filters Fleet rows, summarizes model/routing details, and loads independent
  status surfaces concurrently.
- Managed llama.cpp setup uses its configured models directory for the Qwen3
  first-run download and enables directory-backed model hot-swapping.

### Fixed

- Upstream requests now record their actual final result instead of bypassing
  telemetry or stopping at `forwarded_upstream`.
- Slot health probes run concurrently and reuse the configured TTL cache.
- Chat errors render their message instead of `[object Object]`, installed
  model details resolve from Cookbook data, and empty chat sends are disabled.
- Setup tests no longer depend on a machine-local `llama-server` executable
  when verifying offline runtime planning.
- Setup no longer crashes when Python is installed near the filesystem root.
- `STOP.bat` now replaces stale router processes reliably under Windows
  Terminal by validating the process that owns the configured port.
- Long installed-model names, metadata, and paths now wrap inside their
  dashboard cards instead of overflowing the card boundary.

## [0.8.0] - 2026-07-14

### Added

- A resumable Windows-first wizard that discovers hardware, existing model
  servers, llama.cpp installations, GGUF files, occupied ports, and prior
  Imperium configuration before proposing changes.
- Managed, versioned llama.cpp and Qwen3 1.7B Q8 installation with explicit
  consent, checksums, progress, smoke tests, repair, and rollback.
- A conservative 4K first-run context and live available-memory preflight that
  asks users to close other model servers or applications before retrying.
- A self-contained per-user Windows bundle and isolated clean-room validation
  path for systems without Python, Git, or Docker.
- An explicit application rollback launcher, release checksum verification,
  and third-party license notices for bundled/offline assets.
- A unified `GET /ui/status` readiness response and task-oriented Simple
  dashboard with a separate Advanced workspace.

### Changed

- Rebuilt first run as a six-stage flow and made native llama.cpp the default;
  Docker and existing servers remain optional.
- Added consistent icons, light/dark themes, English/Hebrew localization, RTL,
  responsive states, and browser-local chat persistence.
- Kept the authenticated `/orchestrator/*` API for compatibility, marked its
  responses deprecated, and removed it from dashboard navigation.
- Bundled the Agent Library dependency and an immutable fallback catalog so
  packaged installations expose the same four agents as source checkouts.

### Fixed

- Windows-reported adapter memory is no longer described as dedicated VRAM,
  and inferred Vulkan support retains its real evidence and confidence.
- Existing repository-local configuration is preserved during upgrade instead
  of incorrectly opening first-run onboarding.
- Setup storage and runtime failures return actionable remediation instead of
  unhandled errors or silent backend changes.
- Persisted runtime PIDs are verified against their executable, creation time,
  and model command before Imperium will stop them.

## [0.7.0] - 2026-07-11

### Added

- Built-in `GET /agents` catalog and `POST /agents/{id}/runs` endpoint backed
  by Pydantic AI through the router's own OpenAI-compatible Chat Completions
  surface.
- Per-agent routing intent, including local-only sovereignty, bounded input,
  and timeout handling. Agent traffic remains identifiable in routing
  analytics, including auto-upstream fallback records.

### Changed

- Windows setup/start/stop scripts now install the agent runner, derive its
  loopback self-call URL, and honor a configured router port when stopping.

## [0.6.0] - 2026-07-11

`__version__` never carried `0.6.0`: the bump in commit `54fbd99` went
`0.5.0` straight to `0.7.0`. This section records the work, not a version
the package ever reported.

### Added

- Ranked local candidate chains for deterministic failover when the preferred
  slot is unhealthy or cannot serve the request.
- A configurable health-probe TTL cache shared by routing and failover.
- Opt-in upstream-aware auto-routing that preserves local-first behavior and
  requires each upstream to declare its available models.

### Changed

- Routing decisions record ordered candidates, failover reason codes, and
  upstream forwarding outcomes without storing prompt bodies.
- Embeddings remain local even when automatic upstream fallback is enabled.

## [0.5.0] - 2026-07-05

### Added

- OpenAI-compatible `POST /v1/embeddings`, routed through the same local slot
  selection used by chat and exposed through MCP.
- A stdlib-only harness smoke command that verifies `/models` and a short
  completion for every configured dedicated connection.
- A minimal GitHub Actions gate for compilation and the hermetic test suite.

### Changed

- MCP now acts only as an authenticated HTTP client of the router instead of
  constructing a second backend manager and routing path.
- Harness setup and connection guides now live as expandable rows inside the
  Harnesses dashboard tab.
- Standalone config lookup now uses an explicit safe override or repository
  config, without inherited Agent Zero container paths.
- Removed unused legacy manager, token-budget/VRAM estimates, JSON request
  accounting, no-op cloud policy, and non-serving AirLLM registration.

### Fixed

- `START.bat` waits for Docker Desktop when available and degrades cleanly when
  it is not, while configuring Ornith as the primary Docker Model Runner model.
- `GET /v1/models` now probes local slots and serving upstreams concurrently,
  so unavailable targets consume one timeout window instead of accumulating.
- The development extra now installs `httpx` rather than the unrelated
  `httpx2` package, and provider smoke payloads omit removed routing fields.

## [0.4.0] - 2026-07-03

### Added

- Dedicated OpenAI-compatible URLs and setup manifests for Hermes, Pi, Agent
  Zero, and optional Claude Code local-mode harness connections.
- Canonical `conf/harnesses.yaml` profiles, legacy app-profile fallback, and
  opt-in authenticated atomic config writes with backups.
- Harness-first dashboard cards with pinned models, copyable setup, endpoint
  verification, last-seen state, and a guided add-harness form.

### Changed

- Clarified that harnesses own their internal roles; the router supplies one
  compute path per harness, with Agent Zero's chat/utility split as the only
  current exception.

### Fixed

- Pi and Hermes no longer need to bypass the router through raw model-server
  ports or share the generic auto-routing URL.

## [0.3.0] - 2026-07-03

### Added

- Best-effort NVIDIA GPU, CPU, and RAM telemetry in `GET /fleet/status`.
- Five-second hardware snapshot caching without blocking the ASGI event loop.

### Fixed

- Restored service startup and `/health` after the broken compute-monitor
  integration merged in PR #4.
- Preserved the existing `vram` response and safe fallback when hardware
  probes are unavailable.
