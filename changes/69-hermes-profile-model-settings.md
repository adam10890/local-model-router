### Added

- Hermes GPU profiles accept optional `reasoning_default`, `reasoning_efforts`, and `compaction_threshold_ratio` (default 0.70). `GET /v1/models` reports the loaded profile's context, tools/vision/json flags, reasoning support and default, and compaction threshold on `local`, `ornith`, and `uncensored`.
