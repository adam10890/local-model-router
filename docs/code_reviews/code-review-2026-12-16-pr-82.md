# Code review — PR #82 (`ready/pr-review-tooling`)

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
