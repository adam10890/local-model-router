# 0022. Accept Studio workload events on the local fleet route

Date: 2026-11-29

## Status

Proposed

## Context

Stage 2 of the foreground-compute plan needs a Studio job intent and a verified completion that Imperium can read. The first observation path kept that state inside one Python process. Studio and Imperium are separate processes. A callback on the Studio module object cannot cross that boundary.

[ADR 0015](0015-hermes-gpu-session-swap.md) keeps explicit GPU pins. [ADR 0017](0017-task-ownership-commitments-for-intent-executors-for-execution-state.md) keeps tasks out of Imperium. [ADR 0019](0019-acknowledge-studio-jobs-before-acquiring-the-gpu-lease.md) is a different path: a user-facing start message before the GPU lease. This decision does not change that receipt and does not make observation a lease gate. [ADR 0004](0004-warm-weak-seamless-strong.md) and [ADR 0010](0010-model-decision-system.md) stay observational here: an event may inform a forecast, and it does not switch a model.

The fleet HTTP surface already authenticates with the bearer key and can bind on loopback. The choice is reversible until a second client depends on the path: remove the route and Studio's best-effort post becomes a no-op.

## Decision

We will accept Studio workload events on protected `POST /fleet/workload-events` from a loopback client using the existing bearer key. The route rejects the write when that key is absent from the request or not configured on the router. Other fleet routes keep their existing authentication. An event field with the wrong JSON type is rejected and stored nowhere. A completion after a recorded failure for the same attempt does not enter the learned history. A replayed intent for an attempt that is still retained as failed or completed is a duplicate and leaves the newer open intent in place. The event kinds are intent, completion, failure, and a duplicate of one of those. Delivery is reported separately from learning. A completion enters the learned history only when it carries isolated measured CPU, RAM, GPU, and VRAM demand. Unknown attribution is delivered and stays out of that history. The response and `GET /fleet/status` `workload_events` expose accepted, learned, and duplicate counts. They do not echo prompt text, paths, or window titles.

Studio posts the event best-effort and continues the render when the post fails. This path does not acquire the GPU lease, stop a slot, or change a pin.

Rejected: an in-process callback, because the producer and the router are different processes. Rejected: an unauthenticated socket, because the rest of the protected fleet surface already requires the bearer key. Rejected: learning from the machine's free VRAM reading, because that reading is not the workload's measured demand.

## Consequences

Positive: two processes can prove intent, completion, failure, and duplicate delivery without sharing an object. A forecast can use only measured samples.

Negative: a dropped or late post leaves the forecast unknown for that attempt, and a local process that has the bearer key can submit observation events. The same key already authorizes the fleet surface. A short post timeout can delay `cmd_run` by up to one second when the router does not answer.

Neutral: `cmd_refine`, `cmd_video_pipeline`, and `cmd_tts` are outside this post until a later change. The in-process `cmd_run` driver remains optional evidence behind `IMPERIUM_STUDIO_CMD_RUN=1`.

Compliance: hermetic tests cover the four deliveries, the unknown-attribution case, bearer rejection, and a real loopback socket between two processes. Revisit this decision if a second producer needs a different event schema, or if observation must block the GPU lease.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-11-29 | cursor | Initial proposal |
| 0.2 | 2026-11-29 | cursor | Require a configured bearer key, reject invalid field types, and keep a recorded failure terminal |
| 0.3 | 2026-11-29 | cursor | Count a replayed intent for a retained failed or completed attempt as a duplicate |
