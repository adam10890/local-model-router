# Fixed

- Hermes keeps resolving its pinned GPU profile name (for example `local`) after
  Agent Zero, Studio, or a fleet-mode change returns the GPU slot to it. Requests
  previously failed with `harness_model_unavailable` until the router restarted.
