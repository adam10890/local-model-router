# 0032. Require measured end-to-end gains before automatic Pi fanout

Date: 2026-12-14

## Status

Proposed

## Context

A reservation can move Hermes off the graphics processor even when the Pi
profile is pinned to the same CPU. Correct output and concurrent processes
do not establish lower wall time. The existing authority split is defined
by ADRs 0005, 0006 and 0017. The personal dashboard holds task intent.
The operator retains execution evidence separately. The baseline pin change is described in ADR 0028.

## Decision

We will keep Hermes solo by default and use paired, local, end-to-end
measurements for each comparable workload before recommending Pi fanout.
The [handoff policy](../../integrations/hermes/delegated-worker/HANDOFF.md)
requires independently verified answers, observed overlap and usable chat
during and after work. The worker reads live Imperium capacity. Hermes owns
the recommendation. Unsigned timing evidence can request operator review
only. A split requires independent operator verification, approval and the
usual disclosure and context checks.

We rejected splitting every multi-step request because even a small task
pays startup and coordination. Worker-only speed excludes planning and
collection. Running a real task twice could repeat external actions.

## Consequences

Positive: an operator can audit the decision without exporting a prompt.
Negative: changing models invalidates evidence and fresh trials take time.
Short synthetic trials cannot establish quality for arbitrary work.
The operator can revert to solo immediately. Verify with the lease tests
and matched local trials. Revisit on a change to model routing, context
migration, worker version or the workload definition. This does not
approve autonomous execution or change admission enforcement.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-14 | codex | Initial proposal |
