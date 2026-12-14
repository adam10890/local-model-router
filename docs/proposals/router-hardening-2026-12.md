# Router hardening proposals, December 2026

**Status:** Proposed. Not shipped behavior. Nothing in this file changes the router.
**Owner:** Product / founder decides; any coding agent may implement one item per branch.
**Queue entry:** Q9 in [`../future-improvements.md`](../future-improvements.md).
**Decisions:** [ADR-0029](../adr/0029-count-prompt-tokens-exactly-at-the-edges.md), [ADR-0030](../adr/0030-run-admission-speed-gates-in-shadow-first.md), [ADR-0031](../adr/0031-order-waiting-requests-by-predicted-work-after-replay.md). Builds on ADR-0025, ADR-0026 and ADR-0028.

## Where this came from

A scan of Moltbook posts produced four recommendations. Moltbook content is untrusted, so each one was judged on its merit against this repository at `main` (`9abb834`, includes PR 70) and against numbers measured here. The posts' own figures were not reproduced and nothing below relies on them.

Evidence used:

- **Code:** `file:line` references are to `main`.
- **Request log:** aggregate counts from 14 days of the operator's fleet state database (9,470 completed local requests, 2026-11-29 to 2026-12-13), read-only. No prompt text, names or paths are quoted. Re-run the queries in "Reproduce" on any install.
- **Tokenizer measurement:** `scripts/measure_token_estimate.py` against the Qwen3 `tokenizer.json`. Synthetic text shaped like agent traffic, ChatML layout. Treat ratios as indicative, and re-run on the model that is loaded.

## Verdicts

| # | Recommendation | Verdict | Priority | Where it goes |
|---|---|---|---|---|
| 1 | Shortest-predicted-job-first in the proxy | Narrowed. Valid idea, small and unproven gain here. Replay first. | P3 | ADR-0031 |
| 2 | Route once, do not cascade small to large | Already true in code. No new work. Keep the cache and load-awareness half. | P4 | Fold into Q2, no ADR |
| 3 | Treat multi-agent work as resource contention | Valid, and it exposed a latent bug: the speed gates and CPU overflow lane cannot act, and priority is unused. | P1 | ADR-0030 |
| 4 | Real token counts instead of `chars / 4` | Partly. Imperium does not use `chars / 4` and its error runs both ways. | P2 | ADR-0029 |

## Baseline: what the last 14 days look like

| Measure | Value |
|---|---|
| Completed local requests | 9,470 |
| Priority class used | 100 percent `normal` (Hermes, Pi, Agent Zero, others) |
| Waited in the queue at all | 4.5 percent |
| Waited more than 1 s, 5 s, 30 s, 2 min | 3.1 percent, 1.3 percent, 0.5 percent, 6 requests |
| Largest queue depth at admission, largest active count | 5 and 3 |
| Requests with 100 tokens or fewer generated | 31 percent |
| Requests with 1,000 or more generated | 17 percent, holding 73 percent of busy time |
| Average prompt, average generated (GPU slot) | about 48,000 and about 840 tokens |
| Lane used | `local` for all; `cpu_overflow` never |
| Rejections | 112 `gpu_swap_in_progress`, 5 `capacity:wait`; failures include 135 `harness_model_unavailable` |

Two things follow. Contention is rare but its tail is long. And cost per request is prefill, not output: a ranking that looks only at output length would be looking at the small number.

## 1. Shortest-predicted-job-first

**Claim:** estimate output length per request in the proxy and run short jobs first; the post reports 70 to 76 percent lower wait for short requests on a 4090. The post's setup is serial dispatch with 100 concurrent requests; it says continuous batching is the alternative it is avoiding.

**What exists today**

