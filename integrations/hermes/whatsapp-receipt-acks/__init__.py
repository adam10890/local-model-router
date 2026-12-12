"""WhatsApp receipt acks: one short message when Hermes picks up a task, one when a
message arrives while Hermes is busy (queue mode). No per-step tool messages.

Hook: pre_gateway_dispatch (fires once per inbound message, before auth, including
messages that arrive while a turn is running). Always returns None, so dispatch is
never changed, dropped or delayed by this plugin.
"""

from __future__ import annotations

import asyncio
import logging
import time

logger = logging.getLogger(__name__)

START_TEXT = "מתחיל לעבוד"
QUEUED_TEXT = "נוסף לרשימת המשימות"
# Same-sender texts sent within ~1 s while busy are merged by Hermes into one queued
# turn; send at most one queued ack per chat inside this window.
QUEUED_DEBOUNCE_SECONDS = 1.5

_last_queued_ack: dict[str, float] = {}
_tasks: set[asyncio.Task] = set()


def _is_whatsapp(source) -> bool:
    platform = getattr(source, "platform", None)
    return str(getattr(platform, "value", platform) or "").lower() == "whatsapp"


async def _send(adapter, chat_id: str, text: str) -> None:
    try:
        await adapter.send(chat_id, text)
    except Exception as exc:  # never let an ack failure matter
        logger.warning("whatsapp-receipt-acks: send failed (%s)", type(exc).__name__)


async def on_dispatch(event, gateway=None, **kwargs):
    try:
        if gateway is None or getattr(event, "internal", False):
            return None
        source = getattr(event, "source", None)
        if source is None or not _is_whatsapp(source):
            return None
        if getattr(source, "chat_type", "dm") not in ("dm", "", None):
            return None
        # pre_gateway_dispatch runs BEFORE auth: never answer an unauthorized sender.
        if not gateway._is_user_authorized_for_source(source):
            return None
        text = (getattr(event, "text", "") or "").strip()
        if not text and not getattr(event, "media_urls", None):
            return None
        # Slash commands (/stop, /new, /status, ...) answer for themselves.
        if event.get_command():
            return None

        session_key = gateway._session_key_for_source(source)
        busy = bool(gateway._is_session_running(session_key))
        chat_id = source.chat_id
        now = time.monotonic()
        if busy:
            if now - _last_queued_ack.get(chat_id, 0.0) < QUEUED_DEBOUNCE_SECONDS:
                return None
            _last_queued_ack[chat_id] = now
            reply = QUEUED_TEXT
        else:
            reply = START_TEXT

        adapter = gateway._delivery_adapter_for(source)
        if adapter is None:
            return None
        task = asyncio.create_task(_send(adapter, chat_id, reply))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception as exc:
        logger.warning("whatsapp-receipt-acks: skipped (%s)", type(exc).__name__)
    return None


def register(ctx):
    ctx.register_hook("pre_gateway_dispatch", on_dispatch)
    logger.info("whatsapp-receipt-acks registered")
