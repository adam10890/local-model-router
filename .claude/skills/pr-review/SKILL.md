---
name: pr-review
description: Adversarial code review of an open pull request, run by a clean-context sub-agent. Use after opening a PR, or when the user says "review the PR", "review PR #N", "code review this branch", or /pr-review. Writes findings to docs/code_reviews/code-review-<date>-pr-<N>.md.
---

# PR review — orchestration

The reviewer is the **`pr-reviewer` sub-agent** ([`.claude/agents/pr-reviewer.md`](../../agents/pr-reviewer.md)),
which starts with no memory of the authoring conversation. That isolation is the point, and it is why
the reviewer's standing brief — the stance, what counts as a finding, the output contract — lives in
the agent definition rather than here: it must not be paraphrased away by whoever invokes it.

**This file owns only what changes per PR**, and the steps that must happen in the main context
because they need the repo, the prior reviews, or the user.

## Steps

1. **Identify the PR** — `gh pr view --json number,title,headRefName`, or the number the user gave.

2. **Derive the "look hardest at" list from the diff, mechanically — by *function*, not by file.**
   This is the one input a clean context cannot launder: an author blind to their own bug will not
   nominate the area containing it. So do not write it from what you *believe* is risky. Run
   `git diff origin/main...<branch>` and read the `@@` headers: `.gitattributes` sets `diff=python`
   and `diff=markdown`, so for `.py` and `.md` each hunk is labelled with its enclosing `def` or
   heading. List the functions the diff adds or changes, then map each to the table below. 3–6 areas.

   **JS, HTML, CSS, YAML and `.bat` have no driver set here**, so their headers fall back to the last
   preceding line whose first character is a letter, `_` or `$`. For `local_model_router/dashboard/`,
   `conf/`, `installer/` and the root `.bat` scripts the map stays file-level unless you read the
   hunks yourself.

   **Name inline blocks explicitly.** A new block added *inside* an existing function is the
   highest-risk shape in a diff: no unit test can reach it, because it is not a function, so it is
   untested by construction, and a funcname header points only at the enclosing function.
   `handle_chat_completions` in `service/routes_openai.py` is over a thousand lines long, so this is
   the usual shape there. The fix is usually to extract the block into a pure function.

3. **Check for a prior review of this branch** (`docs/code_reviews/code-review-*-pr-<N>.md`). If one
   exists, say so in the spawn prompt and point at it — the agent's brief already makes verifying its
   dispositions its first job, but it needs to know the file is there.

4. **Spawn one agent**: `subagent_type: pr-reviewer`, `run_in_background: false`. One, not several — a
   review needs the whole diff in one head to catch an inconsistency between two files.

   The prompt supplies only per-PR context:
   - What the PR claims to do, one paragraph, taken from the PR body.
   - Which ADR (`docs/adr/`), PRD (`docs/prd/`) or `GOALS.md` gate states the intent.
   - The repo path, GitHub `owner/repo`, branch, and the two commands that produce the diff
     (`git log --oneline origin/main..<branch>`, `git diff origin/main...<branch>`).
   - The key files, plus: the `AGENTS.md` tree (binding rules), `CLAUDE.md`, `docs/dev-debt.md`.
   - The prior-review file, if any.
   - The "look hardest at" list from step 2.
   - Local constraints that would otherwise be reported as mysteries: `tests/` is hermetic and
     needs **no live fleet or GPU**; live checks (`scripts/smoke_provider.*`, the Open entries in
     `docs/dev-debt.md`) need a running llama.cpp fleet on Windows and usually cannot run in the
     review.

   **Do not pre-digest the diff for it.** Handing over your summary reintroduces the exact bias the
   clean context removes.

5. **Re-verify the top findings yourself.** Sub-agents are confidently wrong sometimes. Run the input
   that supposedly fails; read the line; hit the running router if the claim is about live behaviour.
   Report which findings you confirmed and which you could not.

6. **Write the findings to `docs/code_reviews/code-review-<YYYY-MM-DD>-pr-<N>.md`** — otherwise the
   report dies with the agent's context and the next session cannot see what was already caught. The
   file holds the reviewer's findings verbatim except that absolute paths become repo-relative
   (`C:\Users\someone\...` placeholder for anything outside the repo), plus a **Disposition** table where the author records,
   per finding, whether it was reproduced and what was decided. A rejected finding gets a reason. A
   re-review appends its round rather than overwriting. This repo is public: the review file must
   pass `tests/test_repo_hygiene.py` like any other committed file.

7. **Report to the user** with severity, and say plainly whether the PR should merge as-is.

8. **Loop.** After the fixes are pushed and CI is green, **spawn a new round** — a *fresh* agent, never
   the same one (its context now holds its own findings, which is the bias the clean context was
   bought to remove). Repeat until the stopping rule below is met.

## The loop, and when it stops

**Stop when a round's verdict is *merge* and none of its findings touch code behaviour.** Apply those
findings and stop; do not re-review prose indefinitely. Anything else — a real defect, a risk with a
named committed trigger — means another round.

**A finding the author declines, with the reason recorded in the disposition table, is neutralised for
the stopping rule — that finding alone.** It does not make the round stop-eligible: **a round whose
verdict is *do not merge* never stops the loop**, declines or not. When nothing was fixed, spawn the
next round on the unchanged SHA (step 8's "after the fixes are pushed" describes the usual case, not a
precondition). **If two consecutive rounds raise the same declined finding, take it to the founder** —
not to a third round.

**Before merging, the author re-reads the stopping round's own diff** — the whole diff, not just the
lines the reviewer named, since a class sweep produces edits that are by construction not in the
reviewer's wording. One read, not a spawn.

