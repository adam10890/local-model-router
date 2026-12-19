# Imperium (local-model-router)

**A local-first model router: one OpenAI-compatible gateway in front of your
local llama.cpp fleet — with explainable routing, health/failover, and a
fleet-manager control plane.**

Give every local AI harness a stable router URL pinned to its compute model:

```text
http://127.0.0.1:9000/harnesses/hermes/v1
http://127.0.0.1:9000/harnesses/pi/v1
```

The generic `http://127.0.0.1:9000/v1` surface remains available for clients
that intentionally want aliases and automatic routing.

## Why

Local AI setups accumulate tools, and every tool wants its own model wiring.
Swapping a model means touching N configs; a dying server means N broken
tools. A router inverts that: tools talk to one stable endpoint, the router
decides which local model serves each request, explains the decision, and
fails over when slots get unhealthy.

Imperium should maximize useful local compute automatically: a cheap model
can stay ready while idle, a strong model serves interactive chat, and
bounded sub-tasks can use smaller models in parallel when that is faster
and good enough. Hermes is the primary client; other runtimes are clients
of the same router, not owners of Imperium. Default path is simple Start;
advanced llama.cpp control comes second and must not break that path.
Wrong answers matter more than slow ones. Product changes need the
founder’s explicit approval.

Imperium is a standalone local-first router; Hermes is the primary client
harness, and [Agent Zero](https://github.com/agent0ai/agent-zero), Pi, and
Claude Code connect as OpenAI-compatible clients.

Decision records: [`docs/adr/`](docs/adr/).

## Status

**0.16.5 - Measured models, task disclosure, honest readiness, and llama.cpp v1.0.0 (`b12359`) runtime pin.** Product outcomes and
1.0 beta exit gates live in [`GOALS.md`](GOALS.md). Recorded gate evidence
lives in [`docs/1.0-beta-evidence.md`](docs/1.0-beta-evidence.md). Sequence
of accepted work: [`docs/1.0-beta-roadmap.html`](docs/1.0-beta-roadmap.html).

Herdr-inspired development proposals: [design](docs/herdr-development.md),
[TODO](docs/herdr-todo.md), and [work plan](docs/herdr-work-plan.md). These are
planning documents, not shipped features or a replacement beta roadmap.

What works today:

| Surface | Endpoint | Notes |
|---|---|---|
| Health | `GET /health` | open, no auth |
| Slots | `GET /slots`, `GET /health/slots` | fleet view + live probes |
| Routing (dry-run) | `POST /routing/request` | explainable capability-aware intent routing |
| Routing preview | `GET /routing/preview` | which slot a role would get |
| Routing catalog | `GET /routing/models`, `GET /routing/models/{id}`, `GET /routing/evaluations`, `GET /routing/analytics` | safe model cards, deterministic evaluation hints, recent decisions, latency/fallback/cache stats |
| Legacy orchestration | protected `/orchestrator/*` | deprecated compatibility API; hidden from the dashboard, with no removal date assigned |
| Agent library | `GET /agents`, `POST /agents/{id}/runs` | four built-in prompt-backed agents through router-selected models; runner included in Windows bundles |
| OpenAI-compatible | `GET /v1/models`, `POST /v1/chat/completions`, `POST /v1/embeddings` | aliases + live/upstream models; chat streaming and local embedding forwarding |
| Harnesses | `GET /harnesses`, `GET /harnesses/{id}`, dedicated `.../v1/models` + `.../v1/chat/completions` | one connection pin per path; Hermes may update its in-memory pin after a verified GPU profile load |
| Fleet Manager | `GET /fleet/status`, `GET /fleet/agents`, `POST /fleet/agents/register` | agent identity, per-target bounded queueing, SQLite + cached GPU/CPU/RAM telemetry |
| Fleet control (opt-in) | `POST /fleet/start`, `POST /fleet/stop`, `POST /fleet/slots/{id}/start` + `/stop` | coordinated start/stop; enabled explicitly or by `START.bat` when the local Hermes GPU profile file exists |
| Backends | `GET /backends` | local fleet + configured upstreams with capabilities and capacity mode |
| Compute budget | `GET /compute/budget` | local hardware headroom + per-provider usage vs declared/live limits |
| App profiles | `GET /apps` | per-client routing policy |
| Config preview | `GET /config/preview` | secrets redacted |
| Simple dashboard | `GET /ui` | Home, Chat, Models, Connections, and a global configuration/system alert center; light/dark, English/Hebrew, LTR/RTL |
| Advanced dashboard | `GET /ui#/advanced/fleet` | Fleet, Routing, Configuration, and Diagnostics |
| Readiness | `GET /ui/status` | categorized issues plus Hermes desired/loaded GPU state, swap phase, retry timing, and measured context |
| Sanitized diagnostics | `GET /diagnostics/report` | authenticated, read-only support report with doctor checks, readiness, slots/runtime failure codes, and CPU/RAM/GPU data; no paths, credentials, prompts, responses, headers, environment values, logs, or raw exceptions |
| First-run setup | loopback-only `/setup/*` | hardware discovery, reviewed plan, managed downloads, progress, cancellation, and smoke test |
| Cookbook | `GET /cookbook` | scans your GGUF folder, VRAM fit math, per-role model recommendations with confidence grades |
| A2A | `GET /.well-known/agent-card.json`, `POST /a2a` | agent card + skills for agent-to-agent use |
| OpenAPI schema | `GET /openapi.json` | generated OpenAPI 3.1.0 schema covering live router, harness, setup, and fleet routes (honors bearer auth) |
| MCP | `python -m local_model_router mcp` | Streamable HTTP MCP server (port 8095, `[mcp]` extra) |

**Three surfaces, one rule:** the OpenAI-compatible API is for model clients;
MCP is for tool-using agents; A2A is for agent-to-agent collaboration. All
three reuse the same routing engine — no duplicate policy.

**Model names:** send an alias - `auto` (capability-aware routing),
`chat`/`deep`, `fast`/`utility`, `coder`, `embedding`, `scribe` - and the
router picks the slot and model. Send any other model id and it passes through
verbatim to the selected slot (Router Mode fleets can hot-swap to it). Send
`<upstream>/<model>` (e.g. `ollama/llama3.3:70b`) to target an upstream
backend configured in `conf/upstreams.yaml` — one `openai_compatible`
adapter covers Ollama, vLLM, LocalAI, and LM Studio.

Keep optional providers disabled in the committed defaults and enable them per
machine with `A0_LMM_ROUTER_ENABLED_UPSTREAMS` (comma-separated). Prefer
`ollama_cloud` for hosted / free Ollama Cloud models. Local GGUF serving uses
the llama.cpp fleet (`subprocess` / managed CUDA runtime), not a local Ollama
process — see `docs/PROVIDER.md`. Unknown names are ignored.

An upstream may declare `max_active` and `max_queue`. Bounded upstreams use an
independent `upstream:<name>` admission lane; upstreams without those fields
manage their own capacity and never consume the local VRAM queue. DMR ships at
4 active and 32 queued requests. Harness pins remain authoritative.

**Routing strategies:** `auto` uses the local catalog to rank slots by
capabilities (`tools`, vision payloads, JSON mode, context size), health,
latency hints, quality hints, resource cost hints, app profile, and privacy
flags. Supported strategies are `balanced_local` (default), `fastest`,
`quality`, and `economy`. Decisions expose reason codes, score inputs, and
response headers for requested model, resolved model, selected slot, selected
strategy, cache status, request ID, and admission lane. When an evaluation
snapshot exists, its quality, latency, reliability, and resource-fit evidence
feeds the same ranking strategies and adds `evaluated_model_score`.

**App profiles:** identify your client with the `X-App-Id` header and
`conf/apps.yaml` controls its default model and allowed models. Unknown apps
get the permissive default profile. Dedicated harness connections instead use
`conf/harnesses.yaml`; their URL overrides client model and role hints.

**Prompt cache:** disabled by default. Set `A0_LMM_ROUTER_PROMPT_CACHE=1` to
enable an in-memory deterministic cache for non-streaming requests with
`temperature=0` or a fixed `seed`. Cache data is process-local and prompt
bodies are never written to telemetry.

**Legacy orchestration:** V1 coordination remains available for compatibility
and returns `Deprecation: true`, but it is no longer shown in the dashboard.
It writes plan/ticket workspaces under `A0_AGENT_ORCH_DIR` (or temp by default), creates draft
`compose.plan.yaml` files, snapshots relevant DOX chains, and writes
`WAKE.json` when the planner should resume. Sub-agent runners can report
instance status/heartbeats for the dashboard and Agent Zero through
`POST /orchestrator/instances/{id}`. Tickets and instances may carry
persona metadata (`persona_id`, `persona_name`, `persona_prompt_path`) so a
runner can prepend a fixed role prompt before task-specific instructions. It
does not run Docker. See `docs/future-orchestration.md` for the replacement
gates; the `/agents` library below is separate and is not deprecated.

## Built-in agent library

Source installations can add the optional runner and point its self-call at
this router. Self-contained Windows bundles already include it:

```powershell
.venv\Scripts\pip install -e ".[agents]"
$env:A0_LMM_ROUTER_AGENT_BASE_URL = "http://127.0.0.1:9000/v1"
```

On Windows, `SETUP.bat` installs the `[agents]` extra and `START.bat` derives
that self-call URL from `OBSERVER_HOST` and `OBSERVER_PORT` when it is not
already set in `.env`.

List the built-in agents and run one with input supplied in the request:

```powershell
curl http://127.0.0.1:9000/agents
curl -X POST http://127.0.0.1:9000/agents/code-review/runs `
  -H "Content-Type: application/json" `
  -d '{"input":"Review this diff: ..."}'
```

The catalog supplies each agent's role, task type, routing strategy, and
optional `local_only` policy. Calls carry `X-App-Id: agent_library` and the
agent id through normal routing analytics. With
`A0_LMM_ROUTER_AUTO_UPSTREAMS=1`, agents without `local_only` may use a
declared upstream only after local routing is exhausted; local-only agents
never leave the fleet. Input is limited to 64 KiB and a run times out after
120 seconds. Prompts are not exposed by the catalog or stored in telemetry.

**CLI:** `imperium [serve|shutdown|setup|doctor|list-models|test-route|evaluate-models|config-check|update|rollback]`

Evaluate each reachable local model with deterministic instruction, JSON,
tool, coding, scribe, or embedding checks:

```powershell
imperium evaluate-models --base-url http://127.0.0.1:9000
```

The evaluator runs sequentially, reuses unchanged fingerprints, never executes
generated code, and stores only aggregate metrics—never prompts or responses.

Until P0 gates in `GOALS.md` pass, prioritize stability and recorded evidence
in `docs/1.0-beta-evidence.md`. Deferred after beta: per-app API keys, rate
limits, Prometheus-style `/metrics`, orchestration replacement, and one-click
cookbook apply-recommendation.

## Windows first run

Download the Windows release ZIP, extract it, and run
`Install-Imperium.bat`. The bundle supplies a private Python runtime and opens
a six-stage browser wizard. Native llama.cpp is recommended; Docker is
optional and is never started automatically. Every download shows its source,
license, size, destination, estimated fit, and configuration preview before
consent. Qwen3 1.7B Q8 is the first-run default with a conservative managed
4K context. If current free memory is too low, setup asks the user to close
other model servers or applications and scan again before it starts llama.cpp.
The Model step and Models > Installed page share the same local GGUF folder
setting. Choosing a populated folder rescans it immediately and makes those
installed files selectable during first run and in Chat, without downloading
the generic starter model. Long model names and paths wrap inside their cards.

The application installs under `%LOCALAPPDATA%\Programs\Imperium`. Models,
state, backups, and managed configuration live under
`%LOCALAPPDATA%\Imperium`. The previous application version is retained for
rollback. Run `Rollback-Imperium.bat` from an extracted release or installed
folder to atomically swap the active and previous application versions.

To start Imperium in the background after you sign in to Windows, install
`scripts\imperium_autostart.ps1` once. `STOP.bat` stops Imperium until the next
sign-in or `START.bat`; `-Action off` turns autostart off. See
[the provider runbook](docs/PROVIDER.md#background-startup-on-windows).

Useful recovery commands:

```powershell
imperium setup --status
imperium setup --repair
imperium doctor --json
imperium update --check
imperium update --yes
imperium rollback               # managed llama.cpp runtime
.\Rollback-Imperium.bat          # Imperium application
```

The Advanced → Diagnostics page runs the same checks through the protected
`GET /diagnostics/report` endpoint and can download
`imperium-diagnostics-<UTC>.json`. The exported report is intended for support:
it contains stable status/failure codes and operational resource totals, but
never configuration paths, secrets, request headers, prompts, responses, log
content, environment values, URL credentials, or raw exception text. It does
not start or repair a model server; server recovery continues to respect the
fleet-control opt-in.

## Developer quickstart

Source development requires Python 3.10+. Existing repository configuration
is preserved; otherwise `START.bat` opens the first-run wizard.

```powershell
# 1. install
python -m venv .venv
.venv\Scripts\pip install -e ".[dev,mcp,agents]"

# 2. start or continue setup
.venv\Scripts\imperium setup
# → http://127.0.0.1:9000/ui#/setup
```

Or use the wrapper scripts: `scripts\run_provider.ps1` (Windows),
`scripts/run_provider.sh` (WSL/Linux), plus `smoke_provider.*` for a
post-start check and `scripts/smoke_harnesses.py` to verify every configured
dedicated harness connection. Release validation adds `--require-live` (or
`-RequireLive`) and a JSON output path; harness RC runs require explicit
`--harness` filters and fail on a missing stream or tool call.

## Calling it from the OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:9000/v1", api_key="local")

resp = client.chat.completions.create(
    model="auto",  # or: chat, deep, fast, coder, embedding — or an exact model id
    messages=[{"role": "user", "content": "Write a short Python function."}],
)
print(resp.choices[0].message.content)
```

## Fleet control (optional)

By default the router only **routes** — your llama.cpp fleet is started by
you (compose files, scripts). Set this in `.env` to let the router also start
and stop slots from the API or dashboard. On Windows, a local
`conf/hermes_gpu_profiles.yaml` is also an explicit opt-in: `START.bat`
enables fleet control unless the variable was already set. Set
`A0_LMM_ROUTER_HERMES_WATCHER=0` to keep fleet control on while disabling the
Hermes watcher. Set `IMPERIUM_SWAP_WAIT_SECONDS` (up to `60`, fallback
`A0_LMM_ROUTER_SWAP_WAIT_SECONDS`) to wait briefly when a Hermes GPU model swap
is already loading instead of failing immediately with `503 gpu_swap_in_progress`.

```text
A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1
```

What "start" does follows `global.backend` in `conf/llama_cpp_servers.yaml`:

- `docker` — the router starts real llama.cpp containers, rendering the full
  flag set from the slot config (GPU layers, context, flash attention,
  router mode, MTP). Requires `pip install -e ".[docker]"` and a running
  Docker daemon.
- `subprocess` — spawns local `llama-server` processes.
- `remote` — registers and health-checks servers you started yourself
  (no process control). The dashboard hides start/stop controls for this
  backend and directs recovery to the external server manager.

The endpoints honor the API key like everything else, and the dashboard
shows start/stop buttons per slot only when the flag is on.

For a single-GPU Hermes setup, copy
`conf/hermes_gpu_profiles.example.yaml` to the ignored local file
`conf/hermes_gpu_profiles.yaml`. The fleet slot `slot_chat` then owns only
infrastructure such as host, port, and role. The profile file owns each
model's GGUF path, chat template, load flags, capabilities, context request,
and default output budget. No current profile loads an mmproj, so the
configuration reports `supports_vision: false`.

The watcher follows the newest open, non-archived Hermes session active in the
last 15 minutes. A `cron`, `kanban` or `subagent` session counts only when no
interactive session qualifies. With no recent session it keeps a healthy loaded model; on a
cold start it uses the configured default profile. A swap closes the slot to
new work, returns OpenAI-compatible `503 gpu_swap_in_progress` responses with
`Retry-After`, and lets existing non-streaming or streaming responses finish.
After 60 seconds the status changes to waiting, but Imperium still does not
cut the active response. Loading is limited to three attempts with 15- and
60-second backoff; a failed MTP attempt retries the same GGUF without
speculative flags. If the target still fails, Imperium attempts one reload of
the previous working profile and reports the requested target as failed.

The dashboard combines `/ui/status`, `/harnesses`, and `/v1/models` to keep
three identities separate: the Hermes selection (`desired`), the connection
pin, and the GGUF proven healthy by the live process (`loaded`). The status and
model metadata also expose `configured_n_ctx`,
`effective_n_ctx`, and the measurement source. An unmeasured effective context
is `Unknown`; the configured 128K value is not presented as measured. Ornith's
16,384-token output default applies only when a client omitted both completion
limit fields, and an explicit client limit is preserved.

`STOP.bat` asks the router to stop the watcher, drain requests, and stop only
managed processes whose PID, creation time, and executable still match their
ownership records. It then stops the verified router process. It never kills
an arbitrary listener merely because it owns a configured port. If the drain
request does not finish within three minutes, the command reports
`router_drain_timeout` and leaves the verified router running.

## Compute Budget

One place tracks all available compute — the local llama.cpp fleet plus
configured subscription/upstream providers — and routing stays aware of it.
Declare rolling-window `limits` (`"5h"`/`"7d"`, `max_tokens`/`max_requests`)
on an upstream in `conf/upstreams.yaml`, or rely on the live Codex/ChatGPT
usage reader for the `codex` subscription entry (reads `~/.codex/auth.json`,
percent-of-window only, read-only). `GET /compute/budget` reports local
hardware headroom plus every provider's `ok`/`warn`/`exhausted` status.
`POST /routing/request` and the MCP `route_task` tool drop exhausted
upstreams from candidate selection and flag near-limit ones — recommend-only,
they never forward a prompt themselves. See `docs/COMPUTE-BUDGET.md` for
config examples, the Codex live-usage path, and the dashboard's Compute
Providers tab.

## Security

- Binds to `127.0.0.1` by default.
- Set `A0_LMM_ROUTER_API_KEY` to require `Authorization: Bearer <key>` on
  everything except `/health`, the static dashboard (`/ui`, `/ui/assets/*`, `/ui/icons/*`)
  and `/.well-known/agent-card.json`
  (`/setup/*` is loopback-only).
- Public binds (anything not loopback) **refuse to start** without an API key
  unless you explicitly set `A0_LMM_ROUTER_ALLOW_PUBLIC_NO_AUTH=1`.
- Config previews redact secrets. Prompts are not logged.

See `.env.example` for the full environment surface.

## Connecting harnesses

Hermes and Pi each receive one host URL. Agent Zero is the only current
exception and receives separate Docker-reachable chat and utility URLs:

```text
Hermes:             http://127.0.0.1:9000/harnesses/hermes/v1
Pi:                 http://127.0.0.1:9000/harnesses/pi/v1
Agent Zero chat:    http://host.docker.internal:9000/harnesses/agent_zero/chat/v1
Agent Zero utility: http://host.docker.internal:9000/harnesses/agent_zero/utility/v1
Claude Code local:  http://127.0.0.1:9000/harnesses/claude_code_local/v1 (through LiteLLM)
```

Use model ID `local` in the consumers. The router ignores that compatibility
label. `conf/harnesses.yaml` provides the connection's initial pin; after a
verified Hermes GPU swap the process-local pin follows the loaded profile
without rewriting YAML. The dashboard labels the Hermes selection, connection
pin, and loaded GGUF separately. For
[Agent Zero](https://github.com/agent0ai/agent-zero) 2.7, select provider
`other` (`Other OpenAI compatible`) for both Main and Utility Model Preset slots
and use the two URLs above. See `docs/HARNESSES.md` for the versioned setup
and runtime compatibility policy.

## Docker

```bash
echo "A0_LMM_ROUTER_API_KEY=change-me" > .env
docker compose up -d
curl http://localhost:9000/health
```

The container binds to localhost only and refuses to start without an API
key. The fleet config is mounted read-only from `./conf`;
`host.docker.internal` reaches host-published llama.cpp ports.

## MCP server

```powershell
.venv\Scripts\pip install -e ".[mcp]"
.venv\Scripts\python -m local_model_router mcp     # Streamable HTTP on :8095/mcp
```

Tools: `chat_completion`, `utility_completion`, `route_completion`,
`get_embeddings`, `fleet_status`, `list_slots`, `list_models`,
`model_card`, `providers_list`, `route_preview`, `compute_budget`,
`route_task` - plus admin tools
(`start_fleet`, `start_slot`, `stop_slot`) **only** when
`MCP_ALLOW_MUTATING_TOOLS=1`. Resources: `models://fleet/status`,
`models://{slot_id}/info`, `models://hardware/profile`, `models://slots/list`,
`harnesses://list`, and `harnesses://{harness_id}/setup`. Bearer auth is on by default; inspect with
`npx @modelcontextprotocol/inspector http://127.0.0.1:8095/mcp`.
MCP calls the router at `A0_LMM_ROUTER_BASE_URL` (default
`http://127.0.0.1:9000`) and reuses `A0_LMM_ROUTER_API_KEY`.

See `docs/INTEGRATIONS.md` for Claude Code MCP, Open WebUI, Dify, Aider, and
Vercel AI SDK style setup snippets.

## Development

```powershell
.venv\Scripts\python -m pytest tests/ -q     # full suite
.venv\Scripts\coverage run --source=local_model_router -m pytest tests/ -q
.venv\Scripts\coverage report --fail-under=75
.venv\Scripts\coverage report --include="local_model_router/helpers/backends/*" --fail-under=70
.venv\Scripts\coverage report --include="local_model_router/mcp/*" --fail-under=70
.venv\Scripts\coverage report --include="local_model_router/cli.py,local_model_router/setup/*" --fail-under=70
.venv\Scripts\python -m playwright install chromium
.venv\Scripts\python -m pytest tests_e2e/dashboard -q
```

Pull requests and pushes to `main` run the same hermetic suite in GitHub
Actions; no fleet, GPU, Docker daemon, or network is required.

See `CONTRIBUTING.md` and `docs/development/git-workflow.md` for branch
naming, merge, cleanup, and agent handoff rules.

This repo follows the [DOX](https://github.com/agent0ai/dox) living-docs
convention: every significant directory has an `AGENTS.md` contract. Read the
local contract before editing an area; update it when behavior changes.

## License

MIT
