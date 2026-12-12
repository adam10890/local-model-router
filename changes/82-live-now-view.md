# Live Now view

Package version `0.24.0`.

## Added

- `GET /fleet/live` and the dashboard's **Now** page show what is running:
  Pi and launch jobs from the delegated worker's job folder, llama-server
  slots with their parallel slot states, reservations, `N_eff` and `B(N)`, and
  where Hermes and the Pi workers are pinned. A source that did not answer is
  shown as unavailable, not as zero. Prompt bodies stay out of the payload.
- The job folder is the delegated worker's own: `WORKER_JOBS_DIR`, else
  `%LOCALAPPDATA%\hermes\delegated-worker\jobs`. A job with a terminal record
  or a result has ended and is not listed.
