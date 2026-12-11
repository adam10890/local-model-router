# Fixed

- An idle local model accepts a request again. Live capacity admission refused
  chat with HTTP 429 `capacity:wait` in three cases: a slot that had served any
  request was counted as busy forever, a 4096-token window (the packaged
  default) left no token budget, and normal or high priority work needed a speed
  measurement that nothing in the router takes yet.
- On a single-slot server, a request that waited its turn is served instead of
  refused because of a slot count that is up to 15 seconds old.
- Work on one slot no longer uses up the token budget of another slot.
