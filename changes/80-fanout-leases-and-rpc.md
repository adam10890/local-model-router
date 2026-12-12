# Fanout leases, steerable Pi workers, and an honest census

Package version `0.23.0`.

## Added

- Per-member fanout lease files (owner pid, heartbeat, attempt) with a 120-second
  TTL that the dispatcher refreshes, and only for members that are still active.
  A startup and periodic scan releases a reservation whose owner process is gone,
  and kills that owner's orphan worker tree when the job has not already ended.
  A live owner is in flight and is kept. A long gap since the previous scan is
  host sleep: `credit_stall` moves that heartbeat forward.
- `pi --mode rpc` for fanout and launch, with `stop`, `steer`, and `follow-up`.
  Stop aborts the turn and kills the process tree, including `taskkill /T /F`
  on Windows.
- A capacity check of `GET /fleet/capacity` before fanout spawn. Asleep, unknown,
  or oversized groups fail immediately; a busy slot waits with a plain message.
- Attempt counts, `waiting` and `cancelled`, and exactly one terminal record
  per job.
- `list-jobs` counts unreadable manifests and says when the census is a lower
  bound. A dead worker with no result is `dead` or `stale`.
- Pi's last answer is the worker output, so the summary, Pen & Paper, the
  notification, and `BLOCKED:` detection use what Pi wrote.
- `stop` writes a stop file, waits for the worker to abort, then kills the
  process tree if the job has not ended. It does not kill a pid whose job
  already has a terminal or a result. `stop --job-id` records `cancelled` in
  maakav and Pen & Paper even when the terminal file was already written.
- A fanout group name can run again once its last run ended. A stopped member
  is not reserved again by the refresh.

## Changed

- Fanout no longer holds a reservation for the whole 7200-second worker timeout.
- The swarm terminal reaper and the fanout lease scan share
  `helpers/stale_heartbeat.py` (`is_stale` and `credit_stall`). The private
  expiry comparison in `swarm_gate.py` is gone; the stall shift moved into
  `credit_stall`.
