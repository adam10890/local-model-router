"""Gaps from docs/proposals/router-hardening-2026-12.md, held as strict expected failures.

Each test states the behavior the proposal wants. It fails today, so it is
marked `xfail(strict=True)`: when the gap is fixed the test starts passing, the
suite goes red until the marker is removed, and the fix is on the record.
"""

import asyncio
import json

import pytest

from local_model_router.service.capacity import CapacityMonitor
from local_model_router.service.context import _estimate_prompt_tokens
from local_model_router.service.fleet_manager import SlotQueues


@pytest.mark.xfail(
    strict=True,
    reason="ADR-0030: view_for reads the unfed global EWMA, not the per-slot speed",
)
def test_view_for_exposes_measured_speed():
    async def run():
        monitor = CapacityMonitor(SlotQueues(32), lambda: [])
        monitor.seed_slot("gpu", total_slots=3, n_ctx=65536, role="chat")
        for _ in range(3):
            monitor.observe_timings(
                "gpu",
                {
                    "predicted_n": 200,
                    "predicted_per_second": 55.0,
                    "prompt_n": 1000,
                    "prompt_per_second": 1800.0,
                },
            )
        return monitor.view_for("gpu")

    view = asyncio.run(run())
    assert view.decode_tok_s.get(1) == 55.0
    assert view.prefill_tok_s.get(1) == 1800.0


# Real token counts measured with scripts/measure_token_estimate.py (Qwen3
# tokenizer, ChatML layout) for the single user message built below.
_JSON_ROWS = json.dumps(
    [
        {"id": i, "name": f"item_{i}", "price": 12.5 + i, "tags": ["a", "b"], "ok": i % 2 == 0}
        for i in range(40)
    ]
)
_LOG_LINE = (
    "2026-12-12T10:41:07.123Z INFO  worker-3 req=9f3a1c2e path=/v1/chat/completions status=200 "
    "ms=1843 tok=412 slot=gpu0 C:\\Users\\someone\\repo\\src\\main.py:117\n"
)


@pytest.mark.xfail(
    strict=True,
    reason="ADR-0029: JSON and tool output are undercounted by about a third",
)
@pytest.mark.parametrize(
    "content, real_tokens",
    [(_JSON_ROWS * 6, 9254), (_LOG_LINE * 60, 5048)],
)
def test_estimate_does_not_undercount_structured_text(content, real_tokens):
    estimate = _estimate_prompt_tokens({"messages": [{"role": "user", "content": content}]})
    assert estimate >= 0.8 * real_tokens
