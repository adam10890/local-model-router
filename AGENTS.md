# DOX contract — local-model-router (repo root)

This repo runs the DOX framework (upstream: `agent0ai/dox`). `AGENTS.md`
files are binding contracts for their subtrees; follow them across every edit.

## DOX Rules

Read before editing:

1. Read this file, list every path you will touch, and walk from the root to
   each one, reading every `AGENTS.md` on the route (follow Child DOX Index
   entries whose scope contains the path).
2. The nearest `AGENTS.md` controls local detail; no child may weaken a parent.
3. Do not rely on memory; re-read the chain in the current session.

Update after editing — every PR runs a DOX pass and updates the DOX tree:

- Update the nearest owning `AGENTS.md` when a change affects purpose, scope,
  ownership, contracts, workflows, inputs/outputs, permissions, side effects,
  user preferences, or `AGENTS.md` creation/move/rename/index contents.
- Update parents when parent-level structure or a Child DOX Index changes;
  update children when a parent change alters their rules.
- Delete stale or contradictory text instead of explaining history.
- The PR's "DOX" section lists the `AGENTS.md` files changed; "none" is allowed
  only with a one-line reason why no contract moved.

Style: concise, current, operational bullets; broad rules in parents, concrete
detail in children; no rule duplicated across files unless a scope needs its
own version. Create a child `AGENTS.md` when a folder becomes a durable
boundary. Section order: Purpose, Ownership, Local Contracts, Work Guidance,
Verification, Child DOX Index.

Record durable user behavior preferences here or in the relevant child.

## Purpose

Imperium is a standalone local-first model router. One OpenAI-compatible gateway in front
of a local llama.cpp fleet: explainable intent routing, slot health/failover,
chat-completions forwarding, and a Fleet Manager control plane (agent
identity, bounded queueing, SQLite telemetry).

Imperium is a standalone local-first model router. Hermes is the primary client
harness; Agent Zero and other runtimes are clients of the same router contract.
Do not introduce Agent Zero imports or assumptions into this codebase.

## Ownership

- `local_model_router/service/` — HTTP surface and control plane.
- `local_model_router/helpers/` — config resolution, context planning, slot
  orchestration, failover, health.
- `local_model_router/routing/` — model aliases and routing policy.
- `local_model_router/upstreams/` — OpenAI-compatible upstream adapters for
  Ollama/vLLM/LocalAI/LM Studio. Keys via env only.
- `local_model_router/disclosure/` — task-disclosure policy: the executor
  trust ladder, the content-class map, brief validation, and the matrix
  between them. Packaged `disclosure.yaml` is the default; `conf/disclosure.yaml`
  overrides it.
- `local_model_router/apps/` — app/client profiles (`conf/apps.yaml`):
  default model, allowed models, auto-route policy per `X-App-Id`.
- `local_model_router/harnesses/` — dedicated harness identities, pinned model
  connections, setup manifests, and atomic `conf/harnesses.yaml` persistence.
- The optional Hermes taint-gate integration holds recognized direct writes
  to operator-configured review-only paths in every session. Keep external
  trust rules and scheduled job IDs in local settings. Test both clean and
  tainted sessions with synthetic inputs before deploying.
- `conf/` — fleet description. `llama_cpp_servers.yaml` is local-only
  (gitignored); the `.example` variant is the committed reference.
  `upstreams.yaml`, `apps.yaml`, `harnesses.yaml`, and `agents.yaml` are
  committed defaults (no secrets). Packaged installs also carry an immutable
  fallback agent catalog.
- `GOALS.md` — product outcomes and 1.0 beta exit gates; engineering work
  must serve these goals without overriding their priorities or non-goals.
- `docs/` — durable runbooks and development workflow docs.
- `CONTRIBUTING.md` — public Git and contribution workflow; keep it aligned
  with `docs/development/git-workflow.md`.
- `CLAUDE.md` — Claude Code entrypoint; it points back to this DOX contract.
- `.claude/` — Claude Code project config: the `pr-review` skill, its clean-context
  `pr-reviewer` agent, and the hook that reminds Claude to run it after `gh pr create`.
  Review rounds are recorded in `docs/code_reviews/`.
- `integrations/hermes/delegated-worker/` owns Pi RPC handoff and elapsed
  measurements. HANDOFF.md and handoff-policy.json define evidence for
  recommendations. Default to solo when evidence is absent. That gate covers parallel
  fanout only: one background job for long work needs no such evidence.
  Keep concurrent worker intervals separate from wall time.
  Only the separate operator benchmark records pairs. Unsigned evidence
  can request human review but never authorizes dispatch.
  A completed notebook step cannot be relaunched. Only a newly admitted
  fanout under its group lock can explicitly restart its pages.
  A settled turn requires EOF and a verified exit before reporting success.
  Fellowship resumes one verified stage in the existing notebook. Keep
  resume measurements separate from paired parallel execution evidence.
