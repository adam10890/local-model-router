# Hermes waits for the GPU instead of failing during a Studio lease

## Fixed

- While Imperium Studio holds a GPU lease and `studio_lease_hermes_cpu` has
  moved Hermes to `utility_cpu`, a prompt larger than the CPU window used to
  get a final `400 cpu_context_exceeded`. Hermes treats that as non-retryable
  and abandons the turn.
- The request now waits for the lease to end with the existing
  `wait_while_leased` (`lease_wait_seconds`, else the 840 s ceiling, which stays
  under the Hermes 900 s stream watchdog), then runs on the GPU model.
- If the lease outlasts the wait, the reply is a retryable `503
  gpu_leased_by_studio` with `Retry-After`. The same 503 is returned when the
  deadline expires while the GPU slot is still starting: `start_slot` clears
  the manager lease before the backend is healthy, and the Studio hold drops
  only after that.
- Every ingress check on that request shares one deadline. A lease that
  appears after admission releases the queue permit and the KV booking before
  any further wait, and that wait uses only the time left.
- Prompts that fit the CPU window still run on the CPU. A CPU pin from any other
  hold (Pi fanout, Agent Zero, gaming) keeps the 400, because waiting would not help.
- Removed the duplicated Hermes re-pin block in `handle_chat_completions` in
  favour of one local helper, and renamed the lease ceiling to
  `LEASE_WAIT_CEILING_SECONDS`.
- Deploying needs a router restart.
