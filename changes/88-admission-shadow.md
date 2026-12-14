### Added

- GET /fleet/capacity now reports per-priority shadow admission counters.
  The router measures per-slot rates and checks prompt cache effects without
  delaying, denying or rerouting requests on a speed prediction.
