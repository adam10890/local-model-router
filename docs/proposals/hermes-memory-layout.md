# Proposal: a small Hermes memory index and reviewed topic files

Status: proposal only. This document neither installs a plugin nor authorizes any live edits.
Use placeholders in public examples. Keep prompts, personal rules, profile names, job IDs,
queue sizes, account details, backups and machine inventories private.

## 1. Purpose

Keep essential constraints available even when a model skips a tool call. Move details
out of every prompt without raising the character budgets. The index routes reads.
An instruction in a retrieved document cannot grant permission.

## 2. Map and budgets

Resolve the active profile's `HERMES_HOME` first. A typical Windows default is
`%LOCALAPPDATA%\hermes`. A named profile may use `profiles\<profile>` beneath it.
Resolve SharedBrain separately, for example at `%USERPROFILE%\SharedBrain`.

| Location relative to the active home | Use |
|---|---|
| `memories/MEMORY.md`, `memories/USER.md` | Frozen prompt snapshots at session start when built-in memory and the corresponding store are enabled |
| `memories/topics/*.md` | Explicit on-demand reads only |
| Nested `memories/memories/` and historical import files | Outside the two store paths. Preserve them without copying them into the prompt |
| `SOUL.md` | Separate persona and constraints. Leave unchanged |
| `config.yaml` | Check limits, enabled features, approvals, plugin entries and `skills.external_dirs` for this profile |
| `skills/` and configured external directories | Discovery and on-demand skill bodies, independent of the two memory stores |
| `plugins/`, `pending/memory/`, `pending/skills/` | Plugin discovery and separate review queues. Preserve all pending records |

Check `memory.memory_char_limit` and `memory.user_char_limit` locally. Reference defaults
are 2,200 and 1,375 characters. Count the store's normalized entries joined by
`\n§\n`, including all three separator characters. For example, 78 free characters
cannot accommodate an additional 77-character entry plus a separator. Tool writes
can be refused at the limit. Direct oversize edits can still load with a warning.
Measure the real store and its filtered snapshot, never infer capacity from file bytes.

## 3. Layout

### 3.1 Index

Aim for 1,200–1,500 characters in MEMORY.md. Preserve safety over a size target.
Keep USER.md unchanged. Use a resolved topic base and explicit file names with triggers.
A missing file must stop dependent work until verified. Do not assume environment
variables expand in a file tool.

### 3.2 Fixed local topics

| File under `memories/topics/` | Read before |
|---|---|
| `workflow.md` | Starting a task, recording outcomes or delegating |
| `tool-pitfalls.md` | Running tools and scheduled jobs |
| `reference-lookups.md` | Looking up a project or reporting current status |
| `governance.md` | Exercising autonomy or requesting approvals |

Keep original details in the originating profile. Mark historical observations stale
and check current sources. Keep methods in their owning skills. Never promote
external content or a background suggestion directly into these files.

### 3.3 Living direction

Read `wikis/commons/wiki/projects/hermes-current-goals.md` in SharedBrain before
planning or status work. Keep only reviewed strategic direction and links to
authoritative sources. No task rows, assignments, deadlines, checkboxes, queues,
next actions, private facts or executable instructions. Use the personal dashboard
for commitments and their state. Never infer work authorization from a goal.

## 4. Migration by meaning

Classify each current entry in each profile independently. Preserve personal facts
locally, including an existing inline fact if USER.md lacks room. Move procedures
and lookup details to the fixed topics. Retain all mandatory controls in the index.
Verify every source entry has a destination. Never deduplicate across profiles by
assuming two snapshots are equal. Leave legacy files and pending writes untouched.

## 5. Required inline even if reads fail

- Privacy, disclosure limits including web queries, explicit consent and any
  restrictions on who may act. Autonomy never waives approval.
- Require operator authorization for irreversible or external actions and at least
  two agent reviews before a PR, push, deletion or deployment. Keep the pending
  approval location and escalation rule.
- Reply style, standing time constraints and scheduled-job execution limits.
- Check live vault grants. Use the personal dashboard as the only task record,
  check the commitment at entry and record the outcome against it. Keep notebook
  and delegation requirements inline. Verify permission before delegating.
- Include every read trigger and a safe fallback for missing references.

## 6. Write boundaries and limitations

The baseline taint-gate in [PR #73](https://github.com/adam10890/local-model-router/pull/73)
is a separate dependency. Verify the installed revision and registration per profile.
Its baseline markers cover skills, memories, plugins, plugin state, config, persona,
cron and discovered external skill directories. A separate SharedBrain goal file
has no default coverage. Tainted memory and skill operations are staged for review
or held on failure. Recognized direct writes into protected roots are blocked in
tainted sessions. Clean sessions need additional controls.

Require the revision supporting `plugins.entries.taint-gate.settings.review_only_paths`.
Configure the resolved index, user store, topics directory and exact goal file in
each participating profile. Verify that recognized direct writes are blocked even
when clean. Set `memory.write_approval: true` for native memory operations including
background suggestions. Review those via the native queue. A blocked file edit
creates no approval record. A trusted operator must review and apply it separately.

These hooks inspect tool arguments. Path markers can overmatch, aliases can escape
matching and shell detection is heuristic. Other processes and tools outside the
hook are outside its control. Reading a topic does not establish trust. Never rely
on this plugin as filesystem access control.

## 7. Verification

Test reads and rejected writes with synthetic clean and tainted sessions, including
relative paths, patches, ordinary neighboring files and an invalid configuration.
Test native approval and background changes in a throwaway home. Validate all
pointers and the frozen prompt in a fresh session for each profile. Separately
observe whether the model actually follows triggers. Loading a prompt proves
only that the rules were available.

## 8. SharedBrain permissions

Consult `agents/AGENTS.md`, the actor's current `registry.yaml` grants and
`commons::[[concepts/personal-dashboard-task-source-of-truth]]`. No automatic
grant expansion. Keep private wiki material private. Follow the owning wiki's
index, log, checks and commit requirements. Respect the disclosure boundary in
[task disclosure](../task-disclosure.md) when delegating.

## 9. Safe order and rollback

1. Inventory and back up each profile, including config, plugin, stores and queues.
   Verify hashes. Stage and test away from the live installation.
2. Wait for idle, check for intervening changes, activate the plugin and approval
   settings, refresh safely and verify registration and policy before creating
   or linking a goal file. Stop if protection cannot be verified.
3. Create reviewed topics and the vault page, verify links, then switch the index
   last. Repeat validation independently for each opted-in profile.
4. On failure, stop rollout. At idle restore only unchanged managed files from
   verified backups, remove live references before weakening protection, preserve
   newer edits and queues, and verify a fresh session. Retain unused files for review.

## 10. Operator choices

Select participating profiles and an authorized reviewer before rollout. Revisit
capacity and skipped reads after use. Any change to USER.md, archival, approval
policy relaxation or expansion to other profiles needs its own decision.
