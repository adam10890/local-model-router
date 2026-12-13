# taint-gate

Hermes plugin: **write approval only in sessions that touched untrusted content.**

Hermes keeps improving its own skills and memory. That is the point of Hermes, but it is also the path for memory poisoning: a page or Moltbook post can plant an instruction that Hermes later saves as a skill or memory. The built-in `memory.write_approval` / `skills.write_approval` gates are global, so turning them on stops all self-improvement. taint-gate makes the gate per session:

- **Clean session** (Adam's own chat, local work, his own repos): memory and skill writes go through as usual.
- **Tainted session** (it read untrusted content): memory and skill writes are **staged** into Hermes' own pending store. Adam reviews them with the usual `/memory pending`, `/skills pending`, `/skills diff <id>`, `/memory approve <id>`, `/skills approve <id>`. Direct `write_file`/`patch` or shell writes into skills, memory or Hermes control files are blocked there. This closes the hole where the built-in gate does not cover the generic file tools (upstream #60440).

## What taints a session

| Trigger | Example |
|---|---|
| Anything mentioning `moltbook` (always, cannot be allowlisted) | `curl https://www.moltbook.com/...`, reading the Moltbook credentials file |
| `web_search` | any query (snippets are untrusted). Set `taint_web_search: false` to change. |
| `web_extract`, `vision_analyze`, `video_analyze` | a URL outside the allowlist |
| `browser_*` | a URL outside the allowlist, or no URL visible in the call |
| `terminal`, `execute_code`, `process_manage` | a network command (`curl`, `wget`, `Invoke-WebRequest`, `requests.get`, `git clone`, ...) to a host outside the allowlist, or with no visible host; web tools called from code |
| `skill_view` of an untrusted skill | `agent-platform-onboarding`, `agent-security-defense` |
| The `moltbook-digest` cron job | sessions `cron_978d9adcc90f_*` |
| Files from untrusted folders | `~/Downloads` |
| `delegate_task` | a subagent that may browse (no `toolsets` list, or one with web/browser) |

The allowlist is by host plus optional path prefix. Default: localhost and private networks, `github.com/adam10890`, `github.com/Kubutz-os` (and their API and raw hosts).

Taint is per session. It carries into the background-review fork (it shares the parent's session id, `agent/background_review.py`), into compression children and subagents (via `parent_session_id` in `state.db`), and into tools reached through the `tool_call` bridge (Hermes re-fires `pre_tool_call` with the real tool name, `tools/calls.py`).

**Fail safe:** no session id, unreadable taint state or a DB error count as tainted. If staging fails, the write is blocked, never let through.

## How it works (Hermes 1.0.2, commit 750c82d8c6e)

One `pre_tool_call` hook (`hermes_cli/plugins.py`, `_get_pre_tool_call_directive_details`). It fires for agent-level tools (`memory`) and registry tools alike (`agent/agent_runtime_helpers.py`, `agent/tool_executor.py`, `tools/calls.py`).

1. Every call is checked by `taint.detect()`. A hit marks the session in `<HERMES_HOME>/plugin-data/taint-gate/state.json` and logs a `taint-gate: session ... tainted by ...` warning plus an `events.jsonl` line.
2. A persistent write in a tainted session is staged with Hermes' own `approval.write_approval.stage_write`, in the exact payload shape `memory` and `skill_manage` stage themselves (memory ops pinned with `_pin_matched_entries`, as Hermes does). The hook returns `{"action": "block"}` with a message telling the agent the write is waiting for approval, not to retry, and to tell Adam in one line.
3. Identical retries return the same pending id (no duplicate records).

The plugin does **not** change `write_approval_enabled()`. The global switches keep working on their own.

### Visibility

- `/taint`: is this session tainted, why, and pending counts.
- `/taint list`: the last 10 tainted sessions, with staged and blocked counts.
- `/taint clear`: mark this session clean (only Adam can send slash commands).
- `logs/agent.log`: lines starting `taint-gate:`. Full history: `plugin-data/taint-gate/events.jsonl`.

There is no separate WhatsApp push. The staged message tells Hermes to mention the pending change in its reply.

## Settings (optional)

```yaml
plugins:
  entries:
    taint-gate:
      settings:
        allowlist: [localhost, 127.0.0.1, github.com/adam10890, docs.python.org]
        untrusted_dirs: ["~/Downloads"]
        untrusted_skills: [agent-platform-onboarding, agent-security-defense]
        untrusted_cron_jobs: ["978d9adcc90f"]
        untrusted_tools: []          # extra tool names, "prefix*" allowed
        taint_web_search: true
        taint_on_delegate: true
        trust_private_networks: true
        retention_days: 30
```

Setting `allowlist` replaces the default list.

## Install (needs Adam's approval: Hermes files and config, plus a restart)

1. Copy this folder, without `tests/`, to `%LOCALAPPDATA%\hermes\plugins\taint-gate\` (`__init__.py`, `taint.py`, `store.py`, `gate.py`, `plugin.yaml`).
2. Back up the config: `copy %LOCALAPPDATA%\hermes\config.yaml %LOCALAPPDATA%\hermes\config.yaml.bak-taint-gate-YYYYMMDD`.
3. In `config.yaml`, add the plugin and turn the global gates back off:

   ```yaml
   plugins:
     enabled:
       - taint-gate
   memory:
     write_approval: false
   skills:
     write_approval: false
   ```

4. Restart the gateway while idle: `hermes gateway restart`.
5. Check: `logs/agent.log` shows `taint-gate registered`, and `/taint` on WhatsApp answers "clean".
6. Smoke test: ask Hermes to web-search something, then to remember a fact. You should see "waiting for approval" and the record in `/memory pending`.

Do step 3 only after step 5 works. Until then the global gates stay on.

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
