"""WhatsApp receipt acks: one short message when Hermes picks up a task, and a
live status when a message arrives while Hermes is busy (queue mode).

An admitted long request can enter Hermes Kanban. Explicit /bg stays native.
Only a confirmed status answer consumes a question.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter, deque
from contextlib import closing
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
# Bind the preflight to the admitted event without retaining chat IDs or text.
_candidates: deque[tuple[str, str]] = deque(maxlen=512)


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
    """Check details omitted from the post-admission snapshot. Never launch here."""
    message_id = getattr(event, "message_id", None)
    if (not message_id or not session_key or not getattr(event, "allow_gateway_control", False)
            or getattr(event.source, "profile_route_rejected", False)
            or getattr(event.source, "is_bot", False) or getattr(event.source, "profile", None)
            or getattr(event, "reply_to_message_id", None) or getattr(event, "reply_to_text", None)
            or getattr(event, "prompt_response", None) or not _plain_text(event)
            or not _likely_long(text)):
        return None
    if (busy or getattr(gateway, "_kanban_notifier_profile", "default") != "default"
            or not callable(getattr(gateway, "_handle_background_command", None))):
        return None
    access = getattr(gateway, "_slash_access_reply", None)
    if not callable(access) or await access(event.source, "bg", text) is not None:
        return None
    if await access(event.source, "kanban", "create") is not None:
        return None
    _candidates.append(_candidate(session_key, message_id, text, event.source.chat_id))
    return True


def _candidate(session_key, message_id, text, chat_id):
    key = "wa-bg-" + hashlib.sha256(f"{session_key}\0{message_id}".encode()).hexdigest()
    return key, hashlib.sha256(f"{chat_id}\0{text.strip()}".encode()).hexdigest()


def _owner(session_key):
    return "wa-auto-" + hashlib.sha256(session_key.encode()).hexdigest()


def _enqueue(session_key, source, text, key):
    from hermes_cli import kanban_db as kb
    from hermes_cli.config import load_config
    from hermes_cli.kanban_db_connect import connect_closing

    cfg = load_config()
    board = cfg.get("kanban", {})
    if (not board.get("dispatch_in_gateway", True) or not board.get("notify_in_gateway", True)
            or not board.get("auto_subscribe_on_create", True)
            or cfg.get("approvals", {}).get("single_query_mode", "deny") != "deny"):
        return None
    owner = _owner(session_key)
    with connect_closing(board="default") as conn:
        conn.execute("PRAGMA busy_timeout=2000")
        # A redelivery after completion must not fall through to a new chat turn,
        # even if the commitment has since closed. Include archived cards.
        exists = "SELECT 1 FROM tasks WHERE idempotency_key=?"
        if conn.execute(exists, (key,)).fetchone():
            return False
        cid = _capture_request(text, key)
        if not cid:
            return None
        prompt = (
            f"[Existing commitment {cid}] Continue this request in this workspace. "
            "On retry inspect prior files and comments first. Never repeat side effects. "
            "Preserve approvals. Block if uncertain. Do not delegate or send a message. "
            "Use kanban_complete with a short first-line answer and attach longer results "
            "as artifacts. Do not close the commitment.\n" + text
        )
        with kb.write_txn(conn):
            # Native create_task checks idempotency before its own transaction.
            # Serialize that check and the subscription with dispatcher claims.
            if conn.execute(exists, (key,)).fetchone():
                return False
            tid = kb.create_task(
                conn, title="WhatsApp background request", body=prompt, created_by=owner,
                assignee="default", workspace_kind="scratch", board="default", idempotency_key=key,
            )
            # add_notify_sub opens a non-nestable transaction. Seed its cursor
            # here so a crash can never leave a runnable card without a reply route.
            conn.execute(
                """INSERT INTO kanban_notify_subs
                   (task_id, platform, chat_id, thread_id, user_id, user_id_alt, chat_type,
                    notifier_profile, delivery_mode, created_at, last_event_id)
                   VALUES (?, 'whatsapp', ?, ?, ?, ?, 'dm', 'default', 'notify', ?,
                           (SELECT COALESCE(MAX(id),0) FROM task_events WHERE task_id=?))""",
                (tid, source["chat_id"], source.get("thread_id") or "", source.get("user_id"),
                 source.get("user_id_alt"), int(time.time()), tid),
            )
        return True


async def after_admission(*, session_key, platform, source, message_id, text, **_):
    if platform != "whatsapp" or not session_key or not message_id or not source.get("chat_id"):
        return None
    if source.get("profile") or source.get("chat_type", "dm") != "dm":
        return None
    candidate = _candidate(session_key, message_id, text, source["chat_id"])
    try:
        _candidates.remove(candidate)
    except ValueError:
        return None
    try:
        created = await asyncio.to_thread(_enqueue, session_key, source, text, candidate[0])
    except Exception as exc:
        logger.warning("whatsapp-receipt-acks: intake unavailable (%s)", type(exc).__name__)
        return None
    if created is None:
        return None
    if not created:
        return {"action": "handled"}
    return {"action": "handled", "reply": "הבקשה נשמרה בתור הרקע. אפשר להמשיך לדבר איתי כאן."}


def _job_status(session_key):
    """Read durable execution state, never prompt text or other chats' activity."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _worker_alive

    path = kb.kanban_db_path(board="default")
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        rows = conn.execute(
            """SELECT t.status, t.consecutive_failures, r.worker_pid, r.worker_started_at,
                      t.claim_expires
               FROM tasks t LEFT JOIN task_runs r ON r.id=t.current_run_id
               WHERE t.created_by=? AND t.idempotency_key LIKE 'wa-bg-%'
                 AND t.status!='archived' ORDER BY t.created_at DESC, t.rowid DESC""",
            (_owner(session_key),),
        ).fetchall()
    counts = Counter()
    for state, failures, pid, fingerprint, expires in rows:
        if state == "done":
            continue
        label = {"ready": "בתור", "todo": "ממתינות", "blocked": "חסומות",
                 "triage": "לבדיקה", "review": "בבדיקה"}.get(state, "מצב לא ידוע")
        if state == "running":
            label = "בהפעלה" if not pid else "פעילות"
            if (not pid and expires and expires <= time.time()) or (pid and not _worker_alive(pid, fingerprint)):
                label = "ממתינות להתאוששות"
        elif state == "ready" and failures:
            label = "בתור לניסיון חוזר"
        counts[label] += 1
    if counts:
        return "משימות רקע בשיחה הזו — " + ", ".join(f"{k}: {v}" for k, v in counts.items()) + "."
    if rows:
        return "משימת הרקע האחרונה בשיחה הזו הסתיימה."
    return None


async def _status(gateway, session_key, busy):
    foreground = _busy_status(gateway, session_key) if busy else None
    try:
        background = await asyncio.to_thread(_job_status, session_key)
    except ImportError:
        background = None if busy else "לא הצלחתי לאמת את מצב משימות הרקע."
    except Exception:
        background = "לא הצלחתי לאמת את מצב משימות הרקע."
    if not busy and not background:
        return "לא מצאתי משימת רקע אוטומטית בשיחה הזו."
    return "\n".join(filter(None, (foreground, background))) or None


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
            return None  # Only post_gateway_admission can create the card.
        now = time.monotonic()
        reply = START_TEXT
        status_key = None
        age = now - _last_status_ack.get(session_key, float("-inf"))
        if _plain_text(event) and _is_status_query(text):
            if age < QUEUED_DEBOUNCE_SECONDS:
                return {"action": "skip", "reason": "status-query"}
            status = await _status(gateway, session_key, busy)
            if busy and not status:
                status = STATUS_UNAVAILABLE
            if status:
                if not await asyncio.wait_for(
                    _send(adapter, chat_id, status, session_key), timeout=STATUS_SEND_TIMEOUT
                ):
                    return None
                return {"action": "skip", "reason": "status-query"}

        if busy:
            if now - _last_queued_ack.get(session_key, float("-inf")) < QUEUED_DEBOUNCE_SECONDS:
                return None
            _last_queued_ack[session_key] = now
            status = await _status(gateway, session_key, busy) if age >= STATUS_THROTTLE_SECONDS else None
            reply = f"{status}\n{QUEUED_TEXT}" if status else QUEUED_TEXT
            status_key = session_key if status else None
        task = asyncio.create_task(_send(adapter, chat_id, reply, status_key))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception as exc:
        logger.warning("whatsapp-receipt-acks: skipped (%s)", type(exc).__name__)
    return None


def guard_retry(*, tool_name="", **_):
    """Fence effects across attempts, including crashes during an unconfirmed call."""
    tid = os.environ.get("HERMES_KANBAN_TASK")
    if not tid or not os.environ.get("HERMES_KANBAN_DB"):
        return None
    if tool_name in {"kanban_show", "kanban_block", "kanban_complete", "kanban_heartbeat",
                     "read_file", "search_files", "web_search", "web_extract", "skill_view"}:
        return None
    try:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            conn.execute("PRAGMA busy_timeout=2000")
            task = kb.get_task(conn, tid)
            if task and not (task.created_by or "").startswith("wa-auto-"):
                return None
            with kb.write_txn(conn):
                task = kb.get_task(conn, tid)
                run_id = int(os.environ["HERMES_KANBAN_RUN_ID"])
                if (not task or task.status != "running" or task.current_run_id != run_id
                        or not task.claim_lock or task.claim_lock != os.getenv("HERMES_KANBAN_CLAIM_LOCK")):
                    return {"action": "block", "message": "This attempt no longer owns the task."}
                if tool_name in {"send_message", "delegate_task", "kanban_create", "cronjob"}:
                    return {"action": "block", "message": "Use the existing card and its reply route."}
                prior = conn.execute(
                    "SELECT run_id FROM task_events WHERE task_id=? AND kind='wa_effect' LIMIT 1",
                    (tid,),
                ).fetchone()
                if not prior:
                    kb._append_event(conn, tid, "wa_effect", run_id=run_id)
                elif prior[0] != run_id:
                    return {"action": "block", "message": (
                        "Earlier attempt may have changed state. Inspect saved work. "
                        "Complete from evidence or use kanban_block for operator review."
                    )}
    except Exception as exc:
        logger.warning("whatsapp-receipt-acks: uncertain claim (%s)", type(exc).__name__)
        return {"action": "block", "message": "Cannot verify the worker claim."}
    return None


def request_priority(*, request, base_url="", platform="", session_id="", **_):
    """Use the router's existing queue. No identifiers or foreign endpoints."""
    if str(base_url).rstrip("/") not in {
        f"http://{host}:9000/harnesses/hermes{connection}/v1"
        for host in ("127.0.0.1", "localhost") for connection in ("", "/default")
    }:
        return None
    # Managed Kanban workers run with platform=cli in their own process.
    source = str(getattr(platform, "value", platform)).lower()
    if (os.environ.get("HERMES_KANBAN_TASK") or str(session_id).startswith("bg_")
            or source in {"cron", "kanban", "subagent", "background", "worker"}):
        priority = "low"
    elif source == "whatsapp":
        priority = "high"
    else:
        return None
    headers = {k: v for k, v in (request.get("extra_headers") or {}).items() if k.lower() != "x-priority"}
    return {"request": {**request, "extra_headers": {**headers, "X-Priority": priority}}}


def register(ctx):
    ctx.register_middleware("llm_request", request_priority)
    ctx.register_hook("pre_gateway_dispatch", on_dispatch)
    ctx.register_hook("post_gateway_admission", after_admission)
    ctx.register_hook("pre_tool_call", guard_retry)
    logger.info("whatsapp-receipt-acks registered")
