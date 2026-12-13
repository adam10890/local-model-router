# Proposal: Hermes memory as an index plus on-demand files (DOX-style)

Status: **proposal only**. Nothing in Hermes or SharedBrain has been changed. Adam reviews this, and Codex is asked for a verdict, before any change.

Privacy: this document is in a public repository. It lists categories and paths only. No memory content is quoted.

## 1. Why

Hermes loads its built-in memory into every session's system prompt. The memory store is almost full:

| Store | Used / limit | Entries |
|---|---|---|
| `MEMORY.md` (agent memory) | 2,190 / 2,200 chars | 14 |
| `USER.md` (user profile) | 1,297 / 1,375 chars | 9 |

A new entry no longer fits: on 2026-12-13 an add was refused with "would exceed the limit". Every fact competes for the same small always-loaded budget, including facts Hermes needs only for one kind of task.

The idea is the DOX pattern: a short always-loaded **index** that holds the rules that must never be missed, plus one line per topic pointing to a separate file. Hermes reads a topic file with `read_file` only when the task needs it.

## 2. Where memory and instruction files live today

`%LOCALAPPDATA%\hermes` is `HERMES_HOME` for the default profile.

| What | Path | Loaded when | Notes |
|---|---|---|---|
| Agent memory | `%LOCALAPPDATA%\hermes\memories\MEMORY.md` | Every session, in the system prompt | Entries separated by a `§` line. Written by the `memory` tool. |
| User profile | `%LOCALAPPDATA%\hermes\memories\USER.md` | Every session | Same tool, `target="user"`. |
| Old nested copy | `%LOCALAPPDATA%\hermes\memories\memories\{MEMORY,USER}.md` | Not loaded | Dated May 2026. Candidate for archive later, not deletion. |
| WSL import | `%LOCALAPPDATA%\hermes\memories\wsl-import-20260706.md` | Not loaded | Legacy import. |
| Profile copy | `%LOCALAPPDATA%\hermes\profiles\devaloper\memories\{MEMORY,USER}.md` | Sessions of that profile | Separate files with content identical to the default profile today. A change to the default memory does not reach it. |
| Persona | `%LOCALAPPDATA%\hermes\SOUL.md` | Every session | Plus `SOUL-*-20261212.md` drafts next to it, and `profiles\{devaloper,operator,imperium-uncensored}\SOUL.md`. |
| Pending memory writes | `%LOCALAPPDATA%\hermes\pending\memory\*.json` | Reviewed with `/memory pending` | 21 records waiting. `pending\skills\` is empty. |
| Skills | `%LOCALAPPDATA%\hermes\skills\` (about 250 `SKILL.md`) | Skill index in prompt, body on `skill_view` | Curator ledger and usage files live here too. |
| Shared skills hub | `%USERPROFILE%\.agents\skills\` (46 skills) | Same as skills | Loaded through `skills.external_dirs`. |
| Legacy skills folder | `%USERPROFILE%\.hermes\skills\` | Not the active home | Named as legacy in SharedBrain `agents/hermes.md`. |
| Plugins | `%LOCALAPPDATA%\hermes\plugins\` | Startup | Includes `taint-gate` (PR 73) and `whatsapp-receipt-acks`. |
| Cron jobs | `%LOCALAPPDATA%\hermes\cron\jobs.json` | Scheduler | |
| SharedBrain | `%USERPROFILE%\SharedBrain\` | On demand | Constitution `agents/AGENTS.md`, `registry.yaml`, Hermes entry `agents/hermes.md`. Current branch `codex/sharedbrain-codex-tools`. |

### The char-limit keys

- `memory.memory_char_limit` (2,200) and `memory.user_char_limit` (1,375) are in `config.yaml`. Defaults are the same (`hermes_cli/config_defaults.py`).
- They cap the whole store in characters. A `memory` add or patch that would go over the cap is refused, and the tool asks the model to consolidate.
- The cap does **not** truncate. If a file grows past the cap by another route (hand edit, `write_file`), Hermes logs a warning and still loads every entry (`tools/memory_tool_store.py`).
- So raising the cap is possible but costs prompt tokens in every session. The index design saves those tokens instead.

## 3. Proposed layout

### 3.1 Always loaded: the index (`memories\MEMORY.md`)

Target size: about 1,200 to 1,500 characters, leaving room to grow. It holds:

1. **Critical rules inline**, short, one line each (see section 5).
2. **One line per topic**: topic name, the file to read, and when to read it. Example shape: `Topic: read <path> before <kind of task>.`
3. **One line for current goals**: read the living file (section 3.3) at the start of planning or status work.

`USER.md` stays as it is for now. It has room (78 chars). The same pattern can be applied later if it fills up.

### 3.2 Fixed instruction files (stable rules)

Proposed folder: `%LOCALAPPDATA%\hermes\memories\topics\`, one file per topic, for example `workflow.md`, `tool-pitfalls.md`, `reference-lookups.md`, `governance.md`.

Why local, not SharedBrain:
- The `memory` tool and the memory folder are Hermes's own store, and taint-gate already protects `memories\` from writes in tainted sessions (section 6).
- These files are operating rules for Hermes, not shared knowledge. SharedBrain's constitution says durable knowledge belongs in the vault, so rules that other agents also follow should stay linked to their existing SharedBrain pages instead of being copied.

Each fixed file ends with links to the SharedBrain pages that own the shared version of a rule, so there is one source of truth.

### 3.3 Living file (goals and tasks that change)

Proposed **one** file: `%USERPROFILE%\SharedBrain\wikis\commons\wiki\projects\hermes-current-goals.md`.

- It holds Hermes's current goals, active work and next steps, with a "last updated" date at the top.
- Hermes (`agent_id: hermes`) has write access to `commons` in `registry.yaml`, so it can keep the file current. Each update follows the vault rules: append to `wikis/commons/wiki/log.md` with `(by hermes)`, and commit.
- It is **not** a second task list. SharedBrain `agents/AGENTS.md` says the personal dashboard is the source of truth for Adam's tasks. The living file links to that source and records goals and direction, not a copy of the task list.
- Link it from `wikis/commons/wiki/projects/kanban.md` or the commons index so other agents find it.

Alternative location: `wikis/commons/wiki/entities/hermes-agent.md` already exists. A separate page is cleaner because that entity page describes Hermes, while goals change often.

### 3.4 Fixed vs living

| Kind | Changes | Where | Who writes |
|---|---|---|---|
| Index | Rarely | `memories\MEMORY.md` | Hermes `memory` tool, Adam |
| Fixed instructions | Rarely, reviewed | `memories\topics\*.md` | Hermes in clean sessions, Adam |
| Living goals | Often | SharedBrain commons page above | Hermes (`hermes`), reviewed by Adam |

## 4. Mapping of the current `MEMORY.md` entries

Entries are described by category only.

| # | Category | Proposed home | Why |
|---|---|---|---|
| 1 | Where SharedBrain is, and which bot may write to which workspace | Index, one short line | Needed before any vault write. |
| 2 | Personal context about Adam | `USER.md` if it fits, otherwise stays in index as one line | Belongs with user profile facts. `about_user` in SharedBrain is private and is not a target for copies. |
| 3 | Data boundary: never send private information out | **Inline in index** | Safety rule. Must apply even if no file is read. |
| 4 | Code style preference | Fixed: `topics\workflow.md` | Only matters for coding tasks. |
| 5 | How to run scheduled and background jobs | Fixed: `topics\workflow.md` | Only matters when starting jobs. |
| 6 | Tool pitfalls | Fixed: `topics\tool-pitfalls.md` | Only matters when using those tools. |
| 7 | Project status snapshot | **Living file** in SharedBrain | Changes over time. |
| 8 | Documentation lookup hint | Fixed: `topics\reference-lookups.md` | Reference only. |
| 9 | Standing personal time rule | **Inline in index** | Must be respected in any scheduling, without a file read. |
| 10 | Task workflow (dashboard session and routing) | Fixed: `topics\workflow.md`, pointer in index | Long entry. Needed when a task starts, so the index line says "read before starting a task". |
| 11 | Reply style | **Inline in index** | Applies to every reply. |
| 12 | Pending-approval queue location and rule | **Inline in index** | Governs blocking questions. |
| 13 | Peer-review gate before push, delete or deploy | **Inline in index** | Safety gate before irreversible actions. |
| 14 | Autonomy statement | Fixed: `topics\governance.md`, one short line in index | Stable, but shapes initiative. |

Rough result: the index keeps about 6 short inline rules plus about 6 topic lines. Exact sizes are checked during implementation.

## 5. What must stay inline

A model may skip `read_file`, especially a small local model. Anything whose miss causes harm or breaks Adam's rules stays inline:

- Data boundary and privacy (entry 3).
- Peer-review gate before push, delete or deploy (entry 13).
- Reply style (entry 11).
- Pending-approval queue rule (entry 12).
- Standing personal time rule (entry 9).
- The pointers themselves, each with a trigger ("before starting a task, read ...").

Rules that only matter inside one kind of task can move out, because the index line names the trigger.

## 6. Interaction with taint-gate

taint-gate (PR 73, installed) blocks `write_file`, `patch` and shell writes in tainted sessions into these protected roots: `skills`, `memories`, `plugins`, `plugin-data\taint-gate`, `config.yaml`, `SOUL.md`, `cron`, and `skills.external_dirs`. In tainted sessions, `memory` and `skill_manage` writes are staged for approval.

- **Fixed topic files under `memories\topics\`**: covered for `write_file`, `patch` and shell writes, because the whole `memories` folder is protected. The `memory` tool itself only writes `MEMORY.md` and `USER.md`, so topic files are edited with file tools.
- **The index**: covered. `memory` writes are staged in tainted sessions, and direct file writes are blocked.
- **Living file in SharedBrain**: **not covered**. SharedBrain is outside the protected roots, so a tainted session can edit it with file tools. Proposed fix: add the living file's path (or the commons `projects` folder) to taint-gate's protected roots through a plugin setting, so it does not need a code change if the plugin supports extra roots. Today it builds the list itself, so this would be a small plugin change. Listed as a proposal only.
- **Reads**: reading topic files does not taint a session. If a topic file ever held outside content, it should be treated as untrusted.

## 7. Cost and risks

- **Read cost**: each on-demand file costs one `read_file` call and its tokens, only when used. Keep each topic file short (under about 2,000 characters).
- **Skipped reads**: mitigated by inline critical rules and trigger words in each pointer (section 5).
- **Stale pointers**: if a topic file moves, the index line breaks silently. Keep file names stable and list them in one place.
- **Two copies**: the `devaloper` profile has its own identical memory copy. Decide whether it follows the same layout.
- **Old clutter**: the nested `memories\memories\` folder and the WSL import are not loaded. Archive them only with Adam's approval.
- **Background review**: Hermes's background memory review writes to `MEMORY.md`. After the change it must learn to update topic files instead of adding detail to the index. Check this in the first week.

## 8. SharedBrain permissions

From `registry.yaml` (access update 2026-12-05): `hermes` reads all wikis and writes all 9 wikis, including `commons`. `about_user` is private: never copy it into a less private wiki without Adam's consent.

**No registry change is needed** for the living file in `commons`. If Adam prefers the living file in another wiki, check that wiki's grant first.

## 9. Suggested implementation order (only after approval)

1. Back up `memories\MEMORY.md`.
2. Create `memories\topics\` and write the fixed files from the mapped entries.
3. Create the living file in SharedBrain commons, with a log entry and commit by `hermes` or the agent Adam chooses.
4. Rewrite `MEMORY.md` as the index, keeping the inline rules.
5. Start a new session and check the prompt size, and that Hermes reads the right topic file when a task needs it.
6. Optionally extend taint-gate to protect the living file.
7. Rollback: restore the `MEMORY.md` backup. The topic files can stay unused.

## 10. Decisions for Adam

1. Approve the index design, with the inline rules in section 5.
2. Fixed topic files in `%LOCALAPPDATA%\hermes\memories\topics\` (recommended), or in SharedBrain.
3. Living file path: `wikis/commons/wiki/projects/hermes-current-goals.md` (recommended).
4. Should the `devaloper` profile memory get the same layout?
5. Should taint-gate be extended to protect the living file in SharedBrain?
6. Should `USER.md` get the same treatment later?
