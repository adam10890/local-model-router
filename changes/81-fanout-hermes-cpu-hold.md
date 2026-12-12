# Hermes leaves the GPU while a Pi fanout holds reservations

Package version `0.24.0`.

## Added

- An active Pi capacity reservation is a `pi_fanout` trigger hold. Hermes
  (`hermes/default`) moves to `utility_cpu` for the hold and returns to the
  GPU slot only after the reservation count has stayed at zero for `T_cool`.
- `N_eff` counts Pi members only once that shift has landed. If Hermes is
  still on the GPU, `N_eff` counts one extra seat. Solo Hermes, with no
  reservations, still receives `P - M`.
- In-flight Hermes replies finish on the slot they already selected. A prompt
  that does not fit the CPU window is rejected with `cpu_context_exceeded`.
  A completion limit that does not fit is capped. The prompt is not trimmed.
- `GET /fleet/capacity` `context_budget.fanout_shifts_hermes` and
  `GET /fleet/triggers` report the live shift.
- Proposed ADR-0028.
