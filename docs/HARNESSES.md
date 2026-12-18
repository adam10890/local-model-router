# Harness connections

A **harness** is a client runtime such as Hermes, Pi, or Claude Code. An
**agent** is a session or persona created inside that runtime. The router
assigns compute to harness connections; it does not model the harness's
internal roles.

## Contract

`conf/harnesses.yaml` is the source of truth for connection topology and each
connection's initial pin. A normal harness has one `default` connection. The
managed Hermes GPU watcher may replace that pin in process memory only after a
different profile has loaded and passed process, health, and identity checks:

```yaml
harnesses:
  hermes:
    display_name: Hermes
    kind: hermes
    protocol: openai
    location: host
    connections:
      default:
        # Initial local profile/model id, not ollama/<id>.
        model: ornith
```

Prefer a **local** llama.cpp `model_id` / slot id for text. Local Ollama is not
the primary GGUF path — see `PROVIDER.md` (Local llama.cpp vs upstreams).
For Vision, pin a local slot that has `mmproj_path` once that slot is healthy.
The current Hermes profiles contain no mmproj and explicitly expose
`supports_vision: false`. DMR may serve optional text/tools but Imperium does
not load mmproj into DMR.
LiteLLM is only for the optional Claude Code Anthropic bridge, not a
substitute for the local fleet.

When connections are named (`chat` / `utility`), clients must use the
connection path (`/harnesses/hermes/chat/v1`). The bare
`/harnesses/hermes/v1` form is only valid when the harness has a single
`default` connection.

IDs use lowercase ASCII letters, digits, `_`, or `-`. API keys never belong
in this file.

## Runtime compatibility policy

Before adding or updating any harness, verify its integration against its
official repository and documentation. Check both the latest stable release
and the version actually installed; the installed version is authoritative
for configuration, while the latest release identifies upgrade gaps. Record
the verified release or commit in the matrix below, validate the provider
names, settings schema, endpoints, authentication, model IDs, and
stream/tool behavior, then rerun the harness tests. Repeat the check whenever
the runtime or its setup manifest changes. A generic "OpenAI-compatible"
claim alone is not sufficient evidence of compatibility.

### Evidence labels

- **Documented** — read from the client's official current release source.
- **Observed** — read from the executable installed on this machine.
- **Tested** — the endpoint or real client was executed successfully.
- **Unverified** — evidence is missing, timed out, or could not be parsed;
  this is reported as `Unknown`, never `Pass`.

### Version and live-smoke matrix (updated 2026-09-13)

`Unknown` is intentional until the installed client and current upstream
release are checked again. Historical checks are dated and are not promoted to
RC evidence automatically.