- `tests/` — hermetic pytest suite; no live fleet or GPU required.
- The service is lifecycle-free **by default**: it routes to running slots.
  Fleet control (start/stop slots via `BackendManager` — docker, subprocess,
  or remote per `global.backend`) is opt-in behind
  `A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1`; the docker backend additionally
  requires the `[docker]` extra. Without the flag, no Docker socket access.

## Local Contracts

- Default bind is loopback. Public binds require an API key
  (`A0_LMM_ROUTER_API_KEY`) or an explicit no-auth acknowledgment env.
- `/health`, the static dashboard (`/ui`, `/ui/assets/*`, `/ui/icons/*`) and
  `/.well-known/agent-card.json` stay open; `/setup/*` is loopback-only; every
  other endpoint honors bearer auth when a key is set.
- Routing decisions must stay explainable: reason codes + warnings, never
  silent fallbacks.
- Dedicated harness paths are authoritative: one pinned model per connection,
  with Agent Zero's named chat/utility connections as the explicit exception.
  Prefer generic role flags (`local`, `uncensored`, `slot_chat`) over specific
  model-brand names in harness/profile keys; Imperium resolves the concrete
  GGUF identity dynamically from the live slot.
- Config previews and telemetry must redact secrets and never include prompt
  bodies.
- The WhatsApp receipt plugin reports only delegations scoped to the current
  session. Consume plain status questions only after confirmed delivery.
  Keep media, slash commands and unconfirmed requests in gateway dispatch.
  Route eligible idle text to Hermes Kanban only after gateway admission,
  command access and verified commitment capture. Create the card and reply
  route atomically. Fence effects on retry. Preserve explicit /bg and give
  local interactive WhatsApp requests priority over waiting workers.
- This repository is public. Never commit personal or machine-local data:
  real user paths, emails, phone numbers, WhatsApp IDs, LAN addresses or
  machine names. Use placeholders (`C:\Users\someone`, `example.invalid`).
  `tests/test_repo_hygiene.py` enforces this.
- Task handoffs are disclosure decisions: content class caps the least-trusted
  executor allowed (`docs/task-disclosure.md`). Undeclared executors resolve to
  the least-trusted tier, and disclosure findings never quote matched text.
- Cross-project decisions bind this repo too. Anything that stores or queues
  something Adam asked to have done uses a מעקב אדם commitment as the
  user-facing record; machine execution state links to its ID (SharedBrain
  `agents/AGENTS.md`, commons concept
  `personal-dashboard-task-source-of-truth`). Before writing a PRD, ADR, or
  review, search SharedBrain and `docs/adr/` for existing decisions on the
  topic and cite them.

## Work Guidance

- Keep increments small and behavior-preserving; this codebase is trusted by
  a live setup.
- Default to Ponytail-style implementation: stdlib/native first, shortest
  working diff, no speculative abstractions.
- Git workflow: keep `main` shippable; use `dev/<slug>` for active work,
  `ready/<slug>` for verified merge candidates, and delete merged branches
  locally and remotely. Detailed rules live in
  `docs/development/git-workflow.md`.
- Default to one task branch at a time: rename `dev/<slug>` to `ready/<slug>`,
  then verify, merge, confirm GitHub's `main` SHA, and clean up before starting
  the next task. Never re-merge a branch already integrated by squash. The
  authoritative rule, and the `scripts/branch_guard.py` check that enforces it,
  are in `docs/development/git-workflow.md` under "Starting a task: the
  one-branch gate".
- While a branch is open, new development does not start. A new idea goes into
  the FIFO queue in `docs/future-improvements.md`, which is the only queue; an
  idea that advances one already queued is folded into that entry.
- Agent handoffs between Codex, Claude Code, or humans must name the current
  branch, changed files, verification commands, unresolved risks, and the
  development debt paid, still open, or added.
