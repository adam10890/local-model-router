# Workload forecast

## Added

- `GET /fleet/status` includes `workload_forecast` (`mode: observe`): a
  CPU, RAM, GPU, and VRAM headroom range from bounded local statistics for
  an approved Studio, game, or Hermes phase. Studio job intent and phase
  events are the first signal. The field can name `stage_scoped_inputs`.
  No signal stays `forecast_unknown`. An unapproved class or missing
  statistic stays unknown and does not invent a range.
- `observation_sources` names the live readers for compute tier, ready
  demand, Studio lease, and workload signal. A reader that is not
  configured stays `absent`.
- Replay compares the range with a later reading and reports an overly
  optimistic estimate and the lead time supplied by the signal. The
  forecast does not prepare files, switch models, or dispatch work.
