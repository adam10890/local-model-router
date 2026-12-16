# Code review — PR #82 (`ready/pr-review-tooling`)

## Round 3 — 2026-12-16, reviewed `8d805f6..bb9d433`

Reviewer: `pr-reviewer` agent (now registered), scoped to round 2 dispositions plus the fix commit.
Verdict: **mergeable as-is.** Round 2 dispositions all hold, including both declines; mutation runs
show each regex widening now fails a test when reverted; the unauthenticated-route set was enumerated
from `create_app` and matches every corrected doc.

### Findings (verbatim, paths repo-relative)

**Real defects:** none. **Risks:** none.

**Nits**

1. `docs/PROVIDER.md:37-38` says every endpoint outside the open set requires the bearer header;
   `/setup/*` takes a loopback client plus `x-setup-token` instead (`service/context.py:915-925`), so
   an integrator calling `/setup/state` with only the bearer key gets `401 invalid_setup_token`.
2. `tests/test_repo_hygiene.py:108` — the placeholder negative for `/mnt/c/Users/someone` also passes
   if `/mnt` matching is removed entirely; the positive asserts on line 107 cover that today.

**Could not verify:** a live PowerShell-tool payload reaching the matcher; full-tree hygiene scan
(relied on CI); routes registered only under other config flags (none found by grep).

### Disposition

| # | Reproduced | Decision |
|---|---|---|
| 1 | Yes — `setup_protected` checks loopback and `x-setup-token` only | Fixed: `docs/PROVIDER.md` names the `/setup/*` gate |
| 2 | By reading | Declined: the positive asserts one line above fail if `/mnt` matching is removed; a negative test cannot carry both jobs |

Loop stops here: verdict *merge*, no finding touches code behaviour.

## Round 2 — 2026-12-16, reviewed `55f7963..8d805f6`

Reviewer: fresh clean-context `pr-reviewer` brief, scoped to round 1 dispositions plus the fix
commits. Verdict: **mergeable once risk 2 is fixed**, ideally with risk 1.

### Round 1 dispositions, as verified

#1 fixed (schema key `command` confirmed for the PowerShell tool); #2 fixed where named but the class
was not swept (see nit 3); #3 fixed; #4 half-fixed (risks 1–2); #5 fixed; #6 and #7 declines hold.

### Findings (verbatim, paths repo-relative)

**Real defects:** none.

**Risks / latent traps**

1. `tests/test_repo_hygiene.py:22` — the widened regex misses WSL paths: `(?<![\w.])` rejects
   `/mnt/c/Users/<name>/...` (the character before `/c` is `t`); `/cygdrive/c/Users/<name>` also
   missed. This repo produces that form (`SubprocessBackend._convert_wsl_path`,
   `tests/test_subprocess_backend.py:292`), so a quoted WSL backend log in a review file would
   publish the operator's home path with the hygiene test green.
2. `tests/test_repo_hygiene.py:102-112` — nothing tests the widening: with the round-0 regex
   restored, the self-test still passes, so a later simplification could silently undo round 1 #4.

**Nits**

3. Round 1 #2's class survives in user-facing docs: `README.md:349-350` (Security), `docs/PROVIDER.md:37`
   and `docs/WORK_PAGES.md:14` say the key is required on everything except `/health`.
4. No negative test for the new `{` boundary; the hook's own comment says to sweep the negative
   direction. `git grep` finds `{ gh pr create` only in the hook, its test and this record. The
   PowerShell capture idiom `$url = gh pr create --fill` stays silent.
5. The PR body is stale: still says "PostToolUse/Bash … Unchanged from kubutz", and omits the hygiene
   regex and `docs/AGENTS.md` edits.

**Could not verify:** a live PowerShell-tool payload reaching the `Bash|PowerShell` matcher; whether
`pr-reviewer` registers in a fresh session.

### Disposition

