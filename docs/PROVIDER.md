# Standalone Provider Runbook

The standalone router is a local OpenAI-compatible provider and Fleet Manager
control plane: agent-aware state, bounded queueing, hardware telemetry, and
fleet status endpoints. It does not start or stop llama.cpp containers unless
fleet control is explicitly enabled.

## Endpoints

- `GET /health` remains open for probes.
- `POST /routing/request` returns the routing decision for an intent payload.
- `POST /v1/chat/completions` forwards non-streaming and streaming requests to
  the selected llama.cpp slot.
- `GET /agents` lists built-in prompt-backed agents without their prompts;
  `POST /agents/{id}/runs` executes one through the router's own Chat
  Completions endpoint.
- `GET /harnesses` and `GET /harnesses/{id}` emit secret-free setup manifests.
  Dedicated `.../v1/models` and `.../v1/chat/completions` paths pin one model
  per connection; see `HARNESSES.md`. The current Hermes GPU profiles do not
  load an mmproj and explicitly report `supports_vision: false`. Enabling
  vision requires a separate VRAM validation and profile change.
- `GET /fleet/status` returns the legacy local `queue`, per-lane `queues`,
  agent, request, slot, state, and local hardware summaries.
- `GET /fleet/agents` lists registered/observed agents.
- `POST /fleet/agents/register` registers an agent identity manually.
- `GET /compute/budget` returns local hardware headroom plus per-provider
  usage vs declared/live limits; see `COMPUTE-BUDGET.md`.
- `GET /routing/evaluations` returns the latest safe model-evaluation snapshot.
- `GET /backends` reports each upstream's capacity mode, limits, and any
  configuration error.
- `GET /diagnostics/report` returns an authenticated, read-only, versioned
  support report. It shares doctor checks and stable check codes with
  `imperium doctor --json`, and adds readiness, safe slot/runtime failure
  codes, CPU/RAM/GPU telemetry, backend, active-slot count, fleet-control
  state, and auth-enabled state.

When `A0_LMM_ROUTER_API_KEY` is set, every endpoint except
`/health`, the static dashboard (`/ui`, `/ui/assets/*`, `/ui/icons/*`) and `/.well-known/agent-card.json` requires the header below
(`/setup/*` instead takes a loopback client plus `x-setup-token`, not the bearer key):

```text
Authorization: Bearer <key>
```

## Sanitized Diagnostics

Use Advanced → Diagnostics to run current checks and download
`imperium-diagnostics-<UTC>.json`, or request the report directly:

```powershell
Invoke-RestMethod http://127.0.0.1:9000/diagnostics/report `
  -Headers @{ Authorization = "Bearer $env:A0_LMM_ROUTER_API_KEY" }
