# Live capacity admission

## Added

- Background capacity poller for llama-server `/props` and `/slots`, EWMA
  trackers, and `GET /fleet/capacity` (Proposed ADR-0025). Reason codes:
  `capacity:parallel`, `capacity:cpu_overflow`, `capacity:swap`.

## Changed

- Removed the fixed local concurrency cap. Each local slot queue takes its
  ceiling from live `total_slots`. `scribe` and declared upstream lanes keep
  their own bounds.
