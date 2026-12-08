# Studio attempt retention

## Added

- Prompt-id deduplication uses the same 32-attempt window as attempt
  records. Forty completions keep 32 prompt ids. A replay inside that
  window does not add a second aggregate. An id that has left the window
  can be learned again on a new attempt.
- Terminal completion or failure closes only the matching open intent. An
  older completion or failure leaves a newer job's intent in place. After
  the open attempt finishes, protected fleet status reports
  `forecast_unknown` for that signal.
- `studio_runner.py` loads the active Studio checkout in memory and calls
  `cmd_run` with `resolve` still validating the workflow. The renderer,
  lock, GPU lease, and HTTP helper are stubbed for that call. One verified
  return records one aggregate, and a later intent reads that history
  through authenticated `GET /fleet/status`. The checkout file is not
  modified.

## Unchanged

- The installed router on port 9000, the shared GPU, model switching,
  preparation, dispatch, and deployment stay outside this increment.
- A permanent observer inside `studio.py` is proposed for review and is
  not applied.
