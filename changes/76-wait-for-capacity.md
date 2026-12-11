# Fixed

- A local request that has no room yet waits up to 120 seconds for running work
  to finish instead of failing at once with HTTP 429 `capacity:wait`.
- Every finished request recalculates free capacity and triggers a fresh reading
  of the server, so the next request starts as soon as there is room.
- Two requests can no longer book the same free tokens.
