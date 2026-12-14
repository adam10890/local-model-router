# 0030. Run admission speed gates in shadow first

Date: 2026-12-13

## Status

Proposed
Amends [0025. Live capacity admission replaces the fixed local cap](0025-live-capacity-admission.md)

## Context

ADR-0025 gives `can_admit_parallel` a decode-speed floor and a time-to-first-token ceiling per priority class (`capacity.py:50`, `capacity.py:540-550`), and a CPU overflow lane that needs a GPU time estimate (`capacity.py:574-607`). In production none of the three can act.

`CapacityMonitor.observe_timings` writes measured speed into `self.speed`, a per-slot table (`capacity.py:738-746`). `view_for` reads `self.decode` and `self.prefill` (`capacity.py:817-818`). Only tests call `observe_decode` and `observe_prefill`. The code comment at `capacity.py:672` says the per-slot table is "not in view_for yet, so admission ignores it". A check on a monitor that had recorded five replies gave `view.decode_tok_s == {}`. With no measured rate the floor and ceiling pass by design (an unmeasured rate is not evidence), and `_estimate_gpu_s` returns `None`, which makes `_cpu_allowed` false. In 14 days of local traffic every request used the `local` lane and none used `cpu_overflow`.

Priority classes are also unused. All 9,470 completed requests in that window were `normal`, from Hermes, Pi, Agent Zero and other clients. Hermes and Pi workers therefore share one class, and ADR-0028 decides who holds the GPU without saying who is served first inside it.

If the gates were switched on blindly they could refuse work. `prompt_uncached` is the whole prompt (`routes_openai.py:158`), not the part llama.cpp has not cached. Hermes prompts average tens of thousands of tokens, mostly cached, so the TTFT check would see a long prefill that never happens.

## Decision

We will make the gates measurable before they decide anything.

1. Feed the per-slot speed in `self.speed` into `view_for`, keyed by the request's slot, and delete the unused global `self.decode` and `self.prefill` series if nothing else reads them.
2. Compute `decode_floor`, `ttft` and the CPU overflow estimate on every admission, record the result as `shadow:decode_floor`, `shadow:ttft`, `shadow:cpu_overflow` reason codes and counters, and do not refuse or wait because of them.
3. Take the uncached prompt length from llama.cpp's `cache_n` for the same prefix when it is known, and say when it is a guess.
4. After a week of shadow data, review each gate per priority class and enforce one gate at a time. Enforcement of a gate is its own PR with the shadow numbers in the description.
5. Declare a default admission priority per harness profile instead of relying on the client header: Hermes `high`, Pi workers `normal`, Scribe `low`. Queue order already uses the class (`fleet_manager.py:734`), so this takes effect at once and does not depend on the gates.

Rejected: enabling the gates now, because the TTFT check would misjudge cached prompts and the 120 second wait ends in HTTP 429 (`capacity.py:40`, `capacity.py:892`). Rejected: a fixed number of Pi workers, because Adam's rule is a capacity equation and not a cap. Rejected: leaving the gates as they are, because dead checks look like protection.

## Consequences

Positive: the first real answer to "does a fanout slow Hermes?" becomes a counter. A Hermes turn can be served before waiting Pi work. The CPU overflow lane becomes reachable.

Negative: shadow mode adds counters and reason codes to every admission. Marking Hermes `high` raises the speed floor it imposes on others once the gate is enforced, which can make Pi work wait longer. The 40 tok/s floor was set for the GPU and must be checked against the CPU slot Hermes uses during a fanout (ADR-0028).

Neutral / follow-up: confirm with a hermetic test that `view_for` exposes measured speed, which `tests/test_router_hardening_gaps.py` holds as a strict expected failure until step 1 lands. Review trigger: shadow data shows a gate would have refused more than about 1 percent of requests.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-13 | agent | Initial proposal |
