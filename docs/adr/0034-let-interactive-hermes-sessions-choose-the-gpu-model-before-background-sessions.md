# 0034. Let interactive Hermes sessions choose the GPU model before background sessions

Date: 2026-12-18

## Status

Accepted 2026-12-19 (v1.0)
Amends [0015. Hermes session chooses the single GPU GGUF](0015-hermes-gpu-session-swap.md)

## Context

ADR 0015 lets the newest recent Hermes session choose the single GPU model. It does not distinguish a person's chat from a scheduled job, although the Hermes session row records a `source`.

On 2026-12-16 one WhatsApp chat on `uncensored` overlapped two `cron` sessions on `local`. Each new message made its own session the newest. Between 14:10 and 15:20 UTC completed requests alternated between the two models 12 times, 391 requests were rejected with `gpu_swap_in_progress` (client retries included), and 198 completed. Replaying those message timestamps gives 58 changes of the desired model under the recency rule and none when interactive sessions rank first.

A chat on the same model as the jobs is unaffected. The change is a ranking rule with no stored state, so it is reversible by reverting the code.

## Decision

We will let the newest recent interactive Hermes session choose the GPU model, and let `cron`, `kanban` and `subagent` sessions choose only when no interactive session is eligible.

The activity window, the eligibility rules, the explicit profile override and the swap procedure of ADR 0015 stay as they are. A missing or unknown `source` counts as interactive.

Rejected: a minimum hold between swaps, because it delays a deliberate model change by at least 300 seconds and only slows the alternation.
Rejected: refusing background requests while a chat holds another model, because the router cannot identify the calling session and Hermes stops after three retries.

## Consequences

Positive: a scheduled or background job no longer replaces the model during an active chat, and a deliberate model change in a chat still takes effect at once.

Negative: while a chat is active, a background job runs on the loaded model even if it asked for another one. A job that asked for `local` can run on `uncensored`, where the connection's `uncensored_tool_allowlist` may leave it fewer tools.

Neutral / follow-up: two sessions that both count as interactive can still alternate on different models. That includes unattended `oneshot`, `tool` and `a2a` runs. Confirm with `tests/test_hermes_model_watcher.py` and the live check D7 in `docs/dev-debt.md`. Review trigger: an observed alternation between two interactive sessions, or a background job that must not run on the chat's model.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-18 | agent | Initial proposal |
| 1.0 | 2026-12-19 | agent | Accepted |
