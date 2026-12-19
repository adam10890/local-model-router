# Interactive sessions own the GPU model: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A scheduled or background Hermes session never replaces the GPU model while a person's chat is active.

**Architecture:** `HermesModelWatcher` loads the model of the most recently active Hermes session. Change only that ranking: interactive sessions outrank background ones, and recency breaks ties inside each group. The session row already carries `source`, so no new state, timer or setting is needed.

**Tech Stack:** Python, SQLite (read-only), pytest.

**Spec:** this file, "Evidence" and "Decision needed". Constraining ADRs: 0006 (a wrong answer is worse than a slow one), 0007 (no product change without owner approval), 0015 (the newest recent Hermes session chooses the single GPU model).

## Evidence

- On 2026-12-16, 14:10 to 15:20 UTC, completed requests alternated between the two models 12 times. 391 Hermes requests were rejected with `gpu_swap_in_progress` and 198 completed. Rejections include client retries.
- Two kinds of session overlapped: one WhatsApp chat on `uncensored`, and two `cron` sessions on `local`. Each new message made its own session the newest, so the desired model flipped.
- Replaying those message timestamps (3-second poll, 900-second window) gives 58 changes of the desired model under today's rule and 0 under this one. Fewer real swaps happened because a swap in progress absorbs several changes.
- This was one day and one `uncensored` chat. Scheduled jobs run daily, so it can recur whenever a chat selects a model other than the scheduled jobs' model.

## Decision needed

While a chat holds `uncensored`, a scheduled job that asked for `local` runs on the loaded model. This already happens today: 72 such requests completed on 2026-12-16. Under this plan the whole job runs that way instead of part of it. The connection's `uncensored_tool_allowlist` still applies, so such a job may have fewer tools.

Recommended: accept this. Alternative: refuse background requests until the chat has been quiet for 15 minutes. That needs the router to identify the calling session, which it cannot do today, and Hermes gives up after three retries.

## Global Constraints

- Background sources are exactly `cron`, `kanban`, `subagent`. Every other value, including a missing one, counts as interactive, which keeps today's behaviour for it.
- With no interactive session in the window, background sessions choose the model as they do today.
- The Hermes database is opened read-only. An older schema without `source` must keep working.
- `set_override_profile` keeps precedence over any session.
- No change to `active_window_seconds`, `swap_wait_seconds`, or any machine-local file.
- ADR 0015 is Accepted and is not edited. The change ships with a Proposed ADR that amends it; only the owner accepts it.
- Public repository: no user paths, session IDs or message text in code, tests or docs.

## Review Focus

- The chat selected a cloud model while a job wants `local`: the job's local model is chosen, not nothing.
- The chat ended or was archived: it stops outranking jobs at once.
- The chat has been quiet for over 15 minutes: jobs choose again.
- The database has no `source` column: selection works by recency, with no `sessions_unavailable` warning.
- `source` is NULL or unknown: treated as interactive.

## Out of scope

- Two interactive chats on different models can still alternate. The records since 2026-12-08 show no such overlap. If it appears, reuse `swap_hold_seconds` from `capacity.py`.
- Enabling `swap_wait_seconds` (ADR 0021). It is a separate setting and would only have hidden this loop.

---

### Task 1: Rank interactive sessions first

**Files:**
- Modify: `local_model_router/service/hermes_model_watcher.py` (`pick_session_model`, `_read_sessions`)
- Test: `tests/test_hermes_model_watcher.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `BACKGROUND_SESSION_SOURCES: frozenset[str]`. `_read_sessions` rows gain a `source` key (`None` when the column is absent). Both function signatures stay the same.

- [ ] **Step 1: Add the tests** (and `import pytest`, which this file does not import yet)

```python
def _session(model, at, source, **extra):
    return {"model": model, "last_activity_at": at, "ended_at": None, "archived": 0, "source": source, **extra}


@pytest.mark.parametrize("background", ["cron", "kanban", "subagent"])
def test_interactive_session_outranks_newer_background_session(background):
    rows = [_session("uncensored", 1, "whatsapp"), _session("ornith", 9, background)]
    assert pick_session_model(rows) == "qwen38_27b"


@pytest.mark.parametrize("source", [None, "", "desktop", "something-new"])
def test_unknown_source_counts_as_interactive(source):
    rows = [_session("uncensored", 1, source), _session("ornith", 9, "cron")]
    assert pick_session_model(rows) == "qwen38_27b"


