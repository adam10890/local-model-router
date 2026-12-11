# Capacity work plan

Follow-up to [ADR-0025](adr/0025-live-capacity-admission.md). One small PR per
step, in this order. A step starts after the previous one is merged.

| Step | Problem | Change | Done when |
|---|---|---|---|
| 1. Token estimate (done, #64) | Requests are booked too small, so too many can run together | Book the forwarded output limit, tool definitions, and Hebrew at its real size | Estimate tests pass; CI green |
| 2. Measure speed, do not enforce (this PR) | ADR-0025 speed checks have no data | Read `timings` from llama-server replies, keep rates **per slot**, show them in `GET /fleet/capacity` | Rates for 1, 2 and 3 parallel requests are visible on the live router after a normal day |
| 3. Enforce speed | Parallel requests can slow each other | Set class floors from the step 2 data, then let the checks apply | Adam approves the floors; a slow case waits and a normal one does not |
| 4. Sleeping model | A sleeping server refuses requests, and only a request wakes it | Treat sleeping as idle: admit, and let the request wake it | A real llama-server with `--sleep-idle-seconds` wakes and answers through the router |

## Constraints found while planning

- Step 2 must not enforce by accident. `can_admit_parallel` applies the floors
  as soon as a rate exists, and the rates are shared by all slots today. One CPU
  sample (about 11 tok/s) would block the GPU model, whose floor is 20.
- Streaming replies carry `timings` only in the last event, so the passive SSE
  reader has to pick it up without keeping content.
- Cached prompt tokens must not count as prefill work.
- Step 4 is off by default (`sleep_idle_seconds`), so it is last.

## Open decision, not part of these steps

While a Pi fanout is active, one request may not exceed `(P - M) / N_eff`
(ADR-0026). With 3 workers on a 131,072-token window that is about 41,500
tokens. The median Hermes request on the live router was about 65,500 tokens, so
Hermes chat is refused while Pi works. Keeping a place for Hermes needs a change
to ADR-0026.
