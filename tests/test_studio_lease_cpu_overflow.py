"""A Hermes prompt the CPU cannot take waits out a Studio lease instead of failing."""

import asyncio
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from local_model_router.helpers.backends.base import SlotStatus
from local_model_router.service.hermes_model_watcher import HermesModelWatcher
from test_gpu_swap_api import _app, _patch_forward

CPU_WINDOW = 256
HERMES = "/harnesses/hermes/default/v1/chat/completions"
# ascii // 3, so this many "a"s is exactly the CPU window.
EXACT_WINDOW = "a" * (CPU_WINDOW * 3)


def _prepare(tmp_path, monkeypatch, *, wait_seconds):
    (tmp_path / "triggers.yaml").write_text(
        "triggers:\n  enabled: true\n  studio_lease_hermes_cpu: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("IMPERIUM_LEASE_WAIT_SECONDS", str(wait_seconds))
    app, manager, watcher = _app(tmp_path, monkeypatch, cpu_connection=True)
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
    waits = []
    original = watcher.wait_while_leased

    async def spy_wait(max_wait_seconds=None):
        waits.append(max_wait_seconds)
        return await original(max_wait_seconds=max_wait_seconds)

    monkeypatch.setattr(watcher, "wait_while_leased", spy_wait)
    return app, manager, watcher, calls, waits


def _lease_app(tmp_path, monkeypatch, *, wait_seconds):
    app, _manager, _watcher, calls, waits = _prepare(
        tmp_path, monkeypatch, wait_seconds=wait_seconds
    )
    client = TestClient(app)
    lease = client.post("/fleet/slots/slot_chat/stop", json={"reason": "studio_lease"})
    assert lease.status_code == 200, lease.text
    assert client.get("/fleet/triggers").json()["hermes_pin"] == "utility_cpu"
    return client, calls, waits


def _chat(client, content):
    return client.post(
        HERMES, json={"model": "local", "messages": [{"role": "user", "content": content}]}
    )


def test_oversized_prompt_waits_for_the_gpu_and_then_runs_there(tmp_path, monkeypatch):
    client, calls, _waits = _lease_app(tmp_path, monkeypatch, wait_seconds=30)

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
    client, calls, _waits = _lease_app(tmp_path, monkeypatch, wait_seconds=1)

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
    client, calls, waits = _lease_app(tmp_path, monkeypatch, wait_seconds=1)

    response = _chat(client, "hello")

    assert response.status_code == 200, response.text
    assert [call["args"][0] for call in calls] == ["http://localhost:18889/v1/chat/completions"]
    assert waits == []


def _other_hold(client, hold):
    if hold == "pi_fanout":
        created = client.post(
            "/fleet/capacity/reservations",
            headers={"x-agent-id": "pi-fanout", "x-parallel-group": "job"},
            json={"group": "job", "members": ["a"], "ttl_seconds": 600},
        )
        assert created.status_code == 200, created.text
        return
    harness = {"agent_zero": "agent_zero", "gaming": "gaming"}[hold]
    event = client.post(
        "/fleet/triggers/event",
        json={"event": "harness_activate", "harness": harness},
    )
    assert event.status_code == 200, event.text


@pytest.mark.parametrize("hold", ["pi_fanout", "agent_zero", "gaming"])
@pytest.mark.parametrize("with_studio", [False, True])
def test_other_holds_still_reject_overflow_without_waiting(
    tmp_path, monkeypatch, hold, with_studio
):
    client, calls, waits = _lease_app(tmp_path, monkeypatch, wait_seconds=30)
    if not with_studio:
        started = client.post("/fleet/slots/slot_chat/start")
        assert started.status_code == 200, started.text
    _other_hold(client, hold)

    snap = client.get("/fleet/triggers").json()
    assert snap["hermes_pin"] == "utility_cpu", snap
    assert snap["active_holds"] != ["studio_lease"]
    if with_studio:
        assert "studio_lease" in snap["active_holds"]

    response = _chat(client, "a" * (CPU_WINDOW * 4))

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "cpu_context_exceeded"
    assert calls == []
    assert waits == []


def test_deadline_during_gpu_startup_is_a_retryable_503(tmp_path, monkeypatch):
    """start_slot clears the manager lease before the backend is healthy."""
    app, manager, _watcher, calls, _waits = _prepare(tmp_path, monkeypatch, wait_seconds=1)
    release_backend = asyncio.Event()
    backend_entered = asyncio.Event()

    async def hanging_start(name, _config):
        if name != "slot_chat":
            return SlotStatus(name=name, running=True, healthy=True, port=18889, host="localhost")
        backend_entered.set()
        await release_backend.wait()
        return SlotStatus(name=name, running=True, healthy=True, port=18888, host="localhost")

    monkeypatch.setattr(manager._backend, "start_slot", hanging_start)

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                lease = await http.post(
                    "/fleet/slots/slot_chat/stop", json={"reason": "studio_lease"}
                )
                assert lease.status_code == 200, lease.text

                async def begin_start():
                    await asyncio.sleep(0.4)
                    await http.post("/fleet/slots/slot_chat/start")

                starter = asyncio.create_task(begin_start())
                response = await asyncio.wait_for(
                    http.post(
                        HERMES,
                        json={"model": "local", "messages": [{"role": "user", "content": EXACT_WINDOW}]},
                    ),
                    timeout=3,
                )
                assert backend_entered.is_set()
                assert not release_backend.is_set()
                release_backend.set()
                await starter
                return response

    response = asyncio.run(run())

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "gpu_leased_by_studio"
    assert response.headers["retry-after"] == "120"
    assert calls == []


def test_two_waiters_yield_for_a_cpu_prompt_on_the_same_loop(tmp_path, monkeypatch):
    app, _manager, _watcher, calls, _waits = _prepare(tmp_path, monkeypatch, wait_seconds=30)
    big = {"model": "local", "messages": [{"role": "user", "content": "a" * (CPU_WINDOW * 4)}]}
    small = {"model": "local", "messages": [{"role": "user", "content": "hello"}]}

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                lease = await http.post(
                    "/fleet/slots/slot_chat/stop", json={"reason": "studio_lease"}
                )
                assert lease.status_code == 200, lease.text
                first = asyncio.create_task(http.post(HERMES, json=big))
                second = asyncio.create_task(http.post(HERMES, json=big))
                await asyncio.sleep(0.2)
                assert not first.done() and not second.done()
                cpu = await http.post(HERMES, json=small)
                assert cpu.status_code == 200, cpu.text
                assert not first.done() and not second.done()
                started = await http.post("/fleet/slots/slot_chat/start")
                assert started.status_code == 200, started.text
                done = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
                return cpu, done

    _cpu, done = asyncio.run(run())

    assert [item.status_code for item in done] == [200, 200]
    urls = [call["args"][0] for call in calls]
    assert urls[0] == "http://localhost:18889/v1/chat/completions"
    assert urls[1:] == ["http://localhost:18888/v1/chat/completions"] * 2


def test_new_lease_after_admission_releases_the_permit(tmp_path, monkeypatch):
    app, manager, watcher, calls, waits = _prepare(tmp_path, monkeypatch, wait_seconds=30)
    app.state.context.capacity.seed_slot(
        "slot_chat",
        n_ctx=131072,
        role="chat",
        context_size=131072,
        total_slots=1,
        active=0,
    )
    b_done = asyncio.Event()
    b_status = []
    original_pick = app.state.context.capacity.pick_local
    armed = False

    async def run():
        nonlocal armed

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:

                async def pick(req):
                    nonlocal armed
                    result = await original_pick(req)
                    if (
                        not armed
                        and req.slot_id == "slot_chat"
                        and req.prompt_uncached >= CPU_WINDOW
                    ):
                        armed = True
                        manager.set_manual_stop("slot_chat", True)
                        manager.set_lease_reason("slot_chat", "studio_lease")
                        asyncio.create_task(run_other())
                    return result

                async def run_other():
                    response = await http.post(
                        "/v1/chat/completions",
                        json={
                            "model": "ornith",
                            "messages": [{"role": "user", "content": "hello"}],
                        },
                    )
                    b_status.append(response.status_code)
                    b_done.set()

                async def end_second_lease():
                    await b_done.wait()
                    manager.set_manual_stop("slot_chat", False)
                    manager.set_lease_reason("slot_chat", None)

                monkeypatch.setattr(app.state.context.capacity, "pick_local", pick)
                asyncio.create_task(end_second_lease())
                lease = await http.post(
                    "/fleet/slots/slot_chat/stop", json={"reason": "studio_lease"}
                )
                assert lease.status_code == 200, lease.text

                async def release_first_lease():
                    await asyncio.sleep(0.3)
                    started = await http.post("/fleet/slots/slot_chat/start")
                    assert started.status_code == 200, started.text

                asyncio.create_task(release_first_lease())
                response = await asyncio.wait_for(
                    http.post(
                        HERMES,
                        json={
                            "model": "local",
                            "messages": [{"role": "user", "content": "a" * (CPU_WINDOW * 4)}],
                        },
                    ),
                    timeout=8,
                )
                await asyncio.wait_for(b_done.wait(), timeout=2)
                return response

    # Replace _prepare's spy. The second wait must use the time left, with the
    # slot queue already released, and the other request must finish inside it.
    queue_during_second = []
    waits.clear()

    async def spy_wait(max_wait_seconds=None):
        waits.append(max_wait_seconds)
        if len(waits) >= 2:
            queue_during_second.append(
                app.state.context.capacity.slot_queues.queue_for("slot_chat").snapshot()["active"]
            )
            result = await HermesModelWatcher.wait_while_leased(
                watcher, max_wait_seconds=max_wait_seconds
            )
            assert b_done.is_set()
            return result
        return await HermesModelWatcher.wait_while_leased(
            watcher, max_wait_seconds=max_wait_seconds
        )

    monkeypatch.setattr(watcher, "wait_while_leased", spy_wait)
    response = asyncio.run(run())

    assert response.status_code == 200, response.text
    assert b_status == [200]
    assert len(waits) >= 2
    assert waits[1] < waits[0] - 0.2
    assert queue_during_second == [0]
    assert "http://localhost:18888/v1/chat/completions" in [call["args"][0] for call in calls]