@pytest.mark.parametrize(
    "chat",
    [
        _session("some-cloud-model", 1, "whatsapp"),
        _session("uncensored", 1, "whatsapp", ended_at=5),
        _session("uncensored", 1, "whatsapp", archived=1),
    ],
)
def test_background_session_chooses_when_no_eligible_chat(chat):
    assert pick_session_model([chat, _session("ornith", 9, "cron")]) == "ornith"


@pytest.mark.parametrize("with_source, chat_age, expected", [
    (True, 60, "qwen38_27b"),   # active chat wins
    (True, 901, "ornith"),      # quiet chat leaves the window
    (False, 60, "ornith"),      # old schema: recency only
])
def test_watcher_reads_source_from_hermes_db(tmp_path, with_source, chat_age, expected):
    watcher, _manager = _watcher(tmp_path)
    now = time.time()
    conn = sqlite3.connect(watcher.cfg.hermes_home / "state.db")
    conn.execute(
        "CREATE TABLE sessions (model TEXT, model_config TEXT, last_activity_at REAL, "
        "started_at REAL, ended_at REAL, archived INTEGER" + (", source TEXT)" if with_source else ")")
    )
    for model, at, source in (("uncensored", now - chat_age, "whatsapp"), ("ornith", now - 1, "cron")):
        values = [model, None, at, at, None, 0] + ([source] if with_source else [])
        conn.execute(f"INSERT INTO sessions VALUES ({','.join('?' * len(values))})", values)
    conn.commit()
    conn.close()
    assert watcher.read_desired() == expected
    assert watcher.warning is None
```

- [ ] **Step 2: Run them and see the new rule fail**

Run: `python -m pytest tests/test_hermes_model_watcher.py -q`
Expected: the "outranks", "unknown source" and `(True, 60)` cases fail with `ornith`; the rest pass.

- [ ] **Step 3: Implement**

- Add `BACKGROUND_SESSION_SOURCES = frozenset({"cron", "kanban", "subagent"})`.
- In `pick_session_model`, sort by the pair (is interactive, timestamp), descending. The eligibility loop stays as it is.
- In `_read_sessions`, select `source` in both queries when it is in `columns`, otherwise `NULL AS source`.
- Leave this comment at the query limit: `# ponytail: newest 32 rows; a chat hidden behind 32 newer jobs in 15 minutes loses. Rank in SQL if that happens.`

- [ ] **Step 4: Run the affected tests**

Run: `python -m pytest tests/test_hermes_model_watcher.py tests/test_gpu_swap_api.py tests/test_dynamic_context.py tests/test_studio_lease_cpu_overflow.py -q`
Expected: all pass.

- [ ] **Step 5: Commit** with message `fix: keep the chat's GPU model while background jobs run`

### Task 2: Record the decision and ship

**Files:**
- Create: a Proposed ADR through `tools/adr.py`, and `changes/95-interactive-session-owns-gpu.md`
- Modify: `local_model_router/service/AGENTS.md` (the `hermes_model_watcher.py` bullet), `docs/dev-debt.md`

**Interfaces:**
- Consumes: the rule and source list from Task 1.
- Produces: nothing used by code.

- [ ] **Step 1: Create the ADR**

Run: `python tools/adr.py new --title "Let interactive Hermes sessions choose the GPU model before background sessions" --amends 15`
Decision sentence: "We will let the newest recent interactive Hermes session choose the GPU model, and let `cron`, `kanban` and `subagent` sessions choose only when no interactive session is eligible."
Rejected: a time hold, because it delays a deliberate model change by at least 300 seconds. Negative consequence: a background job may run on a model it did not ask for while a chat is active.

- [ ] **Step 2: Update the service contract and add a `### Fixed` change fragment** stating the same rule.

- [ ] **Step 3: Add the next free debt entry, the live check**

1. Select `uncensored` in a WhatsApp test chat, then start a harmless scheduled job that asks for `local`. Pass: `load_generation` in the Hermes GPU status does not change while the job runs, and the chat gets a reply.
2. Leave the chat quiet for over 15 minutes and start the job again. Pass: `local` loads once.

- [ ] **Step 4: Verify**

Run: `python -m pytest tests/ -q`, `python tools/adr.py lint --base origin/main`, `python -m py_compile local_model_router/service/hermes_model_watcher.py`
Expected: all succeed.

- [ ] **Step 5: Commit** with message `docs: record interactive-first GPU model selection`

Publishing, merging and restarting the live router each need the owner's approval. A restart unloads the model, so do it with no active work, then run the live check. **Rollback:** revert the Task 1 commit and restart; there is no data or configuration to migrate.