Why it is a loop at all: **fix commits regress**, so one round is a sample, not a verdict. Corollary:
**take a finding whole or reject it whole** — applying a finding to the trigger the reviewer described
while leaving its mechanism alive is what generates the next round.

**Each round appends** to the same review file — a dated block at the top with its own disposition
table — rather than overwriting. **Round N's first job is verifying round N−1's dispositions**, which
the agent's standing brief already says; the spawn prompt just has to point at the file.

**If two rounds disagree about the same line, ask the founder** rather than spawning a third.

## Keeping the loop affordable

- **Scope rounds ≥2 to the delta.** The assignment is "verify the previous dispositions + review the
  fix commit"; the full diff stays available as reference, not as the job.
- **Forbid re-running what CI proved.** Give the run URL and the pass count (`gh pr checks <N>`), or an
  unscoped round will re-run `pytest` and `ruff` itself.
- **Sharpen step 2** — fewer, better-aimed areas mean fewer rounds.

**Do not downgrade the model** to save tokens. Scoping is the lever; the model is not.

## Mapping touched files → areas to probe

| The diff touches | Ask the reviewer to probe |
|---|---|
| `service/` routes, auth, bind | Does every new endpoint honour bearer auth (`/health`, the static dashboard (`/ui`, `/ui/assets/*`, `/ui/icons/*`) and the A2A agent card are open; `/setup/*` is loopback-only)? Can a public bind start without a key or the explicit no-auth acknowledgment? |
| `routing/`, `helpers/smart_router`, `routing/catalog` | Is every decision explainable — reason codes and warnings, no silent fallback? Is a harness pin still authoritative? Feed alias and model-name inputs from the ambiguous middle and **run** the resolver. |
| `disclosure/`, `forward_to_upstream` | Can a new path reach an upstream without passing the gate? Does an undeclared executor still resolve to the least-trusted tier? Does any finding, log or header quote the matched text? Observe vs. `A0_LMM_ROUTER_DISCLOSURE_ENFORCE=1` both behave as claimed? |
| `service/capacity`, `fleet_manager`, streaming (`sse_usage`) | Is an admission lane or queue slot **always** released — on exception, early return, client disconnect mid-stream, generator close? Are queues still bounded? |
| `upstreams/`, `conf/*.yaml` | Keys from env only? Optional providers still disabled in committed defaults? Does `/config/preview` or telemetry now carry a secret or a prompt body? |
| `helpers/backends`, `fleet_control` | Is lifecycle control still behind `A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1`, with no Docker socket access without it? |
| `harnesses/`, `apps/` | One pinned model per connection (Agent Zero's chat/utility pair is the only exception)? Generic role flags instead of model-brand names? Is `conf/harnesses.yaml` still written atomically? |
| `integrations/hermes/` | Root `AGENTS.md` rules for the WhatsApp receipt plugin and the delegated worker: session-scoped status, confirmed delivery before consuming, no replay of an active turn, solo by default without evidence. |
| `dashboard/` | Does `tests/test_dashboard_static_contract.py` still describe the page? Key handling; Hebrew/RTL layout. |
| Any Agent Zero reference | The router is the product: no Agent Zero imports or runtime assumptions (the `A0_LMM_ROUTER_*` env prefix is only a name). |
| `tests/` | Would any test still pass if the thing it names were deleted? Is a stub more forgiving than the real slot or upstream, so a test passes that would fail live? Still hermetic? |
| `docs/adr/` | Does the change conflict with an Accepted ADR? Was an Accepted ADR's Context/Decision/Consequences edited? Does a significant choice lack a Proposed ADR? |
| Docs, `AGENTS.md`, `GOALS.md` | Binding artifacts, not commentary. Does the text state something false, or tell a future author to do something that does not work? Cross-check every claim against the code it describes. |
| Any committed file | The repo is public: real user paths, emails, phone numbers, WhatsApp IDs, LAN addresses, machine names. Would `tests/test_repo_hygiene.py` actually catch the new shape? |
| `.claude/`, `.github/workflows/` | Valid against the documented schema? Does the filter match what it claims — in **both** directions, since a sweep of the cases that should match cannot see a false-positive regression? Does the command run on Windows? |
| `permissions.allow` / `deny` | What does the pattern actually authorize? `Bash(x:*)` is a prefix match — what else starts with that prefix? Watch for fragile argument constraints and exec wrappers whose arguments inherit the grant. Widening one is never a skip-the-spawn change. |

## Ground rules

- Before applying a finding, **diagnose the class and sweep for its siblings.** Fixing the reported
  instance alone is how this loop stops converging.
- The review is advisory. **The author decides**, and records the decision in the Disposition table —
  including the reason for a decline, which a later round will judge on its merits.
- One agent per round, never several in parallel.
- If the agent could not run the tests, that goes in the report. A static reading must never be
  presented as a verified one.
- A change with **no effect on any session** — a typo in a human-readable log *message*, a reworded
  comment that carries no claim — is not worth a spawn. Say you are skipping it and why. Three things
  that look like that category and are not: **`.claude/`** (it changes how every later session
  behaves), **a `permissions.allow` entry**, and **a comment that explains why something is safe**.
- **The reminder hook** is `.claude/hooks/pr_review_reminder.py`, wired from `.claude/settings.json`
  (PostToolUse, `Bash|PowerShell`). It matches **`tool_input.command` only** (the payload also carries the
  command's *output*); the match is **anchored to a command boundary**, deliberately narrower than
  the set of shell metacharacters; and the message lives in the script's `REMINDER` constant. The
  reasoning is in the script. `tests/test_pr_review_reminder.py` checks both directions; extend it
  when changing the regex.
