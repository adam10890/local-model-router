# Forecast accounting

## Added

- A phase that has not started adds its historical CPU, RAM, GPU, and VRAM
  demand to the current reading. A phase already running adds only the
  increase over the demand attributed to that phase. Missing attribution
  stays `attribution_unknown` and keeps measured capacity.
- Forecast evidence counts distinct completed runs inside the fresh
  window. Replaying one completion does not count as three runs. An expired
  signal and a history with one recent run stay unconfirmed.
- Replay rejects an outcome recorded at or before forecast time. Announced
  notice and observed lead time are separate. Usable preparation lead is
  the observed interval only when the forecast names a preparation step
  and the range is not optimistic.

## Unchanged

- `BackendManager.slot_operation_snapshot` remains a GPU-hold record
  (`phase`, `started_at`, `active_requests`, `epoch`, `manual_stop`,
  `lease_reason`, `restart_suppressed`, `duration_ms`). It has no
  `studio_phase`, `advance_notice_s`, `completed_at`, or CPU, RAM, GPU,
  and VRAM demand. Those fields are the missing Studio intent and
  completion interface. Live `GET /fleet/status` therefore stays
  `forecast_unknown` until a verified source is configured.
