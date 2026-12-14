### Added

- Local handoff advice checks paired speed, continuity, Pi placement and capacity.

- Measure Pi fanout handoff stages and concurrent worker times in milliseconds.

### Fixed

- Preserve terminal notebook steps on replay. Reject a repeated single-worker launch.
- Signal end of input before waiting for a settled Pi worker to exit.
