"""WhatsApp receipt acks: one short message when Hermes picks up a task, and a
live status when a message arrives while Hermes is busy (queue mode).

A short status question is answered and not queued. Every other message is
left for Hermes. No per-step tool messages.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import time

logger = logging.getLogger(__name__)

START_TEXT = "מתחיל לעבוד"
QUEUED_TEXT = "נוסף לרשימת המשימות"
STATUS_UNAVAILABLE = "העבודה עדיין מתבצעת. פרטי המצב אינם זמינים כרגע."
STATUS_SEND_TIMEOUT = 5.0
# Same-sender texts sent within ~1 s while busy are merged by Hermes into one queued
# turn; send at most one receipt per chat inside this window.
QUEUED_DEBOUNCE_SECONDS = 1.5
# A burst of ordinary messages must not repeat the long status.
STATUS_THROTTLE_SECONDS = 30.0
# Hermes stamps TurnState.started_ts with time.time(). Ignore clocks that cannot
# be a turn that is still running.
_MAX_ELAPSED_SECONDS = 48 * 3600
_UNBOUNDED_ITERATIONS = 1_000_000_000
_RUNNING_DELEGATIONS = frozenset({"running", "stalling", "finalizing"})
_STATUS_QUERIES = frozenset({
    "מה המצב",
    "מה קורה",
    "סטטוס",
    "עדכון",
    "איפה אתה עומד",
    "status",
})

_last_queued_ack: dict[str, float] = {}
_last_status_ack: dict[str, float] = {}
_tasks: set[asyncio.Task] = set()


def _is_whatsapp(source) -> bool:
    platform = getattr(source, "platform", None)
    return str(getattr(platform, "value", platform) or "").lower() == "whatsapp"


def _is_status_query(text: str) -> bool:
    """True when the whole message is a short status question, ignoring case and punctuation."""
    cleaned = []
    for ch in (text or "").casefold():
        cleaned.append(" " if ch in "?!.,:;\"'`…־-" else ch)
    return " ".join("".join(cleaned).split()) in _STATUS_QUERIES


def _clean(value, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _elapsed_text(started_ts) -> str | None:
    try:
        started = float(started_ts)
    except (TypeError, ValueError):
        return None
    if started <= 0:
        return None
    elapsed = time.time() - started
    if elapsed < 0 or elapsed > _MAX_ELAPSED_SECONDS:
        return None
    minutes = int(elapsed // 60)
    if minutes < 1:
        return "עובד כבר פחות מדקה."
    return f"עובד כבר {minutes} דק׳."


def _step_text(summary: dict) -> str | None:
    try:
        count = int(summary.get("api_call_count"))
    except (TypeError, ValueError):
        return None
    if count < 0:
        return None
    try:
        cap = int(summary.get("max_iterations"))
    except (TypeError, ValueError):
        cap = None
    if cap is None or cap <= 0 or cap >= _UNBOUNDED_ITERATIONS:
        return f"שלב {count}."
    return f"שלב {count}/{cap}."


def _activity_age(summary: dict) -> str | None:
    seconds = summary.get("seconds_since_activity")
    if seconds is None:
        when = summary.get("last_activity_at")
        if when is None:
            when = summary.get("last_activity_ts")
        try:
            seconds = None if when is None else max(0.0, time.time() - float(when))
        except (TypeError, ValueError):
            return None
    try:
        sec = int(float(seconds))
    except (TypeError, ValueError):
        return None
    if sec < 0 or sec > _MAX_ELAPSED_SECONDS:
        return None
    if sec < 60:
        return f"לפני {sec} שנ׳"
    return f"לפני {sec // 60} דק׳"


def _activity_text(summary: dict) -> str | None:
    desc = _clean(
        summary.get("last_activity_description") or summary.get("last_activity_desc"),
        80,
    )
    age = _activity_age(summary)
    if desc and age:
        return f"פעילות אחרונה {age}: {desc}."
    if desc:
        return f"פעילות אחרונה: {desc}."
    if age:
        return f"פעילות אחרונה {age}."
    return None


def _delegation_rows(agent):
    fn = None
    try:
        fn = agent.subagents.background.list_async_delegations
    except Exception:
        fn = None
    if not callable(fn):
        try:
            fn = getattr(
                importlib.import_module("agent.subagents.background"),
                "list_async_delegations",
                None,
            )
        except Exception:
            fn = None
    if not callable(fn):
        return None
    rows = fn()
    return rows if isinstance(rows, list) else None


def _worker_tools(row: dict) -> list[str]:
    tools = []
    own = _clean(row.get("current_tool"), 40)
    if own:
        tools.append(own)
    children = row.get("children_activity")
    if isinstance(children, list):
        for child in children:
            if not isinstance(child, dict):
                continue
            tool = _clean(child.get("current_tool"), 40)
            if tool and tool not in tools:
                tools.append(tool)
    return tools


def _workers_text(rows, session_key) -> str | None:
    if not session_key or not isinstance(rows, list):
        return None
    count = 0
    tools: list[str] = []
    for row in rows:
        # The registry spans all chats. Never infer ownership from tool names.
        if not isinstance(row, dict) or row.get("session_key") != session_key:
            continue
        if str(row.get("status") or "") not in _RUNNING_DELEGATIONS:
            continue
        count += 1
        for tool in _worker_tools(row):
            if tool not in tools:
                tools.append(tool)
    if count == 0:
        return None  # Native /bg jobs are not in the delegation registry.
    shown = ", ".join(tools[:4])
    if shown:
        return f"עובדי רקע: {count} ({shown})."
    return f"עובדי רקע: {count}."


def _busy_status(gateway, session_key) -> str | None:
    """Short Hebrew status for a busy session, or None when the private APIs are missing.

    ``gateway._peek_session_state`` yields ``.turn.agent`` and ``.turn.started_ts``.
    While Hermes is still starting, ``.turn.agent`` is a bare ``object()`` sentinel.
    """
    try:
        peek = getattr(gateway, "_peek_session_state", None)
        if not callable(peek):
            return None
        turn = getattr(peek(session_key), "turn", None)
        if turn is None:
            return None
        agent = getattr(turn, "agent", None)
        if agent is None:
            return None
        if type(agent) is object:
            return "מתחיל עכשיו."
        summary_fn = getattr(agent, "get_activity_summary", None)
        if not callable(summary_fn):
            return None
        summary = summary_fn()
        if not isinstance(summary, dict):
            return None
        parts = []
        elapsed = _elapsed_text(getattr(turn, "started_ts", None))
        if elapsed:
            parts.append(elapsed)
        tool = _clean(summary.get("current_tool"), 60)
        if tool:
            parts.append(f"כלי נוכחי: {tool}.")
        step = _step_text(summary)
        if step:
            parts.append(step)
        activity = _activity_text(summary)
        if activity:
            parts.append(activity)
        workers = _workers_text(_delegation_rows(agent), session_key)
        if workers:
            parts.append(workers)
        return " ".join(parts) if parts else None
    except Exception as exc:
        logger.warning("whatsapp-receipt-acks: status unavailable (%s)", type(exc).__name__)
        return None


def _plain_text(event) -> bool:
    kind = getattr(event, "message_type", "text")
    return getattr(kind, "value", kind) == "text" and not any(
        getattr(event, field, None)
        for field in ("media_urls", "media_types", "media_filenames", "attachments")
    )


async def _send(adapter, chat_id: str, text: str, status_key=None) -> bool:
    try:
        result = await adapter.send(chat_id, text)
        if getattr(result, "success", False) is True:
            if status_key:
                _last_status_ack[status_key] = time.monotonic()
            return True
        logger.warning("whatsapp-receipt-acks: send unconfirmed")
    except Exception as exc:  # never let an ack failure matter
        logger.warning("whatsapp-receipt-acks: send failed (%s)", type(exc).__name__)
    return False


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
        adapter = gateway._delivery_adapter_for(source)
        if adapter is None:
            return None
        now = time.monotonic()
        reply = START_TEXT
        status_key = None
        if busy:
            age = now - _last_status_ack.get(session_key, float("-inf"))
            if _plain_text(event) and _is_status_query(text):
                # Consume only after a confirmed answer, including during a burst.
                if age >= QUEUED_DEBOUNCE_SECONDS:
                    reply = _busy_status(gateway, session_key) or STATUS_UNAVAILABLE
                    if not await asyncio.wait_for(
                        _send(adapter, chat_id, reply, session_key), timeout=STATUS_SEND_TIMEOUT
                    ):
                        return None
                return {"action": "skip", "reason": "status-query"}

            if now - _last_queued_ack.get(session_key, float("-inf")) < QUEUED_DEBOUNCE_SECONDS:
                return None
            _last_queued_ack[session_key] = now
            status = _busy_status(gateway, session_key) if age >= STATUS_THROTTLE_SECONDS else None
            reply = f"{status}\n{QUEUED_TEXT}" if status else QUEUED_TEXT
            status_key = session_key if status else None
        task = asyncio.create_task(_send(adapter, chat_id, reply, status_key))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception as exc:
        logger.warning("whatsapp-receipt-acks: skipped (%s)", type(exc).__name__)
    return None


def register(ctx):
    ctx.register_hook("pre_gateway_dispatch", on_dispatch)
    logger.info("whatsapp-receipt-acks registered")
