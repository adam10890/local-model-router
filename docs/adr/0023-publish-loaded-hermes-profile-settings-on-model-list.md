# 0023. Publish loaded Hermes profile settings on model list

Date: 2026-12-05

## Status

Proposed
Amends [0015. Hermes session chooses the single GPU GGUF](0015-hermes-gpu-session-swap.md)

## Context

Hermes reads model settings from `GET /v1/models`, including the `local` alias. Alias capabilities were fixed by role: vision was always false, and tools were true for chat, utility, and scribe. Context length for the Hermes ids already preferred measured `effective_n_ctx`, but reasoning existed only as llama.cpp launch flags and compaction had no per-profile value. ADR 0015 still maps the session name `local` to the `ornith` profile. The listing can follow the loaded GGUF without changing that selection. Removing the new profile keys restores the previous listing. Chat requests do not use the effort map yet.

## Decision

We will keep reasoning default, a low/medium/high effort map, and a compaction ratio on each Hermes GPU profile, and we will publish the loaded profile's measured context, tools/vision/json flags, reasoning support and default, and compaction threshold on `GET /v1/models` for `ornith`, `uncensored`, and `local`.

Omitted `reasoning_default` means `off`. Omitted `compaction_threshold_ratio` means 0.70. The built-in effort map sends `chat_template_kwargs.enable_thinking` and a thinking budget of 1024, 8192, or 32768. `local` shows the loaded profile when one is loaded, and the `ornith` profile otherwise. Extra fields stay inside `capabilities` and `meta`. Session selection still maps the name `local` to `ornith`.

Rejected: applying the effort map inside `POST /v1/chat/completions` in this change, because that is a later step.
Rejected: changing ADR 0015 so the name `local` selects whichever GGUF is loaded.
Rejected: new required top-level model fields, because OpenAI clients must be able to ignore the additions.

## Consequences

- Positive: after a swap, the next `GET /v1/models` for `local` reports the GGUF that is actually loaded, including its context, capabilities, reasoning default, and compaction threshold in tokens.
- Positive: profile files written before these keys still load, and they do not advertise thinking.
- Negative: `local` on the model list can describe a different profile than the session name `local`, which still selects `ornith`. A client that treats those as one fact will disagree with the follower until it reads `meta.hermes_profile`.
- Neutral: the effort map is stored and listed only. Request-level reasoning stays out of scope. Confirm with `tests/test_v1_models.py`. Review when chat requests start applying the map.

## Change History

| Version | Date | Author | Change |
|---|---|---|---|
| 0.1 | 2026-12-05 | agent | Initial proposal |
