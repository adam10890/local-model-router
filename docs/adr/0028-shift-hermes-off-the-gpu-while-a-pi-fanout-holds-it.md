# 0028. Shift Hermes off the GPU while a Pi fanout holds it

Date: 2026-12-12

## Status

Proposed
Amends [0024. Deterministic harness triggers for GPU and CPU standby](0024-deterministic-harness-triggers-for-gpu-and-cpu-standby.md)
Amends [0026. Dynamic context budget for solo Hermes and Pi fanout](0026-dynamic-context-fanout.md)

## Context

ADR-0024 already moves `hermes/default` to `utility_cpu` with an in-memory trigger hold, and ADR-0026 sizes the GPU window as `B(N) = (P - M) / N_eff`. A Pi fanout reservation did not create a hold. Hermes stayed on `slot_chat` and shared that GPU pool with the Pi workers, who also use `slot_chat`. `N_eff` counted reservation members and did not count Hermes, so the split was oversubscribed by one GPU consumer.

Hermes talks to `/harnesses/hermes/v1` with model id `local` (`local_model_router/harnesses/setup.py`). Each new request re-reads the in-memory pin. `hermes_sync` restarts Hermes only when a restart command is configured and the published GPU pool size changes. It does not move the pin, and it is off unless that command is set.

The Agent Zero hold, fleet mode, harness, and tests are still wired, so this change does not delete them. Gaming and Studio holds stay. The pin move is reversible by setting `triggers.enabled` to false. Lease and job files stay on the executor (ADR-0017). A stale or crashed fanout lease releases the reservation through the existing DELETE or TTL path (ADR-0027).

## Decision

We will treat an active Pi fanout reservation as a `pi_fanout` hold on `HarnessTriggerController`. While that hold has moved Hermes to `utility_cpu`, `N_eff` counts Pi members only. If the CPU slot is unavailable and Hermes remains on the GPU, `N_eff` is the Pi count plus one.

The hold is taken on the first live member. It stays for `T_cool` after the count returns to zero, the same cooldown ADR-0026 uses for a shrinking split, so a reserve that follows a release inside that window does not flap the pin. Zero reservations still publish solo `B(1) = P - M` immediately. The GPU model is not reloaded. The swap anti-thrash hold `T_hold` stays on GGUF replacement only.

An in-flight Hermes request finishes on the slot it already selected. The next request uses the new pin. A prompt that does not fit the CPU window is rejected with `cpu_context_exceeded`. A completion limit that does not fit the remaining window is capped. The prompt is not trimmed. `GET /harnesses/hermes/v1/models` publishes that CPU window while the pin is `utility_cpu`. `context_budget.fanout_shifts_hermes` is true only when the pin is actually that slot.

Rejected: counting Hermes inside `N_eff` after it has left the GPU, because that shrinks the Pi split for a model that is not on the pool.
Rejected: restoring the pin on the same call that drops the last member, because the next reserve would flap.
Rejected: applying `T_hold` (at least 300 seconds) to this pin, because the pin does not reload a GGUF.
Rejected: trimming the prompt, because that drops the user's words.
Rejected: editing Hermes config or restarting Hermes, because the harness path already follows the pin.

## Consequences

Positive: during a fanout the Pi workers have the GPU slots, and Hermes stays on the warm CPU model. After the last reservation and `T_cool`, solo Hermes has the full `P - M` on the GPU again. A reply that already started is not dropped.

Negative: for `T_cool` after the last reservation, Hermes is still on the smaller CPU model even though the published GPU budget is already `P - M`. A prompt larger than the CPU window is refused. If `utility_cpu` is down, Hermes stays on the GPU and every Pi share is smaller by that extra seat.

Neutral / follow-up: confirm with `tests/test_fanout_hermes_shift.py`, `tests/test_dynamic_context.py`, and `python tools/adr.py lint`. The Now view can read `context_budget.fanout_shifts_hermes` instead of a hardcoded false. Review trigger: a second GPU pool that must not share this hold.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-12 | agent | Initial proposal |
