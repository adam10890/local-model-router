"""The WhatsApp receipt plugin with a fake Hermes gateway. No Hermes, no network."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

PLUGIN = (
    Path(__file__).resolve().parents[1]
    / "integrations"
    / "hermes"
    / "whatsapp-receipt-acks"
    / "__init__.py"
)
_spec = importlib.util.spec_from_file_location("whatsapp_receipt_acks", PLUGIN)
acks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acks)


class Adapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text):
        self.sent.append((chat_id, text))


class Gateway:
    def __init__(self, *, busy=False, authorized=True):
        self.busy = busy
        self.authorized = authorized
        self.adapter = Adapter()

    def _is_user_authorized_for_source(self, source):
        return self.authorized

    def _session_key_for_source(self, source):
        return f"wa:{source.chat_id}"

    def _is_session_running(self, key):
        return self.busy

    def _delivery_adapter_for(self, source):
        return self.adapter


def _event(text="hello", chat="c1", platform="whatsapp", chat_type="dm"):
    source = SimpleNamespace(
        platform=SimpleNamespace(value=platform), chat_type=chat_type, chat_id=chat
    )
    command = text[1:].split()[0] if text.startswith("/") else None
    return SimpleNamespace(
        source=source, text=text, internal=False, get_command=lambda: command
    )


def _run(gateway, *events):
    async def go():
        results = [await acks.on_dispatch(event, gateway=gateway) for event in events]
        await asyncio.gather(*list(acks._tasks))
        return results

    return asyncio.run(go())


def test_idle_start_busy_queued_and_never_changes_dispatch():
    acks._last_queued_ack.clear()
    idle = Gateway()
    assert _run(idle, _event()) == [None]
    assert idle.adapter.sent == [("c1", acks.START_TEXT)]

    busy = Gateway(busy=True)
    # Two texts inside the debounce window get one queued receipt.
    assert _run(busy, _event("a"), _event("b")) == [None, None]
    assert busy.adapter.sent == [("c1", acks.QUEUED_TEXT)]


def test_unauthorized_commands_groups_and_other_platforms_are_silent():
    acks._last_queued_ack.clear()
    for gateway, event in (
        (Gateway(authorized=False), _event()),
        (Gateway(), _event("/stop")),
        (Gateway(), _event(chat_type="group")),
        (Gateway(), _event(platform="telegram")),
    ):
        assert _run(gateway, event) == [None]
        assert gateway.adapter.sent == []


def test_a_broken_gateway_is_skipped_not_raised():
    class Broken(Gateway):
        def _session_key_for_source(self, source):
            raise RuntimeError("private API moved")

    gateway = Broken()
    assert _run(gateway, _event()) == [None]
    assert gateway.adapter.sent == []