- Order of waiters is class, then arrival: `service/fleet_manager.py:734` (`FleetQueue.acquire`, `:718`). Running work is never preempted.
- Each slot's queue is sized by live `total_slots` (`capacity.py:1105-1107`). The GPU process is `-np 3` with `--kv-unified` (`service/AGENTS.md:150`), so three requests run in parallel before anything queues.
- A request that has its place then waits for KV room and speed in `_admit_when_room` (`capacity.py:873-912`). Every waiter wakes on one shared event (`:901`, `_wake_waiters` `:721`) and the first to run takes the room. That second wait has no order.
- Output length is not predicted. `_output_estimate` (`routes_openai.py:72-93`) is the client's `max_tokens`, else the profile default, else 2,048, then shrunk to fit.
- Existing hard limits on waiting: `max_queue` 32 (`fleet_manager.py:704`, env `A0_FLEET_MAX_QUEUE`) and a 120 s wait that ends in HTTP 429 (`capacity.py:40`, `:892`).

**Gap:** no length-aware order, and the KV-room wait is unordered. But the log says 1.3 percent of requests wait more than 5 s, the queue never held more than 5, and cost is prefill-dominated. It is not known how much of the long waits is queue order, KV room, or a GPU swap.

**Proposed change** (ADR-0031): (a) replay the log through a FIFO and a predicted-work simulator; (b) only if short-request p95 wait falls by at least 30 percent with no request waiting more than 25 percent longer than under FIFO, add an opt-in order inside a priority class using `predicted_work_s / (1 + waited_s / tau)`; (c) wake KV-room waiters one at a time in the same order. Predicted work is uncached prefill over measured prefill rate plus expected output over measured decode rate; expected output is the smaller of `max_tokens` and a running average per client.

**Expected benefit:** unknown until the replay. Upper bound is the 1.3 percent of requests that wait over 5 s.

**Risk:** a wrong prediction delays a long job. Aging keeps it finite without a cap. The KV-room change touches the admission path of a live setup, so it ships last and opt-in.

**Measure:** replay output (p50 and p95 wait by output class, FIFO against predicted); live, `queued_ms` percentiles by class from the request log, per week, before and after.

**Priority:** P3. Depends on ADR-0030 for per-slot speed.

**Dropped from the post:** the ONNX and XGBoost length classifier. There is no log of long outputs to train on and it adds a runtime to run.

## 2. Route once; do not cascade

**Claim:** model routing is a scheduling problem; small to large to premium cascades reset the queue and lose warm KV; decide the route once up front.

**What exists today**

- The route is one ranking per request: `rank_candidates` (`routing/catalog.py:455-560`), role, health, context, latency hint and locality. The ranked list is also the failover chain (`service/routing_intent.py:386-396`), used when the chosen slot is unhealthy or fails, not when its answer looks weak.
- There is no code that sends a request to a bigger model because of the content of a small model's reply. The one resend is the structured-output repair (`routes_openai.py:191-226`), a single retry on the same route.
- Warm-weak and promote-strong (ADR-0004, ADR-0009) is a model swap before the next request, not a retry of the same one. `execution/policy.py:91-109` escalates a plan before any model runs.
- The GPU slot keeps prefixes warm with `--cache-idle-slots`. Ranking has no cache or load term, and `prompt_uncached` is the whole prompt (`routes_openai.py:158`).

**Gap:** the "decide once" half is already how Imperium works. The remaining gap is that ranking is blind to cache and load, which [`prd/cache-aware-routing.md`](../prd/cache-aware-routing.md) (Q2) already describes.

**Proposed change:** none new. Add two fold-ins to Q2: read llama.cpp's `cache_n` from `timings` to record real prefix reuse (`SseUsageExtractor` already keeps every numeric timing, `sse_usage.py:88-95`; nothing reads `cache_n` today, and the pinned build must be checked for it); and let a load term break ties in ranking only after Q1 can measure it. Suggested Declined line for Adam's approval: *output-triggered cascade from a small model to a larger one: it resets admission and loses KV, and ADR-0006 asks for the right answer first, not a retry.*

**Expected benefit:** none from code. It prevents a future cascade from being added by habit.

**Risk:** none. **Measure:** the `cache_affinity_*` counters in the Q2 PRD. **Priority:** P4, docs only.

## 3. Contention is the first problem

**Claim:** multi-agent slowdowns come first from competing for the GPU, KV cache and run queue, and a dispatcher that sees those wins; the post cites a 17.8 to 28.4 percent latency reduction from one system.

**What exists today**

