"""A Hermes prompt the CPU cannot take waits out a Studio lease instead of failing."""

import threading
import time

import pytest
from starlette.testclient import TestClient

from local_model_router.helpers.backends.base import SlotStatus
from test_gpu_swap_api import _app, _patch_forward

CPU_WINDOW = 256
HERMES = "/harnesses/hermes/default/v1/chat/completions"


def _lease_app(tmp_path, monkeypatch, *, wait_seconds):
    (tmp_path / "triggers.yaml").write_text(
        "triggers:\n  enabled: true\n  studio_lease_hermes_cpu: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("IMPERIUM_LEASE_WAIT_SECONDS", str(wait_seconds))
    app, manager, _watcher = _app(tmp_path, monkeypatch, cpu_connection=True)
    calls = _patch_forward(monkeypatch)

    async def fake_stop(_name):
        return True

    async def fake_start(name, _config):
        return SlotStatus(name=name, running=True, healthy=True, port=18888, host="localhost")

    monkeypatch.setattr(manager._backend, "stop_slot", fake_stop)
    monkeypatch.setattr(manager._backend, "start_slot", fake_start)
    app.state.context.capacity.seed_slot(
        "utility_cpu", n_ctx=CPU_WINDOW, role="utility", context_size=CPU_WINDOW
    )
    client = TestClient(app)
    lease = client.post("/fleet/slots/slot_chat/stop", json={"reason": "studio_lease"})
    assert lease.status_code == 200, lease.text
    assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
    return client, calls


def _chat(client, content):
    return client.post(
        HERMES, json={"model": "local", "messages": [{"role": "user", "content": content}]}
    )


def test_oversized_prompt_waits_for_the_gpu_and_then_runs_there(tmp_path, monkeypatch):
    client, calls = _lease_app(tmp_path, monkeypatch, wait_seconds=30)

    def end_lease():
        time.sleep(1.5)
        assert client.post("/fleet/slots/slot_chat/start").status_code == 200

    releaser = threading.Thread(target=end_lease)
    releaser.start()
    started = time.monotonic()
    response = _chat(client, "a" * (CPU_WINDOW * 4))
    releaser.join()

    assert response.status_code == 200, response.text
    assert time.monotonic() - started >= 1.0
    assert [call["args"][0] for call in calls] == ["http://localhost:18888/v1/chat/completions"]
    assert int(response.headers["x-a0-router-swap-wait-ms"]) >= 1000


def test_oversized_prompt_is_a_retryable_503_when_the_lease_outlasts_the_wait(
    tmp_path, monkeypatch
):
    client, calls = _lease_app(tmp_path, monkeypatch, wait_seconds=1)

    started = time.monotonic()
    response = _chat(client, "a" * (CPU_WINDOW * 4))
    elapsed = time.monotonic() - started

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "gpu_leased_by_studio"
    assert response.headers["retry-after"] == "120"
    assert calls == []
    # One lease budget, not a second wait inside the ingress refresh.
    assert elapsed < 1.8


def test_prompt_that_fits_the_cpu_keeps_running_there_during_the_lease(tmp_path, monkeypatch):
    client, calls = _lease_app(tmp_path, monkeypatch, wait_seconds=1)

    response = _chat(client, "hello")

    assert response.status_code == 200, response.text
    assert [call["args"][0] for call in calls] == ["http://localhost:18889/v1/chat/completions"]
