# Workload event authentication

## Fixed

- `POST /fleet/workload-events` rejects the write when the bearer key is
  missing or the router has no key configured. Other fleet routes keep
  their existing authentication.
- An event field with the wrong JSON type returns 4xx and is not stored.
- A completion after a recorded failure for the same attempt is a duplicate
  and does not enter the learned history.