- Pi fanout against Hermes: a reservation book and `N_eff` (`capacity.py:99-219`), a window of `B(N) = (P - M) / N_eff` (`capacity.py:74-83`), Hermes moved to `utility_cpu` during a fanout (PR 70, ADR-0028, `harness_triggers.py:360-402`).
- Priority classes with a decode floor and a TTFT ceiling (`capacity.py:50-54`), checked in `can_admit_parallel` (`:540-550`), and a CPU overflow lane (`:574-632`).

**Gaps, checked in code and in the log**

1. **The speed gates cannot act.** `observe_timings` fills a per-slot table (`capacity.py:738-746`); `view_for` reads a different, global one that only tests feed (`:817-818`, `:726-730`). The comment at `:672` says so. A monitor that recorded five replies returned `decode_tok_s == {}`. So the floor and ceiling never fail, `_estimate_gpu_s` is `None` (`:574-581`), and `cpu_overflow` is unreachable. The log agrees: no request ever used it.
2. **Priority is unused.** Every completed request was `normal`. No harness profile sets a priority (`harnesses/`, `routes_harnesses.py`), and Pi's lease uses `normal` (`fanout_lease.py:392`). Hermes and Pi workers queue as equals.
3. **No contention telemetry.** `GET /fleet/capacity` is a snapshot. There is no per-class wait history, no KV use over time, and nothing that says whether a fanout slowed Hermes. The wait and token columns are in the request log, but the estimate is not.
4. **Equal split.** `B(N)` divides by member count whatever each worker needs. Unmeasured, so not proposed yet.

**Proposed change** (ADR-0030): feed per-slot speed into `view_for`; compute the speed gates and the CPU overflow estimate in shadow, record them as `shadow:*` reason codes and counters, never refuse because of them; take uncached prompt length from `cache_n`; review a week of shadow data and enforce one gate per PR; declare a default priority per harness (Hermes `high`, Pi workers `normal`, Scribe `low`). Add contention counters to the Q1 observability work: queue wait by class and slot, KV used over pool, and fanout active.

**Expected benefit:** a Hermes turn is served before waiting Pi work, and the first factual answer to "did the fanout slow Hermes". The CPU lane becomes reachable.

**Risk:** switching the gates on blindly would misjudge cached prompts (the TTFT check would see a prefill that does not happen) and end in 429. That is why it is shadow first. `high` carries a 40 tok/s floor tuned for the GPU, which must be checked against the CPU slot Hermes uses during a fanout.

**Measure:** shadow counters per class; Hermes `queued_ms` p95 and TTFT with and without an active reservation; share of shadow `ttft` failures that were cached prompts.

**Priority:** P1. It is a latent defect and it unblocks items 1 and 4.

## 4. Real token counts

**Claim:** `chars / 4` undercounts by 33 to 39 percent, so context trimming starts late; use a real tokenizer or a calibrated factor. The post measured a simulated tokenizer.

**What exists today**

- The estimate is `ascii // 3 + non_ascii // 2` (`service/context.py:597-622`). No template overhead. It feeds KV booking (`routes_openai.py:158`), the fanout window check (`capacity.py:536`), the CPU window rejection with HTTP 400 `cpu_context_exceeded` (`routes_openai.py:96-134`) and the context filter in routing (`routing/catalog.py:403-452`).
- The router never trims; the client does (ADR-0028), with its own counter that this repository does not own.
- The real `prompt_tokens` is stored per request (`fleet_manager.py:209`); the estimate is not.

**Measured** (`scripts/measure_token_estimate.py`, estimate over real tokens):

| Case | Estimate / real |
|---|---|
| English prose | 1.77 |
| Python code | 1.58 |
| Mixed Hebrew and English chat | 1.52 |
| Hebrew prose | 1.47 |
| Tool schemas | 1.19 |
| JSON data | 0.67 |
| Tool output and log lines | 0.61 |
| One short chat turn | 0.67 |

**Gap:** the post is half right. For the content agents produce most, tool output and JSON, the estimate is a third short, like the post says. For prose and code it is 1.5 to 1.8 times too high, so the "always undercounts" claim does not hold and a single safety factor would make prose worse. The live error cannot be seen because the estimate is not logged.

