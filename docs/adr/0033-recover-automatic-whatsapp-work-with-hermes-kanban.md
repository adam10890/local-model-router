# 0033. Recover automatic WhatsApp work with Hermes Kanban

Date: 2026-12-17

## Status

Proposed

## Context

An automatic /bg turn can disappear during gateway shutdown while its chat
looks idle. Async delegation counts cannot establish its outcome. ADR 0005
keeps orchestration in Hermes. ADR 0017 assigns intent to the commitment
tracker and execution state to the executor. See also
imperium::[[concepts/imperium-admission-and-fanout-verification]].

## Decision

We will admit eligible automatic requests to Hermes Kanban after gateway
authorization and verified commitment capture, with one scoped notification
route in the same transaction. Hermes owns claims, retries and delivery.
The plugin reads that state for status, fences repeated effects and uses
existing local request priority. Explicit commands keep their owners.

Replaying /bg from chat history cannot prove whether tools already ran.
Adding a router task queue would duplicate the executor's state.

## Consequences

Positive: restarting the gateway preserves the card and its reply route.
Negative: work can wait for a dispatcher tick. After uncertain effects,
further changes need review. A new attempt reads workspace evidence and
does not resume an exact model stream. The plugin depends on the Hermes
board schema and notifier. Run the isolated recovery check before upgrades.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-17 | agent | Initial proposal |
