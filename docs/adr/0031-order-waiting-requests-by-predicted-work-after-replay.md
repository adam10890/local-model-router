# 0031. Order waiting requests by predicted work only after a replay shows a gain

Date: 2026-12-13

## Status

Proposed
Amends [0025. Live capacity admission replaces the fixed local cap](0025-live-capacity-admission.md)

## Context

Waiting requests are ordered by priority class and then arrival (`fleet_manager.py:734`). The GPU slot runs three llama-server slots (`-np 3`, `--kv-unified`), so a request queues only when three are already in flight or when the KV pool has no room (`capacity.py:887-903`). The second wait, for KV room, is not ordered at all: every waiter wakes on the same event and the first to run takes the room.

A Moltbook post (untrusted) reports 70 to 76 percent lower median latency for short requests from predictive shortest-job-first ordering in a proxy. Its setup is serial dispatch with 100 concurrent requests on an RTX 4090. Imperium's setup differs: three parallel slots with continuous batching, and few concurrent requests. The post's numbers were not reproduced and are not used here.

Imperium's own request log for 14 days (9,470 completed local requests) shows how much room there is:

- 4.5 percent of requests waited at all, 3.1 percent more than 1 second, 1.3 percent more than 5 seconds, 0.5 percent more than 30 seconds, and 6 more than 2 minutes.
- The queue never held more than 5 requests and never ran more than 3.
- 31 percent of requests produced 100 tokens or fewer. 17 percent produced 1,000 or more and held 73 percent of the busy time.
- The average prompt was about 48,000 tokens against about 840 generated, so cost is dominated by prefill, not by output length.

The distribution is heavy-tailed, which is where short-first ordering helps. It is also rare, and it is not known how many of the long waits were queue order and how many were KV room or a GPU swap.

## Decision

We will measure first and order second.

1. Replay the request log offline (`created_at`, `queued_ms`, `duration_ms`, `prompt_tokens`, `completion_tokens`, `priority`) through a FIFO and a predicted-work simulator, with three servers, and report p50 and p95 wait for short and long requests.
2. Only if the replay shows the gain stated below, add an opt-in order inside one priority class: sort waiters by `predicted_work_s / (1 + waited_s / tau)`. Waiting time lowers the key continuously, so no request starves and there is no hard cap or timeout.
3. `predicted_work_s` is the uncached prefill over the measured prefill rate plus expected output over the measured decode rate. Expected output is the smaller of the client's `max_tokens` and a running average of completion tokens for that client. No trained model.
4. Order the KV-room wait the same way, one waiter woken at a time, because that wait is unordered today.

Go threshold, proposed: p95 wait for requests of 100 tokens or fewer falls by at least 30 percent in the replay, and no request waits more than 25 percent longer than under FIFO. If not, record this idea under Declined in `docs/future-improvements.md` with the numbers.

Rejected: a sidecar with a trained length classifier, because there is no log of long outputs to train on and it adds a runtime to operate. Rejected: ordering by output length alone, because prefill dominates here. Rejected: preempting running work, because ADR-0025 and `FleetQueue` do not preempt.

## Consequences

Positive: if the replay says no, nothing ships and the proposal is closed with evidence. If it says yes, short Hermes turns stop waiting behind long jobs without a new cap.

Negative: ordering adds a predictor that can be wrong, and a wrong prediction delays a long job. Waiters that sort by a changing key need a stable tie-break. The replay cannot see requests that were refused before they queued.

Neutral / follow-up: ADR-0030 should land first, because the predictor needs per-slot speed in `view_for`. Review trigger: a second GPU, or more than three slots in flight on a typical day.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-13 | agent | Initial proposal |