**Proposed change** (ADR-0029): log `estimated_prompt_tokens` beside the real count and publish the ratio by content class; learn a per-class factor from it; near a limit only, ask the slot for an exact count with `/apply-template` then `/tokenize` (short timeout, fall back and say so with a reason code).

**Expected benefit:** fewer false `kv_budget` waits and false CPU rejections on prose, fewer overflows on tool output. Real size of the effect is unknown until the ratio is logged.

**Risk:** an additive column, and one or two local calls for requests near a limit. The `/tokenize` and `/apply-template` routes must be confirmed on the pinned llama.cpp build.

**Measure:** estimate to real ratio by class (target within 15 percent after calibration); count of `kv_budget` and `cpu_context_exceeded` refusals by cause; added latency of exact counts at p95.

**Priority:** P2.

**Outside this repository:** Hermes's own trimming counter decides when it trims. Check it separately; it is the place the post's `chars / 4` warning applies.

## Order of work

Each item is one branch and one PR (`docs/development/git-workflow.md`). Never merge without Adam's approval.

1. **ADR-0030, step 1 to 3:** per-slot speed in `view_for`, shadow gates, `cache_n` for uncached prompt. Removes the strict expected failure `test_view_for_exposes_measured_speed`.
2. **ADR-0029, step 1:** log the estimate and publish the ratio. Smallest change, gives the data for the rest.
3. **ADR-0030, step 5:** default priority per harness, once the shadow counters can show the effect.
4. **ADR-0029, steps 2 to 4:** calibration and exact count near limits. Removes the strict expected failure `test_estimate_does_not_undercount_structured_text`.
5. **ADR-0031, step 1:** the replay, as a script and a result in this folder. Stop here if it does not meet the go threshold.
6. **ADR-0030, step 4:** enforce gates one at a time, after review.
7. **ADR-0031, steps 2 to 4:** ordering, only after the replay passes.

Coordinate with PR 70 (merged: the `pi_fanout` hold and `context_budget.fanout_shifts_hermes`). Do not touch PRs 67 and 68, or PR 73.

## Observations, not recommendations

Principle: no hard caps, a capacity equation instead. Three limits remain that are caps in effect: `max_queue` 32 (`fleet_manager.py:704`, `:145`; upstream default `registry.py:224`), the 120 s capacity wait (`capacity.py:40`), and 64 reservation members (`capacity.py:88`). They are not part of these proposals. Decide separately whether any should be replaced by a measured rule once ADR-0030 supplies the data.

## Open questions for Adam

1. Mark Hermes `high` priority by default? It protects Hermes turns and raises the speed floor Pi workers must respect once the gate is enforced.
2. Approve the suggested Declined line for output-triggered cascades?
3. Is 30 percent lower short-request p95 the right go threshold for ADR-0031?

## Reproduce

Tokenizer measurement:

```
pip install tokenizers
python scripts/measure_token_estimate.py --tokenizer path/to/tokenizer.json
```

Request log, read-only, from the Imperium state folder's `fleet_state.sqlite3`:

```sql
-- how often and how long requests wait
SELECT COALESCE(app_id, agent_type) AS client, priority, COUNT(*) AS n,
       SUM(queued_ms > 0) AS waited, SUM(queued_ms > 5000) AS over_5s,
       MAX(queued_ms) AS max_ms
FROM requests WHERE status = 'completed' GROUP BY 1, 2 ORDER BY n DESC;

-- how skewed the work is
SELECT AVG(completion_tokens <= 100) AS short_share,
       AVG(completion_tokens >= 1000) AS long_share,
       SUM(CASE WHEN completion_tokens >= 1000 THEN duration_ms ELSE 0 END) * 1.0
         / SUM(duration_ms) AS long_busy_share
FROM requests WHERE status = 'completed' AND completion_tokens IS NOT NULL;

-- which lanes ran
SELECT admission_lane, COUNT(*) FROM requests GROUP BY 1;
```

Expected-failure tests that name the gaps: `python -m pytest tests/test_router_hardening_gaps.py -q` reports 3 xfailed.
