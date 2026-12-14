# 0029. Count prompt tokens exactly at the edges and calibrate elsewhere

Date: 2026-12-13

## Status

Proposed
Amends [0025. Live capacity admission replaces the fixed local cap](0025-live-capacity-admission.md)

## Context

Admission needs a prompt size before the request runs. `_estimate_prompt_tokens` (`local_model_router/service/context.py:597`) returns `ascii_chars // 3 + non_ascii_chars // 2` over message text, the `tools` JSON and `tool_calls` JSON. It adds nothing for the chat template. Four decisions read it: the KV booking and `kv_budget` check (`routes_openai.py:158`, `capacity.py:533`), the `context_budget(P, N_eff)` check during a fanout (`capacity.py:536`), the CPU window rejection `cpu_context_exceeded` (`routes_openai.py:113`), and routing's `filtered_context_too_small` (`catalog.py:450`).

A Moltbook post (untrusted) says `chars / 4` undercounts by 33 to 39 percent, measured on a simulated tokenizer. Imperium does not use `chars / 4`, so the claim was checked against a real tokenizer. `scripts/measure_token_estimate.py` compares the estimate with the Qwen3 `tokenizer.json` and the ChatML layout, on text shaped like agent traffic:

| Case | Estimate / real |
|---|---|
| English prose | 1.77 |
| Python code | 1.58 |
| Hebrew prose | 1.47 |
| Mixed Hebrew and English chat | 1.52 |
| Tool schemas (20 tools) | 1.19 |
| JSON data | 0.67 |
| Tool output and log lines | 0.61 |
| One short chat turn | 0.67 |

The error runs in both directions. Prose and code are overcounted by about 1.5 to 1.8 times, which refuses or delays work that would fit. JSON, logs and tool output, which an agent sends most, are undercounted by 33 to 39 percent, which admits work that may not fit. A single safety factor would fix one side and worsen the other. The router does not trim prompts (ADR-0028), so the client's own counter is outside this decision.

The request log stores the real `prompt_tokens` from the reply. It does not store the estimate, so the error cannot be seen on live traffic. In 14 days of local traffic the median prompt was about 67,000 tokens for Hermes, so a 1.5 times error is tens of thousands of tokens against a pool near 131,000.

## Decision

We will record the estimate next to the real count, calibrate from that, and count exactly only near a limit.

1. Add `estimated_prompt_tokens` to the request record. Publish the ratio `prompt_tokens / estimated_prompt_tokens` in `GET /fleet/capacity` by content class (prose, code, JSON-like, tool output).
2. Replace the single ratio with a per-class factor learned from that ratio (EWMA, minimum sample count before it is used). The class is decided by a cheap character test, not by a model.
3. When the calibrated estimate is within a band of a limit (`P - M`, `B(N)`, the CPU window), ask the target llama-server for the exact count: render with `POST /apply-template`, then `POST /tokenize`. Use a short timeout. On failure use the calibrated estimate and add a reason code that says so.
4. Chat-template overhead per message is added from the exact count's difference, not from a constant.

Rejected: switching to `chars / 4` or multiplying by a global safety factor, because prose is already overcounted. Rejected: exact counting on every request, because it adds a local round trip and a full render for prompts that are tens of thousands of tokens. Rejected: bundling a tokenizer library, because the loaded model decides the tokenizer and the router would carry a second copy that can drift. Rejected: trimming prompts in the router, as ADR-0028 already rejected it.

## Consequences

Positive: fewer false `kv_budget` waits on prose and code, and fewer admitted requests that overflow on JSON and tool output. The error becomes a number on the Now page instead of an argument.

Negative: a request near a limit pays one or two local HTTP calls. A new column changes the request table, so the migration must be additive. The calibration needs traffic before it is trusted, so the first days still use the old estimate.

Neutral / follow-up: confirm `/tokenize` and `/apply-template` on the pinned llama.cpp build before coding. Confirm with a hermetic test that feeds recorded estimate and real pairs, and with the measurement script on a fresh tokenizer. Review trigger: a model with a different tokenizer on the GPU slot, or a client that sends its own count.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-13 | agent | Initial proposal |