```

The endpoint always returns HTTP 200 for complete and partial diagnostic
collection. Inspect `ok`, `doctor.checks`, and `collection_errors`; each
partial failure has a stable sanitized code. Missing or invalid Bearer auth is
the only diagnostic condition that returns HTTP 401.

The report is built from an allowlist. It excludes configuration and model
paths, API keys, request headers, environment values, URL credentials,
prompts, responses, logs, and raw exception text. Export is evidence only: it
does not enable fleet control or start, stop, repair, or reconfigure a server.

## Hardware Telemetry

`GET /fleet/status` preserves the existing `vram` object:

```json
{
  "total_gb": 24.0,
  "used_gb": 6.0,
  "available_gb": 18.0,
  "source": "nvidia-smi"
}
```

It also returns an additive `compute` object with a Unix timestamp, per-GPU
MiB/utilization/temperature fields, CPU utilization, and RAM totals in MiB.
NVIDIA data comes from `nvidia-smi`; CPU and RAM data come from `psutil`.
`compute.console_input_age_ms` is the milliseconds since the last input event
in the active Windows console session. `0` is a verified measurement. JSON
`null` means the session or the reading could not be verified, including a
non-Windows host, a service session, a session mismatch, a console change
during the read, an ambiguous tick pair whose forward arc is not strictly shorter than the opposite arc (including last tick 0 and current tick `0xFFFFFFFF`), or an API failure. A
genuine short rollover stays a short elapsed time. The field stores
elapsed time only. `tier_proposal` is a separate observation (`mode: observe`)
naming the tier change Imperium would propose and why. It uses distinct fresh
hardware samples, a verified runtime compute tier when one has been published,
a read-only ready-work demand source when one is configured, and existing
managed reservations such as a Studio lease. With no demand source the reason
is `demand_unknown`. A repeated read of a cached hardware snapshot does not
count as another stable sample. Hardware samples are ordered by
measurement time. A foreground input age of five seconds or less is an
observation assumption for proposing yield; ADR 0009 sets the interactive
promotion budget and does not define that release threshold.
Missing or stale readings do not propose a promotion. The field does not
load, stop, pin, or dispatch work. `workload_forecast` is another
observation: a verified Studio intent or phase, game, or Hermes signal
plus bounded local statistics can name a preparation step. Without that
signal the reason is `forecast_unknown`. An announced phase adds its
historical demand. A running phase adds only the increase over demand
already attributed to it, and missing attribution keeps the measured
baseline. The GPU lease snapshot is not that signal. Usable preparation lead reaches
only the first later reading in the same workload that actually crosses the
threatened reserve; unchanged free VRAM is a false preparation alert.
`observation_sources` reports `studio_lifecycle` when an isolated Studio
attempt boundary is connected, and `absent` for each reader that is not
configured. A finished attempt is not an upcoming signal.
`POST /fleet/workload-events` accepts a loopback bearer event from a
separate process. The route rejects the write when the bearer key is
missing or the router has no key configured. Other fleet routes keep
their existing authentication. An invalid event field type is rejected.
A completion after a recorded failure does not enter the learned history.
A replayed intent for a retained failed or completed attempt is a duplicate
and leaves the newer open intent in place.
`workload_events` reports delivery. A sample enters the
learned history only when the event carries isolated measured demand.
The forecast does not
prepare files or change a model. Snapshots are cached for five seconds and
collected outside the ASGI event loop. If a probe fails, fleet status remains
HTTP 200 and reports explicit unavailable values. Hardware telemetry is local
to the router host; remote fleet hosts are not probed.

When opt-in fleet control has already initialized a managed slot,
`GET /fleet/status` adds a safe `runtime` object to that slot. It contains
only `running`, `healthy`, `failure_code`, `exit_code`, `restart_count`, and
`uptime_s`; commands, environment variables, model paths, logs, and prompts
are never included.

## Windows

From the repository root:

```powershell
.\scripts\run_provider.ps1 -InstallDeps
```

With a local API key:

```powershell
.\scripts\run_provider.ps1 `
  -HostName 127.0.0.1 `
  -Port 9000 `
  -ApiKey "change-me" `
  -InstallDeps
```

Release smoke (sanitized JSON; live model required):

```powershell
.\scripts\smoke_provider.ps1 -ApiKey "change-me" -RequireLive -JsonOutput output\evidence\provider.json
python .\scripts\smoke_harnesses.py --api-key "change-me" --rc --harness hermes --json-output output\evidence\hermes.json
```

`SETUP.bat` installs the agent runner extra. `START.bat` derives
`A0_LMM_ROUTER_AGENT_BASE_URL` from the configured bind URL unless `.env`
overrides it. When `conf/hermes_gpu_profiles.yaml` exists, `START.bat` enables
fleet control unless the variable was already set, so the watcher starts in
the router lifespan; set `A0_LMM_ROUTER_HERMES_WATCHER=0` to disable only the
watcher.

`STOP.bat` calls `imperium shutdown`. The router first stops the watcher and
automatic restart loop, drains accepted requests, and stops managed model
processes. The CLI then terminates only the router whose saved PID, process
creation time, executable, and command identity all match. A mismatched or
unverifiable owner is left running and produces a stable failure code; STOP
does not kill a process based on port ownership alone. The CLI waits up to 180
seconds for the drain request; on timeout it reports `router_drain_timeout`
and leaves the verified router process running.

### Background startup on Windows

`scripts\imperium_autostart.ps1` registers the Task Scheduler task
`Imperium_Router`. Install it once from the stable Imperium folder, after
`SETUP.bat` and one successful manual start:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\imperium_autostart.ps1 -Action install
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\imperium_autostart.ps1 -Action status
```

Installation copies the launcher to
`%LOCALAPPDATA%\Imperium\autostart\imperium_autostart.ps1` and points the task
at that copy and at this folder. `START.bat` and `-Action on` refresh that copy.
The default `logon` mode needs no administrator access and starts when this
Windows user signs in, including the first sign-in after a reboot. `-Mode boot`
starts before sign-in; it needs an elevated install and uses the same user with
an S4U token. Verify boot mode on the real machine before relying on it.

The task supervises one foreground router, restarts it after an unexpected
exit, and has no execution time limit. It loads the root `.env`, then
`%LOCALAPPDATA%\Imperium\.env`, and picks the same config, Python runtime,
bind, agent URL, and fleet-control default as `START.bat`. It never opens a
window and never runs setup.

There are two ways for Imperium not to run:

