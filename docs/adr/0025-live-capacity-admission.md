# 0025. Live capacity admission replaces the fixed local cap

Date: 2026-12-10

## Status

Proposed

## Context

Local admission used one process-wide concurrency ceiling read from the environment at startup. That number was not the llama-server slot count, the KV pool, or a measured decode rate, so a free slot could sit idle while a second request waited, and a full KV pool could still accept work. ADR-0015 keeps a single GPU GGUF and swaps by replacing that process. ADR-0006 prefers a correct answer over a faster weak one. ADR-0017 keeps Imperium on inference routing and admission: it does not store tasks or agent execution state. `GOALS.md` G3 requires an explicit reason for every capacity choice.

The choice is reversible until callers depend on `GET /fleet/capacity`. Putting the ceiling back in the environment would be a new decision.

## Decision

We will admit local work from the live llama-server reading, and we will delete `A0_FLEET_MAX_ACTIVE`.

A background poller, off the request path, reads `/props` (`total_slots`, `n_ctx`, `model_path`, `is_sleeping`) and `/slots` (active and decoding counts). It also runs the existing `query_gpus` check for VRAM inconsistency and sleep-residual alarms. Timeouts, unreachable servers, and malformed bodies are recorded and do not block a request. Until the first successful probe, a slot queue does not invent a ceiling.

`can_admit_parallel` admits another request on the loaded GPU model only when all of these hold:

1. Active count `k` is below live `total_slots` `S`, and the model is not sleeping.
2. Unified KV budget `P - U - M` covers `prompt_uncached + out_est`, with `M = max(5% * P, 4096)`. `P` is `n_ctx` from `/props`. `U` is the sum of tokens booked for requests admitted to that slot. `prompt_uncached` counts message text, tool definitions, and tool calls, at 3 characters per token for ASCII and 2 for other scripts. `out_est` is the client's limit, or else the default limit the router forwards, or 2048 when there is none. An estimate the client did not ask for is cut to the request's own context share, so it cannot cause a refusal by itself.
3. Decode rate `r(k+1)` is at least the incoming class floor and at least the floor of every running request.
4. `TTFT = prompt_uncached / pp(k+1)` is within the class SLA.

Class defaults: `high` is 40 tok/s and 4s TTFT, `normal` is 20 tok/s and 10s TTFT, `low` has no floor. A rate that has not been measured does not fail checks 3 or 4. Rates are measured per slot from llama-server `timings` and shown in `GET /fleet/capacity`, but checks 3 and 4 do not use them until the floors are set from that data.

Checks 2, 3 and 4 protect running work, so they apply only when `k > 0` or `U > 0`. On an idle slot waiting changes none of them, and refusing there would refuse forever: the packaged 4096-token window equals `M`, and an unmeasured rate stays unmeasured. A prompt that does not fit gets llama-server's own error. The ADR-0026 fanout share still applies to an idle slot. `k` is the larger of the last `/slots` count and the router's own open holds on that slot, and releasing a hold lowers the polled count until the next probe. A slot counts as active from `is_processing`, never from `id_task`, which an idle llama-server slot keeps from its last task.

A request that fails these checks next to running work waits on its slot instead of being refused. Every finished request and every probe makes the waiting requests check again, and a finished request also triggers a new probe of the server 0.25 seconds later, so the 15 second timer is only a fallback. The last check and the token booking happen in one step. After 120 seconds the request gets HTTP 429 `capacity:wait`. A request is still refused at once when a finished request would not help: the model is sleeping, the request needs another GPU profile, or it is over its ADR-0026 fanout share. ADR-0021 keeps GPU swap waiting opt-in because a swap can stall or fail; here the wait ends when running work ends.

`choose_lane` is pure and sees only compute facts (token counts, class, role, pin, capabilities, timing). It does not read or write task or agent state.

- `scribe` stays on `local:scribe`.
- Parallel (`capacity:parallel`) when the loaded model can admit the request.
- CPU overflow (`capacity:cpu_overflow`) only when parallel fails, the harness is not pinned, the role is not chat (ADR-0006), and the request is `priority=low` or `role=utility`. The CPU lane must fit in `0.7 * n_ctx_cpu`, must support requested tools and JSON mode, must not be asked for vision, and must satisfy `T_cpu + margin < T_gpu`.
- GPU swap (`capacity:swap`) only when a different GPU profile is required (ADR-0015). It requires `T_swap_ewma + T_drain + T_run_new < T_wait_cur + T_run_alt` and obeys `T_hold = max(5 * T_swap_ewma, 300s)`. A pinned harness never moves to CPU. The existing watcher still performs the process replacement.

Per-slot queues replace the single local ceiling. `GET /fleet/capacity` publishes the snapshot and the reason counts.

Rejected: keeping the environment cap as a fallback when `/props` is down, because an arbitrary ceiling would again hide the live server. Rejected: storing the decision on a task or agent record, because ADR-0017 keeps that state with the executor.

## Consequences

Positive: a slot can run as many requests as the live server and the KV, rate, and TTFT checks allow. Every divert is a named reason. Scribe and pinned harnesses keep their guarantees.

Negative: until the first successful probe the slot queue has no concurrency ceiling, so a burst can over-admit for that window. A waiting request keeps its client connection and its place among the live slots for up to 120 seconds, and smaller requests can pass it. Until rates are measured, parallel requests can slow each other below their class floor and the router does not prevent it. A swap decision refuses the loaded model with `503` and does not itself replace the process. Interactive chat stays on the GPU model even when a CPU lane would be faster.

Neutral / follow-up: confirm with `tests/test_capacity_admission.py` and `python tools/adr.py lint`. Review trigger: a second GPU slot that needs its own KV pool, or a measured floor that should replace the class defaults.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-10 | agent | Initial proposal |
| 0.2 | 2026-12-11 | agent | Idle slots skip checks 2-4; `k` and `U` are per slot; the census ignores `id_task` |
| 0.3 | 2026-12-11 | Adam, agent | An unmeasured rate no longer refuses parallel work |
| 0.4 | 2026-12-11 | Adam, agent | Requests wait up to 120s for room; a finished request triggers a probe |
| 0.5 | 2026-12-11 | Adam, agent | Book the forwarded output limit, tool definitions, and non-Latin text |
| 0.6 | 2026-12-11 | Adam, agent | Measure reply speed per slot; checks 3 and 4 still ignore it |
