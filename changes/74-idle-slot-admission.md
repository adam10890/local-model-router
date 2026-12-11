# Fixed

- An idle local model accepts a request again. Live capacity admission refused
  normal and high priority chat with HTTP 429 `capacity:wait` until a decode and
  prefill rate had been measured, and nothing in the router measures them yet.
- On a single-slot server, a request that waited its turn is served instead of
  refused because of a slot count that is up to 15 seconds old.
- Work on one slot no longer uses up the token budget of another slot.