| # | Reproduced | Decision |
|---|---|---|
| 1 | Yes — a `/mnt/c/Users/<name>/m.gguf` path gave no match | Fixed: optional `/mnt` or `/cygdrive` prefix before the drive letter |
| 2 | Yes — self-test held only backslash asserts | Fixed: asserts for `C:/`, `/c/`, `/mnt/c/`, `/cygdrive/c/` forms plus a placeholder negative |
| 3 | Yes — all three lines read | Fixed in `README.md`, `docs/PROVIDER.md`, `docs/WORK_PAGES.md` (same open set as root `AGENTS.md`) |
| 4 | Not separately run | Declined: a `{` false positive needs a command that quotes `{ gh pr create`, which is the hook's documented accepted residual (editing or testing the hook); `$url = gh pr create` falls under the round 1 #6 decline |
| 5 | Yes | Fixed: PR body updated |

## Round 1 — 2026-12-16, reviewed at `55f7963`

Reviewer: clean-context `pr-reviewer` brief (spawned as a general-purpose agent reading
`.claude/agents/pr-reviewer.md`, since the agent type registers only in a new session).
Verdict: **do not merge as-is.**

### Findings (verbatim, paths repo-relative)

**Real defects**

1. `.claude/settings.json:5` — matcher is `"Bash"` only; a `gh pr create` run through the
   PowerShell tool never reaches the hook. Even with the matcher widened, the PowerShell chaining
   idiom `git push; if ($?) { gh pr create --fill }` stays silent because `{` is not in the boundary
   class. Fails silent: the PR gets reported done without review.
2. `.claude/skills/pr-review/SKILL.md:119` — "only `/health` is open" is false. `/ui`,
   `/ui/assets/{name}`, `/ui/icons/{name}` (`local_model_router/service/routes_harnesses.py:365-367`)
   and `/.well-known/agent-card.json` (`local_model_router/service/routes_fleet.py:1294`) are
   unprotected. Copied from the inaccurate root `AGENTS.md:103`. A reviewer told this is an
   invariant flags the open routes as an auth bypass; a "fix" wrapping static assets in
   `ctx.protected` breaks the dashboard.

**Risks / latent traps**

3. `tests/test_pr_review_reminder.py:37-38` — the negative case that should guard against matching
   on `tool_response` has no command boundary in its output, so a hook mutated to also search
   `tool_response.stdout` still passes all 11 tests (mutation run on a scratch copy).
4. `SKILL.md:65-70` — step 6 says commit findings "verbatim" to a public repo; reports here carry the
   operator's home path, and `tests/test_repo_hygiene.py`'s `windows_user_path` only catches the
   backslash form, not `/c/Users/<name>` or `C:/Users/<name>`.

**Nits**

5. `AGENTS.md:79` names `docs/code_reviews/`, but `docs/AGENTS.md` (owner of `docs/`) does not
   register it.
6. Regex edges: `gh pr create-foo` fires; `"...\gh.exe" pr create` and `GH_TOKEN="a b" gh pr create`
   are silent. None realistic here.
7. Kubutz's `settings.json` allowlists `Skill(pr-review)`; this port drops the `permissions` block,
   so the skill may prompt.

**Could not verify:** whether a PowerShell-tool payload reaches a `Bash|PowerShell` matcher with
`tool_input.command` (inferred from the tool schema); whether `pr-reviewer` registers in a fresh
session; how past PRs here were opened.

### Disposition

| # | Reproduced | Decision |
|---|---|---|
| 1 | Yes — PowerShell-shaped command produced no hook output | Fixed: matcher `Bash\|PowerShell`; `{` admitted to the boundary class with a comment; test case added |
| 2 | Yes — routes read in both files | Fixed in `SKILL.md` and root `AGENTS.md` (real open set listed; `/setup/*` loopback-only) |
| 3 | Yes — by reading; mutated hook fires on the new output case | Fixed: output now has a real `\n` boundary before `gh pr create` |
| 4 | Yes — regex requires `\\` | Fixed both sides: step 6 says repo-relative paths; hygiene regex also catches `/c/Users/<name>` and `C:/Users/<name>` (full suite passes) |
| 5 | Yes | Fixed: `docs/AGENTS.md` Ownership entry for `code_reviews/` |
| 6 | Not run | Declined: no realistic invocation in this repo takes these shapes; a false negative costs one missed reminder |
| 7 | n/a | Declined: adding a `permissions.allow` entry removes a human approval gate; one prompt per review is acceptable and the founder can allow it locally |
