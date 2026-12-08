# Studio workload events

## Added

- Protected `POST /fleet/workload-events` accepts one Studio event from a
  separate process on the loopback interface. The existing bearer key is
  required. The body is not logged or copied into the response.
- Intent, completion, failure, and a duplicate of one of those are
  deliveries. `GET /fleet/status` `workload_events` counts accepted,
  learned, and duplicate deliveries separately.
- A completion enters the learned history only when it carries isolated
  measured CPU, RAM, GPU, and VRAM demand. Unknown attribution is delivered
  and stays out of that history.

## Changed

- The cross-process contract replaces the proposed in-process Studio
  callback. `studio_runner.py` remains optional local evidence behind
  `IMPERIUM_STUDIO_CMD_RUN=1`.
