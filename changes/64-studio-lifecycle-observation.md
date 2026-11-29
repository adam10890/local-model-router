# Studio lifecycle observation

## Added

- Usable preparation lead is the delay to the first verified
  resource-pressure event in the same workload and forecast window. A
  forecast that proposes preparation, followed by free VRAM still at
  20,000 MiB 600 seconds later, records a false preparation alert and no
  usable lead. False alerts and confirmed pressure events are separate
  counts.
- `StudioLifecycle` observes one renderer attempt in the same order as
  ImperiumStudio `studio.py`: intent before the GPU lease, completion only
  after a verified renderer result (`completed` true, `status_str` not
  `error`) correlated by attempt id and ComfyUI `prompt_id`. A replayed
  completion counts once. Only bounded CPU, RAM, GPU, and VRAM aggregates
  are kept. Measurements that cannot isolate the workload stay
  `attribution_unknown` and do not enter the history.
- Protected `GET /fleet/status` can read that boundary as
  `studio_lifecycle`. Completed simulated runs are the history a later
  intent uses. The lifecycle does not import `studio.py`, start ComfyUI,
  or take the GPU lease.
