## Summary

- <!-- Describe what changed and why -->

## Verification

- [ ] `python -m compileall -q local_model_router tests scripts/smoke_harnesses.py`
- [ ] `python -m pytest tests/ -q` (with coverage gates)
- [ ] `python tools/adr.py lint --base origin/main`
- [ ] `git diff --check`

## DOX

- [ ] Every `AGENTS.md` on the route to each touched path reviewed and updated
- Changed: <!-- list AGENTS.md files, or "none — <reason>" -->

## Release Governance (`RELEASE.md`)

- [ ] `local_model_router/__init__.py` bumped (if code changed)
- [ ] `CHANGELOG.md` updated under `## [Unreleased]`
- [ ] `changes/<n>-<slug>.md` fragment added
- [ ] G4 privacy check: no secrets, local paths, or prompt bodies in telemetry/previews/tests

## Development debt (`docs/dev-debt.md`)

- Paid: <!-- D<n>, the command, and what you saw; or none -->
- Still open, could not run here: <!-- D<n> and why; or none -->
- Added: <!-- D<n>; or none -->

## ADR Handoff

- Created: none
- Superseded: none
- Pending: none
- Constraints applied:
