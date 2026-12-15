"""WhatsApp receipt acks: one short message when Hermes picks up a task, and a
live status when a message arrives while Hermes is busy (queue mode).

An idle, self-contained long request can enter Hermes' native /bg command.
Only a confirmed busy status answer consumes a question.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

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

# An estimate at admission. Never restart a foreground turn after tool effects.
_LONG_TASK = re.compile(
    r"^(?:(?:please|בבקשה)\s+)?(?:"
    r"(?:research|investigate|conduct (?:a )?(?:study|research)|do (?:a )?(?:deep )?research|"
    r"תחקור|חקור|(?:תעשה|תבצע|ערוך|בצע|עשה|תערוך) (?:לי )?מחקר|תבדוק לעומק)|"
    r"(?:build|implement|refactor|create|produce|render|תבנה|תממש|תיצור|תפיק|צור|בנה) "
    r"(?:לי )?(?:(?:a|an|the) )?(?:video|application|app|website|pipeline|multi-file|"
    r"סרטון|סרט|אתר|מערכת|אפליקציה))\s+\S", re.I
)
_ESTIMATE = re.compile(
    r"(?:\b(?:for|in|takes?|במשך|למשך)\s+|\bב[- ]?)(\d{1,5})\s*"
    r"(?:tool steps?|steps?|minutes?|mins?|שלבים|צעדים|דקות)\b", re.I
)
_FOLLOW_UP = re.compile(
    r"\b(?:this|that|these|it|previous|above|continue|again|foreground|in chat|"
    r"(?:do not|don't|avoid|without)\b[^\n]*\bbackground|"
    r"זה|זאת|הזה|הזאת|הקודם|הקודמת|שוב|תמשיך|כמו קודם|אותו|אותה|"
    r"(?:לא|בלי|אל)\b[^\n]*\bב?רקע|בשיחה הנוכחית)\b", re.I
)
# Coalesce recent duplicate callbacks without retaining chat IDs or text.
_background_keys: deque[str] = deque(maxlen=512)


def _likely_long(text: str) -> bool:
    if _FOLLOW_UP.search(text) or text.startswith(("/", ">", "_", "`")):
        return False
    if _LONG_TASK.match(text):
        return True
    steps = re.findall(r"(?m)^\s*(\d+)[.)]\s+\S", text)
    if steps[:3] == ["1", "2", "3"] and re.search(
        r"(?im)^\s*1[.)]\s+(?:check|compare|build|test|run|find|read|research|"
        r"תבדוק|תשווה|תבנה|תריץ|תמצא|תקרא|תחקור|תעשה|תכין|בדוק|השווה)\s", text
    ):
        return True
    return bool(
        re.match(r"^(?:please |בבקשה )?(?:run|build|implement|check|test|analyze|compare|"
                 r"תבצע|תבדוק|תנתח|תשווה|תריץ|תעשה|תכין|תבנה|בדוק|השווה)\s+", text, re.I)
        and any(int(n) > 2 for n in _ESTIMATE.findall(text))
    )


def _capture_request(text: str, key: str) -> str | None:
    """Use the dashboard's verified add command. Keep message text off argv."""
    home = Path(__file__).resolve().parents[2]  # <home>/plugins/<name>/__init__.py
    cli = Path(os.environ.get("MAAKAV_PY") or home / "skills/personal-dashboard/scripts/maakav.py")
    if not cli.is_file():
        return None
    result = subprocess.run(
        [sys.executable, "-I", "-c",
         "import runpy,sys; sys.argv=sys.argv[1:]+['--title',sys.stdin.buffer.read().decode('utf-8')];"
         "runpy.run_path(sys.argv[0],run_name='__main__')",
         str(cli), "add", "--idempotency-key", key],
        input=" ".join(text.split())[:160].encode("utf-8"), capture_output=True, timeout=10,
    )
    if result.returncode:
        return None
    receipt = json.loads(result.stdout)
    if not isinstance(receipt, dict):
        return None
    cid = receipt.get("commitment_id")
    if (receipt.get("ok") is True and receipt.get("verified") is True
            and receipt.get("status") in {"planned", "active", "in_progress", "partially_completed"}
            and receipt.get("idempotency_key") == key and isinstance(cid, str)
            and re.fullmatch(r"[\w-]+", cid)):
        return cid
    return None


async def _background_route(event, gateway, session_key, text, busy):
    """Rewrite once through normal command authorization, never spawn here."""
    message_id = getattr(event, "message_id", None)
    if (not message_id or not session_key or not getattr(event, "allow_gateway_control", False)
            or getattr(event.source, "profile_route_rejected", False)
            or getattr(event.source, "is_bot", False) or getattr(event.source, "profile", None)
            or getattr(event, "reply_to_message_id", None) or getattr(event, "reply_to_text", None)
            or getattr(event, "prompt_response", None) or not _plain_text(event)
            or not _likely_long(text)):
        return None
    key = "wa-bg-" + hashlib.sha256(f"{session_key}\0{message_id}".encode()).hexdigest()
    if key in _background_keys:
        return {"action": "skip", "reason": "duplicate-background-message"}
    if busy or not callable(getattr(gateway, "_handle_background_command", None)):
        return None
    access = getattr(gateway, "_slash_access_reply", None)
    if not callable(access) or await access(event.source, "bg", text) is not None:
        return None
    if key in _background_keys:
        return {"action": "skip", "reason": "duplicate-background-message"}
    _background_keys.append(key)
    cid = None
    try:
        cid = await asyncio.to_thread(_capture_request, text, key)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    finally:
        if not cid and key in _background_keys:
            _background_keys.remove(key)
    if not cid:
        logger.warning("whatsapp-receipt-acks: unverified commitment, keeping normal dispatch")
        return None
    prompt = (
        f"[Existing commitment {cid}] Work on this request here. Do not launch a second job "
        "or send a separate reply. Preserve all approval requirements. Return the result here.\n"
        + text
    )
    return {"action": "rewrite", "text": "/bg " + prompt}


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
        route = await _background_route(event, gateway, session_key, text, busy)
        if route:
            return route  # /bg supplies both the launch acknowledgement and final answer.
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
