# taint-gate

Hermes plugin for per-session approval and optional review-only destinations.

- In a clean session native approval settings still apply.
- After untrusted input, memory and skill changes wait in the native pending store.
  Review with `/memory pending` or `/skills pending`. Recognized direct file and shell
  writes into protected roots are blocked.
- Configure `review_only_paths` to hold direct writes in both cases. The hook does
  not queue blocked file edits. Review and apply these separately. Pair this with
  `memory.write_approval: true` for native memory operations in every session.

## What taints a session

| Trigger | Example |
|---|---|
| Anything mentioning `moltbook` (always, cannot be allowlisted) | `curl https://www.moltbook.com/...`, reading the Moltbook credentials file |
| `web_search` | any query (snippets are untrusted). Set `taint_web_search: false` to change. |
| `web_extract`, `vision_analyze`, `video_analyze` | a URL outside the allowlist |
| `browser_*` | a URL outside the allowlist, or no URL visible in the call |
| `terminal`, `execute_code`, `process_manage` | a network command (`curl`, `wget`, `Invoke-WebRequest`, `requests.get`, `git clone`, ...) to a host outside the allowlist, or with no visible host; web tools called from code |
| `skill_view` of an untrusted skill | `agent-platform-onboarding`, `agent-security-defense` |
| A configured cron job (synthetic example) | sessions `cron_0123456789ab_*` |
| Files from untrusted folders | `~/Downloads` |
| `delegate_task` | a subagent that may browse (no `toolsets` list, or one with web/browser) |

The built-in allowlist covers loopback. Configure trusted repository prefixes and job IDs locally. A missing job list matches no scheduled job by ID. Keep existing operator settings when updating.

Taint is per session. It carries into the background-review fork (it shares the parent's session id, `agent/background_review.py`), into compression children and subagents (via `parent_session_id` in `state.db`), and into tools reached through the `tool_call` bridge (Hermes re-fires `pre_tool_call` with the real tool name, `tools/calls.py`).

**Fail safe:** no session id, unreadable taint state or a DB error count as tainted. If staging fails, the write is blocked, never let through.

## How it works (Hermes 1.0.2, commit 750c82d8c6e)

One `pre_tool_call` hook (`hermes_cli/plugins.py`, `_get_pre_tool_call_directive_details`). It fires for agent-level tools (`memory`) and registry tools alike (`agent/agent_runtime_helpers.py`, `agent/tool_executor.py`, `tools/calls.py`).

1. Every call is checked by `taint.detect()`. A hit marks the session in `<HERMES_HOME>/plugin-data/taint-gate/state.json` and logs a `taint-gate: session ... tainted by ...` warning plus an `events.jsonl` line.
2. A persistent write in a tainted session is staged with Hermes' own `approval.write_approval.stage_write`, in the exact payload shape `memory` and `skill_manage` stage themselves (memory ops pinned with `_pin_matched_entries`, as Hermes does). The hook returns `{"action": "block"}` with a message telling the agent the write is waiting for approval, not to retry, and to tell the operator in one line.
3. Identical retries return the same pending id (no duplicate records).

The plugin does **not** change `write_approval_enabled()`. The global switches keep working on their own.

### Visibility

- `/taint`: is this session tainted, why, and pending counts.
- `/taint list`: the last 10 tainted sessions, with staged and blocked counts.
- `/taint clear`: mark this session clean (only the operator can send slash commands).
- `logs/agent.log`: lines starting `taint-gate:`. Full history: `plugin-data/taint-gate/events.jsonl`.

There is no separate WhatsApp push. The staged message tells Hermes to mention the pending change in its reply.

## Settings (optional)

```yaml
plugins:
  entries:
    taint-gate:
      settings:
        allowlist: [localhost, 127.0.0.1, github.com/example-org, docs.python.org]
        untrusted_dirs: ["~/Downloads"]
        untrusted_skills: [agent-platform-onboarding, agent-security-defense]
        untrusted_cron_jobs: ["0123456789ab"]
        review_only_paths: ["~/vault/projects/goals.md", "~/profile/memories/topics"]
        untrusted_tools: []          # extra tool names, "prefix*" allowed
        taint_web_search: true
        taint_on_delegate: true
        trust_private_networks: true
        retention_days: 30
```

Setting the allowlist replaces the default list. The paths above are examples.
Configure review_only_paths in every participating profile before using a shared
page as context. For these paths the hook holds recognized direct file edits and
shell writes even from clean sessions. It does not stage arbitrary edits. Propose
the diff to the operator and use a separately reviewed writer. Enable the built-in
memory.write_approval setting to review memory-tool changes from clean sessions.
Do not give a background reviewer generic file-write tools.

Detection uses path markers and command patterns. It cannot enforce OS access control. Reads
are context, never authority. Restrict independent writers separately. Verify the
policy after reload with synthetic paths, including a read and an unrelated write.
An invalid path list holds file writes until the operator repairs the setting.

## Install (needs the operator's approval: Hermes files and config, plus a restart)

1. Copy this folder, without `tests/`, to `%LOCALAPPDATA%\hermes\plugins\taint-gate\` (`__init__.py`, `taint.py`, `store.py`, `gate.py`, `plugin.yaml`).
2. Back up the config: `copy %LOCALAPPDATA%\hermes\config.yaml %LOCALAPPDATA%\hermes\config.yaml.bak-taint-gate-YYYYMMDD`.
3. In `config.yaml`, add the plugin and choose the global approval settings explicitly:

   ```yaml
   plugins:
     enabled:
       - taint-gate
   memory:
     write_approval: true
   skills:
     write_approval: true
   ```

4. Restart the gateway while idle: `hermes gateway restart`.
5. Check: `logs/agent.log` shows `taint-gate registered`, and `/taint` on WhatsApp answers "clean".
6. Smoke test: ask Hermes to web-search something, then to remember a fact. You should see "waiting for approval" and the record in `/memory pending`.

Keep both global gates on until step 5 works. Only then consider relaxing skill approval if explicitly authorized.

## Rollback

1. Turn the global gates back on: `/memory approval on` and `/skills approval on` (or restore `config.yaml.bak-taint-gate-YYYYMMDD`).
2. Remove `taint-gate` from `plugins.enabled` and restart the gateway.
3. Records it already staged stay in `/memory pending` and `/skills pending` (approve or reject them as usual). `plugin-data/taint-gate/` can be deleted.

## Tests

```
cd integrations/hermes/taint-gate/tests
python -m pytest -q                                  # detection + gating with stubbed Hermes
set HERMES_AGENT_SRC=%LOCALAPPDATA%\hermes\hermes-agent
%LOCALAPPDATA%\hermes\hermes-agent\venv\Scripts\python.exe -m pytest -q   # + real Hermes staging and /approve replay
```

The integration test uses a throwaway `HERMES_HOME` and never touches the live install.

## Limits

- Detection reads tool arguments, not results. Content reaching a session another way is not seen: MCP and connector tools (add them to `untrusted_tools`), `session_search` over older tainted sessions, `gh` reading other people's issues, or a script whose URL is hidden in a file.
- The shell write check is a pattern match (a protected path plus a write verb in the same command). A command that `cd`s into a skill folder and writes a relative path is not caught. Locked skills (`hermes curator lock`) stay protected by Hermes itself.
- Staging uses Hermes internals (`stage_write`, `_pin_matched_entries`). Re-run the integration test after a Hermes update. If they move, the plugin blocks instead of staging (fail safe).
- Taint lives in the plugin's state file, not in Hermes' session DB. `/taint clear` is the only way to untaint a session, and entries expire after `retention_days`.
