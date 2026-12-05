# Hermes CLI delegation and host Scribe

## Added

- Host-neutral `scribe` harness (`location: host`) pinned to the `scribe` slot at
  `/harnesses/scribe/v1`, for Hermes, Pi, and delegated CLI workers. It shares the
  `local:scribe` admission lane with the Docker `a0_scribe` harness.
- `integrations/hermes/delegated-worker/`: a Hermes skill that launches privacy-gated
  background CLI workers (local Pi by default; Claude/Codex only after the disclosure
  gate), tracked in the maakav task tracker and Pen & Paper, with a hermetic test suite.

## Changed

- The committed `pi` harness pins `slot_chat` instead of `utility_cpu`.