| Harness | Official repo | Stable version last checked | Installed version | Live smoke | Router path |
| --- | --- | --- | --- | --- | --- |
| Agent Zero | [agent0ai/agent-zero](https://github.com/agent0ai/agent-zero) | 2.11, Documented 2026-09-01 | 2.11, Observed 2026-09-01 | Client canary **Unknown** (not implemented) | `/harnesses/agent_zero/{chat,utility}/v1` |
| Hermes | [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) | 0.21.0, Documented 2026-09-01 | 0.21.1, Observed 2026-09-13 | Basic client canary Pass; unattended cold-swap wait Partial because the client exhausts three retries before readiness | `/harnesses/hermes/v1` |
| Pi | [earendil-works/pi](https://github.com/earendil-works/pi) (`badlogic/pi-mono`) | 0.84.4, Documented 2026-09-01 | 0.80.6, Observed 2026-09-01 | Client canary **Unknown**; upgrade gap | `/harnesses/pi/v1` |
| Claude Code (local) | Anthropic Claude Code + LiteLLM bridge | 2.1.257, Documented 2026-09-01 | 2.1.220, Observed 2026-09-01 | Client canary **Unknown**; upgrade gap | `/harnesses/claude_code_local/v1` |
| OpenCode | [anomalyco/opencode](https://github.com/anomalyco/opencode) | V2 schema, Documented 2026-12-03 (V1 snippet for 1.x pins such as Harness2's 1.14.18) | Not installed | Client canary **Unknown** | `/harnesses/opencode/v1` |
| A0 Scribe | [adam10890/a0_scribe](https://github.com/adam10890/a0_scribe) | 0.1.0, Documented 2026-10-30; client PR adds 0.2.0 | Existing installation not upgraded | Isolated CPU source pilot Pass 2026-10-31 for bounded probes; installed hooks Unknown | `/harnesses/a0_scribe/v1` |
| Scribe (Host) | Host clients (Hermes, Pi, delegated CLI workers); see `docs/scribe-integration.md` | n/a (router-side pin) | n/a | **Unknown** (no live smoke recorded) | `/harnesses/scribe/v1` |

"Checked against docs" means the Imperium setup snippet was reviewed against
that release's OpenAI-compatible / provider settings. It is not a substitute
for recording the operator's installed version and a live smoke Pass.

The controlled 2026-09-13 single-GPU run verified both model directions,
completion, stream, tools, and the retryable 503 envelope. Hermes 0.21.1
displayed the five-second retry and made three attempts, but the cold load took
longer; a manual resend after readiness passed. See the sanitized
[`hermes-gpu-swap-local-2026-09-13.json`](evidence/hermes-gpu-swap-local-2026-09-13.json).

## URLs

Single-connection host harnesses use:

```text
http://127.0.0.1:9000/harnesses/hermes/v1
http://127.0.0.1:9000/harnesses/pi/v1
```

Each base URL provides `GET /models` and `POST /chat/completions`. Clients may
send any compatibility model name; the path's connection pin is authoritative.
Hermes should use the bare `/harnesses/hermes/v1` form with a single `default`
connection (see [INTEGRATIONS.md](INTEGRATIONS.md#hermes)). Named connections
(`chat` / `utility`) require `/harnesses/{id}/{connection}/v1` and are for
clients like Agent Zero that need separate pins.
An unavailable static pinned target (no connection, timeout, or unloaded slot)
returns `503 harness_model_unavailable` and does not fail over. During a
managed Hermes GPU operation, new requests instead receive the OpenAI error
code `gpu_swap_in_progress`, HTTP 503, and `Retry-After` (five seconds outside
backoff, or the remaining backoff). Capability
mismatches such as missing mmproj / unsupported image input return
`upstream_capability_missing` instead of a generic unavailable error.
An intentional manual stop returns HTTP 503 with `gpu_slot_stopped` and no
retry delay until the operator starts the slot explicitly.
Generic `/v1` routing is unchanged.
Pinned requests use the target's admission lane: `local:scribe` for a resolved local Scribe slot, `local` for other local models, or
`upstream:<name>` for a capacity-managed upstream. The response includes
`X-A0-Request-ID` and `X-A0-Admission-Lane`; a full lane returns HTTP 429
without changing the pinned model.

For Hermes, keep three values separate in status and operator language:

- `desired` is the profile selected by the newest recognized Hermes session;
  interactive sessions outrank `cron`, `kanban` and `subagent` ones.
- The connection pin is the model id requests on the Hermes URL resolve to;
  the watcher changes it in memory only after a verified load.
- `loaded` is the GGUF identity proven by the current healthy process.

The small GPU state file records a last working profile for recovery. It is
not evidence that the profile is loaded now, and a failed requested target is
never answered silently by a restored profile.

Verify every configured connection from the router host with:

```powershell
python .\scripts\smoke_harnesses.py
```

Pass `--api-key <key>` when router authentication is enabled. By default the
command checks `/models`, one short completion, and one streaming completion
per connection. Add `--tools` to require an actual `imperium_ping` tool call;
add `--no-stream` to skip streaming outside release validation. Use
`--harness <id>` (repeatable) to limit the run to healthy pins (for example
`--harness hermes`). Raise `--max-tokens` for thinking models.

`--versions` adds the bounded installed-version probe and the official stable
release lookup. When both are available, `stable.alignment` reports `current`,
`behind`, or `ahead`; an offline/rate-limited stable lookup remains useful
metadata and does not fail RC. `--client-canary hermes` additionally runs
Hermes itself with an isolated temporary `HERMES_HOME` and workspace plus
`--ignore-user-config`. The canary requires and rewrites at least one manifest
`base_url` to the selected router, then verifies that the router's Hermes
request counter increased. A correct token without routing evidence remains
`Unknown` with `routing_unverified`. Prompt, response, API key, executable
path, and temporary paths are not written to the artifact.

`--client-canary pi` runs Pi in print mode (`pi -p`) with a temporary
`PI_CODING_AGENT_DIR` holding only an `imperium` provider that points at the
selected router's Pi connection, plus `PI_OFFLINE=1` and every tool, session,
extension, skill, MCP, and context-file loader turned off. It uses the same
verdict as Hermes: exit code, exact reply token, and the router's `pi` request
counter.

The JSON schema is version 2. It preserves `connections` for existing readers
and separates `endpoint`, `installed`, `stable`, and `client_canary` evidence.
RC evidence must use `--rc`, explicit required harness IDs, and
`--json-output <path>`. RC mode requires endpoint, installed-version, and
client-canary evidence for every requested harness; the stable lookup is
reported but deliberately not required. Hermes and Pi have client canaries;
Agent Zero and Claude Code therefore remain `Unknown` in RC mode even when
their endpoint smoke succeeds.

## Agent Zero 2.7

This setup was verified against the official
[`agent0ai/agent-zero` v2.7 release](https://github.com/agent0ai/agent-zero/releases/tag/v2.7)
at commit `87e1e591e1ba2e8b1a19d34e134fcae490c8dded`.

In Agent Zero, open **Settings → Agent → Models → Edit presets** and create or
edit a preset with these values:

| Slot | Provider | Model | API base |
| --- | --- | --- | --- |
| Main model | `other` (`Other OpenAI compatible`) | `local` | `http://host.docker.internal:9000/harnesses/agent_zero/chat/v1` |
| Utility model | `other` (`Other OpenAI compatible`) | `local` | `http://host.docker.internal:9000/harnesses/agent_zero/utility/v1` |

Under **External Services → Other OpenAI-compatible API keys**, use the value
of `A0_LMM_ROUTER_API_KEY`; use `local` only when router authentication is
disabled. Provider `other` sets Agent Zero's `a0_api_mode` to `chat`, matching
Imperium's Chat Completions contract without probing `/v1/responses`. Set each
Agent Zero context window no higher than the corresponding pinned model.

Agent Zero runs inside Docker, so `127.0.0.1` would address the container
itself. Keep the `host.docker.internal` URLs above and ensure port 9000 is
reachable from the container before running `scripts/smoke_harnesses.py`.

### One command

Instead of editing the preset by hand, run with Imperium up and the pinned
model loaded:

```powershell
python scripts/connect_agent_zero.py --dry-run   # show what would change
python scripts/connect_agent_zero.py             # do it
```

The script finds the single running Agent Zero container, reads the
connections from `GET /harnesses`, and writes an `Imperium (local)` preset into
the container's bind-mounted `usr/plugins/_model_config/presets.yaml` (backup:
`presets.yaml.pre-imperium.bak`). It sets the shared `API_KEY_OTHER` to `local`
only when it is empty and router authentication is off, never overwrites a
real key, and selects the preset only when both connections report
`model_ready`. Use `--no-select` to add the preset without activating it, and
`--container` or `--usr` when detection is ambiguous. Agent Zero copies
`usr/.env` into its environment only at startup, so a running instance answers
`Missing credentials` until its UI process restarts: pass `--restart`, or run
`docker exec <container> supervisorctl restart run_ui` (this interrupts running
agent tasks). Then refresh the page and open a new chat.

Observed on Agent Zero 2.16: its own preset resolver reported
`Imperium (local)` as the selected preset with both slots pointing at the
harness URLs. A pin that cannot be served answers `502 upstream_error` (for
example a `dmr/...` model whose server is down) or
`503 harness_model_unavailable` (a model id or GPU-profile name that no local
slot serves any more, such as after the model behind a profile was replaced).
Repin without a restart by enabling config writes (see "Add a harness") and
sending `PATCH /harnesses/agent_zero/connections/chat` and `.../utility`.
Otherwise edit the machine-local file named by
`A0_LMM_ROUTER_HARNESSES_CONFIG` and restart the router, since profiles load
at startup and the pin API is off by default.

To keep Agent Zero working when the model behind a slot is replaced, pin both
connections to the slot id instead of a model id (for example
`model: slot_chat`). A pinned slot id resolves to whatever that slot serves
now, and while the Hermes GPU slot is changing models the request gets
`gpu_swap_in_progress` with `Retry-After` rather than
`harness_model_unavailable`. Observed 2026-11-22 on Agent Zero 2.16 with
`slot_chat` serving a replaced model. The trade-off is that the swap is silent
for the client. After a swap, rerun the script: it reads the context window
from the pinned slot, and Agent Zero re-reads a changed `presets.yaml` without
a restart. Do not pin a role alias such as `chat`: the PATCH check accepts it,
but by code reading the request path does not resolve it and would answer
`harness_model_unavailable`.

## Add a harness

1. Choose a stable lowercase harness ID.
2. Choose `host` or `docker` based on where the harness process runs.
3. Pin one upstream model name or local fleet `model_id`.
4. Add it in the dashboard's **Harnesses → Add harness** form.
5. Copy the generated consumer setup and verify its `/models` endpoint.
6. Send a real completion and confirm `last_seen` changes.

Dashboard saving is intentionally off by default. To enable it, configure a
router API key and restart with:

```text
A0_LMM_ROUTER_API_KEY=<your local secret>
A0_LMM_ROUTER_ENABLE_CONFIG_WRITES=1
```

Manual dashboard writes are atomic and retain a timestamped
`harnesses.yaml.*.bak` copy. With writes disabled the form only generates a
YAML preview. Automatic Hermes swaps do not write this YAML or create a backup
on each swap; their verified pin update is process-local.

## Compatibility

If `conf/harnesses.yaml` does not exist, one compatibility release can derive
harness connections from legacy `roles` entries in `conf/apps.yaml`.
`conf/apps.yaml` still controls generic `/v1` app policy; new dedicated
connections must be declared in `conf/harnesses.yaml`.

## Claude Code

Claude Code remains on cloud Opus by default. Its native gateway contract is
Anthropic Messages (`/v1/messages`), while harness endpoints in this release
are OpenAI Chat Completions. A separate optional local launcher should put
LiteLLM Proxy in front of the Claude-local harness; do not replace the normal
global Claude Code configuration. The router-side connection is:

```text
http://127.0.0.1:9000/harnesses/claude_code_local/v1
```

The dashboard emits the LiteLLM model mapping and isolated PowerShell launcher.

## Background Scribe

A0 Scribe is a client of standalone Imperium. It uses one pinned local
connection, with no fallback to chat or a provider. See
[the integration runbook](scribe-integration.md) for queue limits, client
migration, model evaluation, CPU-only verification, and rollback.
