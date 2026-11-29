# Tier observation

## Added

- `GET /fleet/status` includes `tier_proposal` (`mode: observe`): the tier
  change Imperium would propose, and why. Inputs are three distinct fresh
  hardware samples, a verified runtime compute tier when published, a
  read-only ready-work source when configured, and existing managed
  reservations. Samples are ordered by measurement time, so a late older
  sample does not hide a newer foreground reading. Cached snapshot repeats
  do not count as new samples. No
  demand source stays `demand_unknown`. The five-second foreground yield
  window is an observation assumption; ADR 0009 does not define it. The
  proposal does not load, stop, pin, or dispatch work.
