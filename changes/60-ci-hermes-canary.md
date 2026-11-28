### Added

- The nightly CPU cleanroom job also installs Hermes v0.23.5 (git tag, upstream's locked `uv sync --frozen` on Python 3.14, where Hermes declares its dependencies, so its git-derived version is observable) and runs the isolated Hermes client canary next to Pi (`--rc --harness pi --harness hermes`). Hermes refuses windows below 64K, so with `-HarnessCanary` the cleanroom serves the offline Qwen3 1.7B model at a real 65,536-token window (YaRN factor 2 over its native 32K, q8 KV cache) before the router starts (Q4, G2).

### Changed

- Canary launch errors now report `client_launch_failed` instead of sharing `client_canary_failed`, temp-folder cleanup errors (a client holding files open on Windows) no longer fail a canary, and `IMPERIUM_CANARY_DEBUG=1` prints a failed client's output tail, launch error, or (Hermes) gateway log tail with the key redacted to the console only — never to the JSON artifact.
