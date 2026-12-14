# Router hardening proposals and three Proposed ADRs

Documentation, one measurement script and strict expected-failure tests. No
runtime behavior changes. Package version unchanged.

## Added

- `docs/proposals/router-hardening-2026-12.md` checks four Moltbook
  recommendations against the code, 14 days of the request log and a real
  tokenizer, and orders the work that survives.
- ADR-0029 (exact token counts near limits, calibrated estimate elsewhere),
  ADR-0030 (admission speed gates run in shadow before they enforce, default
  priority per harness) and ADR-0031 (predicted-work ordering only after a
  replay shows a gain). All are Proposed and amend ADR-0025.
- `scripts/measure_token_estimate.py` compares the prompt-token estimate with a
  Qwen `tokenizer.json`. It is not imported by the router.
- `tests/test_router_hardening_gaps.py` holds three gaps as strict expected
  failures: per-slot speed missing from `view_for`, and undercounted JSON and
  tool output.
- Queue entry Q9, and a fold-in on Q2.