- **Stopped** (`STOP.bat`, and `SETUP.bat` and rollback, which call it):
  `STOP.bat` writes `%LOCALAPPDATA%\Imperium\autostart\paused` before the
  verified drain, so the supervisor does not restart the router. Autostart
  stays on: the next sign-in or boot, or `START.bat`, clears the marker and
  starts Imperium again.
- **Off** (`-Action off`): disables the task, then runs `STOP.bat`. It stays
  off across reboots until `START.bat` or `-Action on`. Uninstall turns off
  the task of the folder it removes.

`START.bat` with autostart installed for its folder turns it on and lets the
supervisor run the router in the background. When the router is already
running, it only turns autostart back on. Without an installed task for that
folder, `START.bat` runs the router in its own window as before.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\imperium_autostart.ps1 -Action off
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\imperium_autostart.ps1 -Action on
```

## WSL Or Linux Server

From the repository root:

```bash
./scripts/run_provider.sh --install-deps
```

With a local API key:

```bash
./scripts/run_provider.sh \
  --host 127.0.0.1 \
  --port 8096 \
  --api-key "change-me" \
  --install-deps
```

Release smoke:

```bash
./scripts/smoke_provider.sh --api-key "change-me" --require-live --json-output output/evidence/provider.json
python scripts/smoke_harnesses.py --api-key "change-me" --rc --harness hermes --json-output output/evidence/hermes.json
```

The provider result contains statuses and HTTP codes, never response or prompt
bodies. Harness schema v2 distinguishes endpoint evidence from installed and
stable versions and a real-client canary. RC mode checks models, chat, stream,
an actual tool call, the installed version, and the client canary for every
explicitly required harness. The official stable lookup is compared and
reported when available but never makes an otherwise valid RC network-bound.
Missing harnesses and missing client evidence are failures; only Hermes has a
client canary in this release.

## Public Bind Safety

Public binds such as `0.0.0.0` require `A0_LMM_ROUTER_API_KEY`. The service
refuses to start otherwise. For a temporary isolated lab you may pass
`-AllowPublicNoAuth` or `--public-no-auth`, which sets
`A0_LMM_ROUTER_ALLOW_PUBLIC_NO_AUTH=1`.

Do not use public no-auth mode on a shared network.

## Environment Example

See `conf/standalone_provider.env.example`.

Minimum useful values:

```text
OBSERVER_HOST=127.0.0.1
OBSERVER_PORT=9000
A0_LMM_ROUTER_CONFIG=conf/llama_cpp_servers.yaml
A0_LMM_ROUTER_API_KEY=change-me
A0_FLEET_MAX_QUEUE=32
# Router address used by the MCP bridge:
A0_LMM_ROUTER_BASE_URL=http://127.0.0.1:9000
# Full OpenAI-compatible URL used by built-in agent runs:
A0_LMM_ROUTER_AGENT_BASE_URL=http://127.0.0.1:9000/v1
```

## Dependency Map

Runtime dependencies are declared in `pyproject.toml` and installed by
`pip install -e .`: `aiohttp` for upstream forwarding, Starlette/Uvicorn for
HTTP serving, Pydantic for schemas, PyYAML for fleet configuration, and
`psutil` for cross-platform CPU/RAM telemetry. Optional Docker and MCP support
remain in the `[docker]` and `[mcp]` extras. Install `.[agents]` to enable the
Pydantic AI runner used by `POST /agents/{id}/runs`.

## Agent library

Agent runs call the router asynchronously through
`A0_LMM_ROUTER_AGENT_BASE_URL`, carry the configured role/task intent, and
have a 64 KiB input limit plus a 120-second timeout. Requests finish as
`completed`, `failed`, or `rejected`; `GET /routing/analytics` retains the
selected upstream and admission lane together with `app_id=agent_library`
and the agent id. Agent prompts are never returned by `/agents` or saved in
telemetry.

## Admission lanes

Local GPU and CPU targets use one queue per slot, `local:<slot_id>`. The
concurrency ceiling is that llama-server's live `total_slots` from `/props`
(`GET /fleet/capacity`). `scribe` keeps `local:scribe`. An upstream with
`max_active` gets its own in-memory `upstream:<name>` lane; `max_queue`
defaults to 32. An upstream without `max_active` delegates capacity to the
provider and must omit `max_queue`. Invalid upstream entries remain visible
through `GET /backends` with `config_error` but never serve inference.

Admission is per process. Run one router worker when the configured limits
must be hard global limits. The router never starts or stops an upstream.
Every allocated chat response, including errors, carries
`X-A0-Request-ID` and `X-A0-Admission-Lane`.

## Model evaluation

Run the deterministic evaluator manually; it never executes model-generated
code and does not use an LLM judge:

```powershell
python -m local_model_router evaluate-models
```

Only reachable local models are evaluated. Results are stored in the existing
snapshot store, reused while the model/runtime/hardware fingerprint is
unchanged, and exposed safely through `GET /routing/evaluations` and
`GET /routing/models`. Prompts, responses, and sensitive content are not
stored. Use `--force` to refresh an unchanged model.

## Update Guide

1. Pull the updated standalone router files.
2. Re-run `scripts/run_provider.ps1 -InstallDeps` or
   `scripts/run_provider.sh --install-deps` to refresh Python dependencies.
3. Keep `conf/llama_cpp_servers.yaml` outside automated overwrites if it
   contains machine-specific host or port settings. For managed Hermes GPU
   swapping, also preserve the ignored `conf/hermes_gpu_profiles.yaml`; it is
   the model-specific source of truth. `conf/hermes_gpu_state.json` stores only
   the last working profile id and successful load generation and is not proof
   that a model is currently loaded.
4. Restart the provider process.
5. Run the smoke script before pointing clients at the provider.

Managed Windows runtime updates query recent llama.cpp rolling releases and
verify every expected backend asset against its GitHub SHA-256 digest:

```text
imperium update --check
imperium update --tag b12359 --yes
imperium rollback
```

Upstream `v1.0.0` is a source release with no Windows binaries; the matching
rolling binary build is `b12359` (CUDA 12.4 assets). Running `imperium update`
without `--tag` selects the newest verified rolling build inside the 20-release
API window, which is already past `b12359`, so pin `--tag b12359` when targeting
the `v1.0.0` binary baseline. `imperium rollback` restores the previous pinned
runtime and updates the managed configuration path with it. Optional Docker
backend defaults (`ghcr.io/ggml-org/llama.cpp:server-cuda` and `:server`) stay
on upstream floating tags unless an operator pins `global.docker_image_gpu` or
`global.docker_image_cpu` explicitly.

## Local llama.cpp vs upstreams

Local GGUF inference is owned by the llama.cpp fleet
(`conf/llama_cpp_servers.yaml`), not by a local Ollama process.

| Path | Use for |
| --- | --- |
| Managed / subprocess `llama-server` | Local GGUF models (Hermes, Chat, `auto`) |
| `ollama_cloud` in `conf/upstreams.yaml` | Hosted / free Ollama Cloud models (`OLLAMA_API_KEY`) |
| Local `ollama` HTTP upstream | Optional only if you deliberately want that server; do not use it as the primary local GGUF path |

Recommended operator shape on Windows + NVIDIA:

1. Install a managed CUDA runtime (`imperium setup` / `SetupEngine.install_runtime("cuda12")`).
   Binary lands under `%LOCALAPPDATA%\Imperium\runtime\llama.cpp\versions\<tag>-cuda12`.
2. Set `global.backend: subprocess` and `global.llama_cpp_path` to that version directory.
3. Enable `A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1`, then
   `POST /fleet/slots/{id}/start` (or the dashboard Start control).
   With `global.auto_restart: true`, Imperium live-probes subprocesses it
   started and retries crashes up to `global.max_restart_attempts`. Start,
   stop, watcher swaps, and auto-restart use the same per-slot coordinator;
   restart stays suspended throughout a swap, and an explicit Stop remains
   stopped. `global.auto_start: false` still requires the first Start action
   after Imperium launches.
4. Keep `A0_LMM_ROUTER_ENABLED_UPSTREAMS` empty for local-only, or set
   `ollama_cloud` when cloud models are needed. Do not enable local `ollama`
   just to serve a GGUF that llama.cpp can load.

### Hermes single-GPU profile swapping

For the managed Hermes path, keep `slot_chat` infrastructure-only in
`conf/llama_cpp_servers.yaml`:

```yaml
- id: slot_chat
  port: 8080
  host: 127.0.0.1
  role: chat
  hermes_gpu_profile: local
  enabled: true
  router_mode: false