- Phase roadmap: (1) ✅ `GET /v1/models` + model aliases; (2) ✅ upstream
  adapters (`conf/upstreams.yaml`, `<name>/<model>` namespacing); (3) ✅ app
  profiles (`conf/apps.yaml`); (4) ✅ standalone dashboard at `/ui`;
  (5) ✅ MCP server (`local_model_router/mcp`, `[mcp]` extra) + A2A agent
  card (`/.well-known/agent-card.json`, `POST /a2a`); (6) ✅ opt-in fleet
  lifecycle control (`/fleet/start|stop`, `/fleet/slots/{id}/start|stop`,
  dashboard buttons; gated by `A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1`);
  (7) ✅ dashboard v2: tabs (Overview / Harnesses / Cookbook) +
  `GET /cookbook` (`local_model_router/cookbook/` — GGUF header parsing,
  VRAM fit math, per-role recommendations); (8) ready candidate on
  `ready/orca-inspired-routing`: Local-first+ catalog, capability-aware `auto`,
  routing strategies, analytics, MCP discovery, Compare / Routing dashboard,
  and integration snippets inspired by OrcaRouter patterns without vendor
  code or cloud BYOK scope.
  (9) ✅ router-backed `POST /v1/embeddings` and HTTP-only MCP bridge.
  (10) ✅ ranked-candidate failover chains, health-probe TTL cache
  (`global.health_cache_ttl` / `A0_LMM_ROUTER_HEALTH_CACHE_TTL`), and opt-in
  upstream-aware auto-routing (`A0_LMM_ROUTER_AUTO_UPSTREAMS=1` + declared
  `models:` per upstream; local-first preserved, embeddings stay local).
  (11) ✅ router-backed built-in agent library (`GET /agents`,
  `POST /agents/{id}/runs`, `[agents]` extra); agent prompts remain out of
  telemetry and per-agent `local_only` preserves fleet-only handling.
  (12) ✅ Imperium 0.8.0 Windows-first setup: managed llama.cpp, hardware-aware
  Qwen3 bootstrap, readiness API, self-contained installer, and task-oriented
  Simple/Advanced dashboard. The legacy `/orchestrator/*` API remains
  authenticated and deprecated but is hidden from the dashboard.
  (13) ✅ 0.9.0 measured models / admission; beta readiness tracked against
  `GOALS.md` with evidence in `docs/1.0-beta-evidence.md`.
  (14) ✅ task disclosure (`local_model_router/disclosure/`, ADR 0013/0014):
  executor trust ladder, content-class map, `disclosure` CLI, and an
  observe-only runtime gate at the upstream choke point (enforcement opt-in via
  `A0_LMM_ROUTER_DISCLOSURE_ENFORCE=1`).
  Future (after P0 beta gates): orchestration replacement per
  `docs/future-orchestration.md`, per-app API keys, rate limits, `/metrics`,
  `/routing/history`, and one-click "apply recommendation"
  (cookbook → fleet control).
- Renaming modules toward a layered layout (`api/`, `routing/`, `backends/`,
  `telemetry/`) is allowed once tests cover the seam being moved — never as a
  big-bang rewrite.

## Development debt (binding)

`docs/dev-debt.md` lists checks that merged changes still owe. This applies to
every agent and every task:

- At the start of a task, read the Open entries in `docs/dev-debt.md`.
- Before you open or update a PR, run every Open entry your environment can
  run. A pass moves the entry to Paid with the date, your commit, and what you
  saw. A failure is a bug: fix it in that PR or report it, and keep the entry
  open with what you saw.
- An entry your environment cannot run stays Open. Name it and the reason in
  the PR's "Development debt" section. Never mark an entry paid without
  running it.
- If a change is merged, or handed off for merge, with a check that could not
  run, add an entry first: what to run, where it can run, and what counts as a
  pass.

## Verification

- Before implementing a feature or cross-component change, apply the end-to-end verification checklist in `docs/testing.md` (`תכנן רחב, ממש צר`: map UI/API → auth → logic → source of truth, reuse existing components, and report `עבר` / `לא הורץ` / `חסום` honestly).
- `python -m pytest tests/ -q` must pass with no fleet running.
- `python -m py_compile` touched files.
- For provider changes, run a `/health` + `/v1/chat/completions` smoke against
  a live fleet when available (`scripts/smoke_provider.*`).

## Child DOX Index

- `local_model_router/service/AGENTS.md` — HTTP surface, auth, forwarding.
- `local_model_router/helpers/AGENTS.md` — orchestration and routing helpers.
- `local_model_router/disclosure/AGENTS.md` — task-disclosure policy and matrix.
- `local_model_router/cookbook/AGENTS.md` — GGUF parsing + fit math +
  recommendations.
- `docs/AGENTS.md` — project documentation; indexes `docs/development/`.
- `tests/AGENTS.md` — test conventions (hermetic, no live fleet).

Smaller areas without child contracts yet: `routing/` (aliases),
`upstreams/`, `apps/`, `harnesses/`, `mcp/` (ported from the plugin; mutating
tools gated by `MCP_ALLOW_MUTATING_TOOLS`), `a2a/` (card + skills; card is
public, skills honor the API key), `dashboard/` (single static page at `/ui`;
data calls carry the user-entered key).

## Architecture Decision Records (binding)

- Decision log: `docs/adr/` (index: `docs/adr/README.md`). Tooling: `python tools/adr.py`.
- Before any task: read Accepted ADRs relevant to the files you touch, and treat them as constraints.
- If your change conflicts with an Accepted ADR: stop, and propose a superseding ADR. Never edit
  the Context, Decision, or Consequences of an Accepted or Rejected ADR.
- If your change makes a significant choice (hard to reverse, cross-cutting, at least 2 viable
  options, new external dependency, first of a kind): add a Proposed ADR in the same PR.
- Agents never set an ADR to Accepted. Humans (or a delegated policy) approve; agents then run
  `adr.py accept N`.
- One decision per ADR. Write "We will ..." decisions. Every ADR lists at least one negative consequence.
- `python tools/adr.py lint --base origin/main` must pass before merge.
- End every session with the ADR handoff block (created / superseded / pending / constraints applied).
