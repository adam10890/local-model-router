# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Claude Code must treat the DOX tree as the source of truth for repository
context.

## Read before editing

1. Read `AGENTS.md` at the repository root.
2. Identify every file or folder you expect to touch.
3. Walk from the root to each target path and read every `AGENTS.md` on that
   route.
4. If touching Git history, branches, release flow, or handoff process, read
   `CONTRIBUTING.md` and `docs/development/git-workflow.md`.

Do not rely on memory from another session. Re-read the relevant contract in
the current session.

## Operating rules

- The router is the product. Do not reintroduce Agent Zero imports or runtime
  assumptions.
- Keep edits small and behavior-preserving unless the user explicitly asks for
  a larger migration.
- Never commit secrets, prompt bodies, `.env`, or
  `conf/llama_cpp_servers.yaml`.
- Respect local-first defaults: loopback bind, bearer auth when configured,
  and opt-in fleet lifecycle control only.
- Use the branch lifecycle in `docs/development/git-workflow.md`: `main` for
  shippable trunk, `dev/<slug>` for active work, `ready/<slug>` for verified
  merge candidates, and `spike/<slug>` for throwaway experiments. Claude's own
  `claude/<slug>` branches are allowed as short-lived scratch branches, but
  classify or merge them into `dev/` or `ready/` before handoff.
- Keep one task branch. The rule and its reasoning live in
  `docs/development/git-workflow.md` under "Starting a task: the one-branch
  gate"; that is the only copy. In short: run `python scripts/branch_guard.py`
  before opening a branch and it must exit 0; promote `dev/` to `ready/` by
  renaming the same ref, then verify, merge, confirm GitHub's `main` SHA, and
  delete the branch locally and remotely before starting another task; do not
  re-merge a stale squash-merged branch.
- **While a branch is open, do not start new development.** A new idea goes
  into the queue in `docs/future-improvements.md` — never into a new branch,
  and never into the open branch unless it is that branch's own queue entry.
  Ideas are worked FIFO, and an idea that advances one already queued is folded
  into that entry rather than queued behind it.

## Commands

- Setup: `python -m pip install -e ".[dev,mcp]"` (extras: `agents`, `docker`, `browser`).
- All tests (hermetic, no fleet/GPU): `python -m pytest tests/ -q`
- One test: `python -m pytest tests/test_failover_logic.py -q -k <name>`
- Lint (CI): `ruff check local_model_router tests scripts tools`
- ADR lint (CI): `python tools/adr.py lint --base origin/main`
- Dashboard browser e2e: `python -m pytest tests_e2e/dashboard -q` (needs `[browser]` + `playwright install chromium`)
- Run router: `python -m local_model_router serve` (or `START.bat`, which loads `.env` and
  picks `conf/llama_cpp_servers.yaml`). Other subcommands: `doctor`, `config-check`,
  `list-models`, `test-route`, `disclosure`, `mcp`.
- Before opening a branch: `python scripts/branch_guard.py` must exit 0.

## Architecture (big picture)

- `service/app.py` builds one Starlette app from route modules (`routes_openai`,
  `routes_harnesses`, `routes_fleet`, `routes_setup`, `routes_orchestrator`) sharing a
  `RouterContext` (`service/context.py`).
- Chat path (`routes_openai.handle_chat_completions`): resolve alias
  (`routing/aliases`) or harness pin (`harnesses/`) or `<upstream>/<model>`
  (`upstreams/registry`) → capability-aware ranking (`routing/catalog`) → admission
  (`service/capacity`, `fleet_manager.FleetQueue`) → disclosure gate (`disclosure/`, at
  the upstream choke point) → forward to llama.cpp slot or upstream, with failover.
- `helpers/` holds config resolution (`conf_resolver`), context planning, health, and
  opt-in lifecycle backends (`helpers/backends`, gated by
  `A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1`).
- OpenAI API, MCP (`mcp/`), and A2A (`a2a/`) are three surfaces over the same routing
  engine — never duplicate policy between them.
- Env vars use the legacy `A0_LMM_ROUTER_*` prefix; that is a name, not an Agent Zero
  dependency.

## Verification

- For code changes, run `python -m pytest tests/ -q` unless the user narrows
  scope and you clearly report the narrower check.
- Run `python -m py_compile` on touched Python files.
- For docs-only changes, run `git diff --check`.
- Report the exact commands run and any skipped checks.

After opening a PR, run the `pr-review` skill (`.claude/skills/pr-review/SKILL.md`)
before reporting the PR as done; it records findings in `docs/code_reviews/`.

## Handoff

Every handoff must include:

- current branch and whether it is `dev/`, `ready/`, or `main`
- files changed
- verification commands and results
- follow-up risks or manual checks
- development debt paid, still open, or added (`docs/dev-debt.md`)
