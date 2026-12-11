# Dynamic context budget and Pi fanout

## Added

- `B(N) = (P - M) / N_eff` on the live pool. Solo Hermes (`N_eff = 1`) keeps
  `P - M`. Pi fanout reservations split the window, with scale-down cooldown
  `T_cool = max(2 * POLL_INTERVAL_S, 30s)`.
- `POST /fleet/capacity/reservations` and
  `DELETE /fleet/capacity/reservations/{group}/{member}`.
- `x-parallel-group` beside `x-agent-id`.
- Optional `sleep_idle_seconds` (off unless greater than
  `active_window_seconds`) and optional `hermes_sync.restart_command`.
- `worker_dispatch.py fanout` for isolated Pi pages. Proposed ADR-0026.
  Package version `0.22.0`.

## Changed

- Removed the fixed context caps from the launcher, calculator, planner,
  example GPU profile, and harness setup manifest. Removed the hard-coded
  Pi CPU utility argv.
