# 0024. Deterministic harness triggers for GPU and CPU standby

Date: 2026-12-07

## Status

Proposed
Amends [0015. Hermes session chooses the single GPU GGUF](0015-hermes-gpu-session-swap.md)

## Context

On a single-GPU workstation, interactive harnesses (Hermes, Agent Zero) and foreground GPU workloads (Imperium Studio, gaming) compete for one managed GPU slot (`slot_chat`). ADR 0015 pins `hermes/default` to the loaded GPU GGUF, while `utility_cpu` runs a small non-thinking model in system RAM with zero VRAM footprint. When Agent Zero actively sends main and utility inference to `slot_chat` — or when an explicit mode (`a0_uncensored_strong`, `gaming`, or an opted-in Studio lease) claims the GPU — keeping Hermes pinned to `slot_chat` either contends for GPU slots, exposes Hermes to an uncensored override, or stalls Hermes behind GPU unavailability. Disabling `triggers.yaml` (`enabled: false`) restores static pins immediately.

## Decision

We will maintain an in-memory `HarnessTriggerController` configured via `conf/triggers.yaml` (and exposed at `GET /fleet/triggers` and `POST /fleet/triggers/event`) that warms `utility_cpu` at startup, shifts `hermes/default` in process memory to `utility_cpu` while Agent Zero inference is active (with a reference-counted in-flight guard and bounded idle TTL), `a0_uncensored_strong`, `gaming`, or an opted-in `studio_lease` hold is active, and restores `hermes/default` to `slot_chat` once all holds clear and the aligned GPU model is healthy.

Rejected: rewriting `conf/harnesses.yaml` on disk during transient triggers, because crashes mid-lease would leave stale pins on next boot.
Rejected: counting `/models` or `/health` polls from Agent Zero Launcher as active inference, because periodic UI polling would hold Hermes on CPU indefinitely.
Rejected: shifting Hermes to `utility_cpu` without checking CPU standby health, because an unavailable standby slot would turn a working GPU path into an outage.

## Consequences

- Positive: Agent Zero's `chat` and `utility` connections share the hot-swapped GPU slot concurrently while Hermes remains responsive on the warm CPU standby slot without manual intervention or VRAM contention.
- Positive: explicit lifecycle hooks (`harness_activate` / `harness_deactivate` for `agent_zero`, `studio`, and `gaming`) allow deterministic pre-warming and full VRAM release on demand, with every transition recorded by reason code on `GET /fleet/triggers`.
- Negative: while a CPU hold is active, Hermes turns are served by the smaller `utility_cpu` model rather than the large GPU model until the hold clears or the idle TTL expires.
- Neutral / follow-up: confirm compliance via hermetic tests in `tests/test_fleet_control.py` covering automatic Agent Zero ingress shift, in-flight request hold protection, idle-TTL restore, unavailable-CPU fail-safe, and explicit `gaming` release/restore. Review trigger: revisit when automatic advisor escalation from `utility_cpu` is evaluated.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-07 | agent | Initial proposal |
