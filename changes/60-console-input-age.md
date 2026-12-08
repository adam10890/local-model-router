# Console input age

## Added

- `GET /fleet/status` includes `compute.console_input_age_ms`: milliseconds
  since the last input in the active Windows console session. A verified zero
  stays zero. `null` means the session or measurement could not be verified,
  including an ambiguous tick pair in either direction across zero and a
  console that changes during the read. `last_tick=0` with
  `now_tick=0xFFFFFFFF` stays null. A genuine short rollover stays numeric.
  The snapshot stores the age only.