```

Copy `conf/hermes_gpu_profiles.example.yaml` to the ignored local
`conf/hermes_gpu_profiles.yaml` and replace its paths. That file owns GGUF and
chat-template paths, llama.cpp load flags, capabilities, and output defaults.
The example does not pin a context cap. Solo Hermes uses the live pool minus
the KV margin. A Pi fanout reservation splits that window (ADR-0026). Hermes
reads `n_ctx` from the router; Imperium does not edit Hermes `config.yaml`. Keeping those fields out of the slot prevents two copies
of `extra_args` from drifting. The one-time migration may retain one backup of
the old local fleet config; normal swaps update only process memory and the
small atomic state file, not YAML or per-swap backups.

Each profile may also set:

- `compaction_threshold_ratio`, default `0.70` when omitted or invalid.
- `reasoning_default`: `off`, `low`, `medium`, or `high`. Omitted or unknown
  means `off`, so an older profile file does not start advertising thinking.
  The OBLITERATED example stays `off`.
- `reasoning_efforts`, a map of those levels to llama.cpp request fragments.
  The built-in map is model-agnostic: `chat_template_kwargs.enable_thinking`,
  plus `thinking_budget` 1024 / 8192 / 32768 for low / medium / high. `off`
  sets `enable_thinking` false. A profile replaces a level entirely; unknown
  levels are ignored. This map is not applied to chat requests yet.

`GET /v1/models` reports those facts on `ornith`, `uncensored`, and `local`.
Tools, vision, and JSON come from the profile. Reasoning support is true when
the default is low, medium, or high. The compaction token count uses measured
`effective_n_ctx` while that profile is loaded, and the configured context
otherwise. `local` shows the loaded profile after a swap, and the `ornith`
profile when nothing is loaded. The session follower still treats the name
`local` as the `ornith` profile. Extra fields stay under `capabilities` and
`meta`.

The watcher reads Hermes SQLite in read-only mode and considers at most 32
open, non-archived sessions whose `COALESCE(last_activity_at, started_at)` is
within 15 minutes. The newest recognized selection wins,
but `cron`, `kanban` and `subagent` sessions count only when no interactive
session qualifies. With no recent
selection, a healthy model stays loaded; a cold slot uses `default_profile`.
A read error is a warning and does not evict a healthy model.

Before stopping, Imperium validates the target GGUF and template, closes the
slot to new requests, and drains accepted non-streaming and streaming work.
New requests receive an OpenAI-compatible 503 error with code
`gpu_swap_in_progress` and `Retry-After`. After 60 seconds the phase becomes
`waiting_for_requests`, but the active response is not cancelled. Stop, port
release, process health, process identity, and loaded model identity must all
be verified before the connection pin changes.

A target receives at most three start attempts with 15- and 60-second
backoff. MTP is an optimistic first attempt for configured profiles, not a
compatibility guarantee: when that load fails, the next attempt uses the same
GGUF without speculative flags. Path, port-ownership, and process-ownership
failures do not justify an MTP retry. After target failure, Imperium tries once
to reload the previous working profile; it still returns the requested target
as failed and never silently answers with the restored model. Exhaustion leaves
the watcher in a stable failed state until the target/profile changes or an
explicit Start resets the budget. Between swaps, a valid change to the profile
file is reloaded and resets that budget; unchanged polling does not.

Startup and swap logs use **local** for the primary profile and report the
verified GGUF name separately as **loaded_model**.

The dashboard combines the `/ui/status` GPU state with the `/harnesses`
connection pin. It shows `desired`, pin, `loaded`, phase, elapsed time,
attempt, next-attempt time, retry delay, and failure code. `loaded` comes from
live process, health, and model-identity checks; the state file is not loading
evidence. After a load, Imperium tries to read effective context from
llama.cpp `/props`, then falls back to positive live `/v1/models` metadata.
The `/props` field is an Imperium probe, not a promised llama.cpp schema. If
neither probe supplies a value, `effective_n_ctx` remains `Unknown` while
`configured_n_ctx` remains separately visible.

An explicit client `max_tokens` or `max_completion_tokens` is preserved.
When neither is present, the selected profile may supply a default (`local` is
configured for 16,384 in the example). Profiles also clamp unsupported
`reasoning_effort` values using explicit `supported_reasoning_efforts` or
automatic Jinja template / `--reasoning off` inspection (emitting
`X-A0-Router-Reasoning-Effort-Clamped`), and any unconfigured upstream Jinja
`reasoning_effort` rejection is returned as `400 unsupported_reasoning_effort`
rather than a generic `500`. Avoid `--repeat-penalty > 1.05` on tool-enabled
profiles so JSON tool calls remain intact. A `finish_reason=length` remains
intact and the dashboard warns that the answer may be incomplete. Current
profiles declare `supports_vision: false` because no mmproj is loaded.

Unload any other GPU-resident copy of the same weights (for example a local
Ollama load) before starting the subprocess slot, or VRAM fit will fail.

## Client Base URL

Point OpenAI-compatible clients at:

```text
http://127.0.0.1:9000/v1
```

Use the configured API key as the client API key. For clients that only support
an API-key field, set it to the same value as `A0_LMM_ROUTER_API_KEY`.
