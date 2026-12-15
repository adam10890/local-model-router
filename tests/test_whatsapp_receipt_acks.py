"""The WhatsApp receipt plugin with a fake Hermes gateway. No Hermes, no network."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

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

_SKIP = {"action": "skip", "reason": "status-query"}


class Adapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text):
        self.sent.append((chat_id, text))
        return SimpleNamespace(success=True)


class _Background:
    def __init__(self, rows, boom=False):
        self.rows = rows
        self.boom = boom

    def list_async_delegations(self):
        if self.boom:
            raise RuntimeError("delegations moved")
        return self.rows


class FakeAgent:
    def __init__(self, summary=None, delegations=None, *, boom=False, bad_summary=False):
        self.summary = summary if summary is not None else {}
        self.boom = boom
        self.bad_summary = bad_summary
        if delegations is not None or boom:
            self.subagents = SimpleNamespace(background=_Background(delegations or [], boom=boom))

    def get_activity_summary(self):
        if self.bad_summary:
            raise RuntimeError("summary moved")
        return self.summary


class Gateway:
    def __init__(self, *, busy=False, authorized=True, agent=None, started_ts=0.0, peek_boom=False):
        self.busy = busy
        self.authorized = authorized
        self.adapter = Adapter()
        self.agent = agent
        self.started_ts = started_ts
        self.peek_boom = peek_boom
        self.seen_key = None

    def _is_user_authorized_for_source(self, source):
        return self.authorized

    def _session_key_for_source(self, source):
        return f"wa:{source.chat_id}"

    def _is_session_running(self, key):
        return self.busy

    def _delivery_adapter_for(self, source):
        return self.adapter

    async def _slash_access_reply(self, source, command, text):
        assert command == "bg"
        return None

    async def _handle_background_command(self, event):
        raise AssertionError("only Hermes can dispatch a rewritten command")

    def _peek_session_state(self, key):
        self.seen_key = key
        if self.peek_boom:
            raise RuntimeError("private API moved")
        turn = SimpleNamespace(agent=self.agent, started_ts=self.started_ts)
        return SimpleNamespace(turn=turn)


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


@pytest.fixture(autouse=True)
def _clear_receipt_clocks():
    acks._last_queued_ack.clear()
    acks._last_status_ack.clear()
    acks._background_keys.clear()
    yield
    acks._last_queued_ack.clear()
    acks._last_status_ack.clear()


def _summary(**extra):
    summary = {
        "current_tool": "web_search",
        "api_call_count": 12,
        "max_iterations": 90,
        "last_activity_description": "מחפש תשובה",
        "seconds_since_activity": 8,
    }
    summary.update(extra)
    return summary


def _busy(monkeypatch, *, agent=None, started_ago=4 * 60, wall=5_000.0, **gateway):
    monkeypatch.setattr(acks.time, "time", lambda: wall)
    if agent is None:
        agent = FakeAgent(summary=_summary(), delegations=[])
    return Gateway(busy=True, agent=agent, started_ts=wall - started_ago, **gateway)


def test_idle_start_busy_queued_and_never_changes_dispatch():
    idle = Gateway()
    assert _run(idle, _event()) == [None]
    assert idle.adapter.sent == [("c1", acks.START_TEXT)]

    busy = Gateway(busy=True)
    # Two texts inside the debounce window get one queued receipt.
    assert _run(busy, _event("a"), _event("b")) == [None, None]
    assert busy.adapter.sent == [("c1", acks.QUEUED_TEXT)]


def test_unauthorized_commands_groups_and_other_platforms_are_silent():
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


def test_busy_status_reports_elapsed_tool_step_and_activity(monkeypatch):
    gateway = _busy(monkeypatch)
    assert _run(gateway, _event("תוסיף בדיקה")) == [None]
    assert gateway.seen_key == "wa:c1"
    text = gateway.adapter.sent[0][1]
    assert "עובד כבר 4 דק׳." in text
    assert "כלי נוכחי: web_search." in text
    assert "שלב 12/90." in text
    assert "פעילות אחרונה לפני 8 שנ׳: מחפש תשובה." in text
    assert "עובדי רקע" not in text
    assert text.endswith(acks.QUEUED_TEXT)


def test_pending_sentinel_says_it_is_starting(monkeypatch):
    gateway = _busy(monkeypatch, agent=object())
    assert _run(gateway, _event("היי")) == [None]
    assert gateway.adapter.sent == [("c1", f"מתחיל עכשיו.\n{acks.QUEUED_TEXT}")]


def test_missing_apis_and_exceptions_fall_back_to_queued_text(monkeypatch):
    monkeypatch.setattr(acks.time, "monotonic", lambda: 10.0)
    hidden = Gateway(busy=True)
    hidden._peek_session_state = None
    assert _run(hidden, _event("א")) == [None]
    assert hidden.adapter.sent == [("c1", acks.QUEUED_TEXT)]

    acks._last_queued_ack.clear()
    hidden.adapter.sent.clear()
    assert _run(hidden, _event("מה המצב?", chat="c1b")) == [_SKIP]
    assert hidden.adapter.sent == [("c1b", acks.STATUS_UNAVAILABLE)]
    assert acks.QUEUED_TEXT not in hidden.adapter.sent[0][1]

    acks._last_queued_ack.clear()
    peek_boom = Gateway(busy=True, peek_boom=True)
    assert _run(peek_boom, _event("ב", chat="c2")) == [None]
    assert peek_boom.adapter.sent == [("c2", acks.QUEUED_TEXT)]

    acks._last_queued_ack.clear()
    bad = _busy(monkeypatch, agent=FakeAgent(bad_summary=True))
    assert _run(bad, _event("ג", chat="c3")) == [None]
    assert bad.adapter.sent == [("c3", acks.QUEUED_TEXT)]

    acks._last_queued_ack.clear()
    blown = _busy(monkeypatch, agent=FakeAgent(summary=_summary(), boom=True))
    assert _run(blown, _event("ד", chat="c4")) == [None]
    assert blown.adapter.sent == [("c4", acks.QUEUED_TEXT)]


def test_running_delegations_list_their_tools(monkeypatch):
    rows = [
        {"status": "running", "children_activity": [{"current_tool": "terminal"}, {"current_tool": None}]},
        {"status": "done", "current_tool": "old_tool"},
        {"status": "stalling", "children_activity": [{"current_tool": "web_search"}]},
        {"status": "running"},
    ]
    for row in rows:
        row["session_key"] = "wa:c1"
    rows.extend([
        {"session_key": "wa:other", "status": "running", "current_tool": "private_tool"},
        {"status": "running", "current_tool": "unknown_owner"},
    ])
    gateway = _busy(monkeypatch, agent=FakeAgent(summary=_summary(), delegations=rows))
    assert _run(gateway, _event("רקע")) == [None]
    text = gateway.adapter.sent[0][1]
    assert "עובדי רקע: 3 (terminal, web_search)." in text
    assert "old_tool" not in text
    assert "private_tool" not in text and "unknown_owner" not in text


def test_delegations_come_from_the_module_when_the_agent_has_none(monkeypatch):
    module = SimpleNamespace(
        list_async_delegations=lambda: [
            {"session_key": "wa:c1", "status": "running", "children_activity": [{"current_tool": "browser"}]},
            {"session_key": "wa:other", "status": "running", "current_tool": "unrelated"},
        ]
    )
    monkeypatch.setitem(sys.modules, "agent", SimpleNamespace(__path__=[]))
    monkeypatch.setitem(sys.modules, "agent.subagents", SimpleNamespace(__path__=[]))
    monkeypatch.setitem(sys.modules, "agent.subagents.background", module)
    gateway = _busy(monkeypatch, agent=FakeAgent(summary=_summary()))
    assert _run(gateway, _event("מודול")) == [None]
    assert "עובדי רקע: 1 (browser)." in gateway.adapter.sent[0][1]
    assert "unrelated" not in gateway.adapter.sent[0][1]


@pytest.mark.parametrize("field,value", [
    ("media_urls", ["document"]), ("media_types", ["image/png"]),
    ("message_type", SimpleNamespace(value="photo")), ("attachments", ["file"]),
])
def test_status_caption_stays_queued(monkeypatch, field, value):
    gateway = _busy(monkeypatch)
    event = _event("סטטוס")
    setattr(event, field, value)
    assert _run(gateway, event) == [None]
    assert gateway.adapter.sent[0][1].endswith(acks.QUEUED_TEXT)


@pytest.mark.parametrize("failure", ["absent", "refused", "unknown", "raised", "timeout"])
def test_status_requires_confirmed_delivery_and_can_retry(monkeypatch, failure):
    gateway = _busy(monkeypatch)

    async def send(*_args):
        if failure == "raised":
            raise OSError("transport")
        if failure == "timeout":
            await asyncio.Event().wait()
        return None if failure == "unknown" else SimpleNamespace(success=False)

    monkeypatch.setattr(acks, "STATUS_SEND_TIMEOUT", 0.05)
    gateway.adapter = None if failure == "absent" else SimpleNamespace(send=send)
    assert _run(gateway, _event("status")) == [None]
    gateway.adapter = Adapter()
    assert _run(gateway, _event("status")) == [_SKIP]
    assert len(gateway.adapter.sent) == 1


def test_unconfirmed_receipt_does_not_swallow_a_status_question(monkeypatch):
    gateway = _busy(monkeypatch)
    assert _run(gateway, _event("work"), _event("status")) == [None, _SKIP]
    assert any(acks.QUEUED_TEXT not in text for _, text in gateway.adapter.sent)


def test_debounce_and_status_throttle(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(acks.time, "monotonic", lambda: clock["now"])
    gateway = _busy(monkeypatch)

    assert _run(gateway, _event("one"), _event("two")) == [None, None]
    assert len(gateway.adapter.sent) == 1
    assert "web_search" in gateway.adapter.sent[0][1]

    clock["now"] = 1002.0
    assert _run(gateway, _event("three")) == [None]
    assert gateway.adapter.sent[-1] == ("c1", acks.QUEUED_TEXT)

    clock["now"] = 1032.0
    assert _run(gateway, _event("four")) == [None]
    assert "שלב 12/90." in gateway.adapter.sent[-1][1]
    assert gateway.adapter.sent[-1][1].endswith(acks.QUEUED_TEXT)


def test_status_query_is_answered_and_not_queued(monkeypatch):
    gateway = _busy(monkeypatch)
    phrases = ("מה המצב?", "מה קורה", "סטטוס", "עדכון", "איפה אתה עומד", "Status")
    for index, phrase in enumerate(phrases):
        acks._last_queued_ack.clear()
        acks._last_status_ack.clear()
        gateway.adapter.sent.clear()
        event = _event(phrase, chat=f"q{index}")
        assert _run(gateway, event) == [_SKIP]
        text = gateway.adapter.sent[0][1]
        assert "web_search" in text
        assert acks.QUEUED_TEXT not in text

    acks._last_queued_ack.clear()
    acks._last_status_ack.clear()
    gateway.adapter.sent.clear()
    assert _run(gateway, _event("מה המצב עם הקובץ", chat="long")) == [None]
    assert gateway.adapter.sent[0][1].endswith(acks.QUEUED_TEXT)


def test_status_query_inside_debounce_is_skipped_without_a_second_bubble(monkeypatch):
    clock = {"now": 2000.0}
    monkeypatch.setattr(acks.time, "monotonic", lambda: clock["now"])
    gateway = _busy(monkeypatch)
    assert _run(gateway, _event("עבודה")) == [None]
    clock["now"] = 2000.4
    assert _run(gateway, _event("מה המצב?")) == [_SKIP]
    assert len(gateway.adapter.sent) == 1


def test_repeated_status_query_still_gets_a_fresh_status(monkeypatch):
    clock = {"now": 3000.0}
    monkeypatch.setattr(acks.time, "monotonic", lambda: clock["now"])
    gateway = _busy(monkeypatch)
    assert _run(gateway, _event("מה המצב?")) == [_SKIP]
    clock["now"] = 3010.0
    assert _run(gateway, _event("status")) == [_SKIP]
    assert len(gateway.adapter.sent) == 2
    assert all(acks.QUEUED_TEXT not in text for _, text in gateway.adapter.sent)


def test_idle_status_question_is_unchanged():
    gateway = Gateway()
    assert _run(gateway, _event("מה המצב?")) == [None]
    assert gateway.adapter.sent == [("c1", acks.START_TEXT)]


def test_less_than_a_minute_and_unbounded_step(monkeypatch):
    agent = FakeAgent(
        summary=_summary(api_call_count=3, max_iterations=sys.maxsize, current_tool=""),
        delegations=[],
    )
    gateway = _busy(monkeypatch, agent=agent, started_ago=20)
    assert _run(gateway, _event("קצר")) == [None]
    text = gateway.adapter.sent[0][1]
    assert "עובד כבר פחות מדקה." in text
    assert "שלב 3." in text
    assert "כלי נוכחי" not in text


def _request(text="Research three database engines and compare benchmarks"):
    event = _event(text)
    event.message_id = "demo"
    event.allow_gateway_control = True
    return event


@pytest.mark.parametrize("text", [
    "תעשה לי מחקר על גיבוי קבצים מקומי",
    "תיצור לי סרטון על עצים",
    "Build a website for a fictional library",
    "Check all stages in 3 steps",
    "Run the benchmark for 3 minutes",
    "תבדוק את התהליך במשך 5 דקות",
    "1. Compare storage options\n2. Read the specs\n3. Write a report",
])
def test_idle_long_work_is_rewritten_once_after_verified_capture(monkeypatch, text):
    captured = []

    def capture(task, key):
        captured.append((task, key))
        return "demo-id"

    monkeypatch.setattr(acks, "_capture_request", capture)
    gateway = Gateway()
    first, replay = _run(gateway, _request(text), _request(text))
    assert first["action"] == "rewrite"
    assert first["text"].startswith("/bg ") and first["text"].endswith(text)
    assert "demo-id" in first["text"] and len(captured) == 1
    assert captured[0][0] == text and captured[0][1].startswith("wa-bg-")
    assert replay["action"] == "skip"
    assert not gateway.adapter.sent


@pytest.mark.parametrize("text", [
    "Check results in 2 steps", "Run the check for 2 minutes",
    "Check logs from the last 10 minutes", "תבדוק את זה במשך 5 דקות",
    "Research this again", "What is research?", "מה המצב?",
    "Research three options but do not run in the background",
    "תעשה מחקר על אחסון אבל לא ברקע",
    "1. Red\n2. Green\n3. Blue", "/bg research a topic", "/agents", "/btw hello",
    "/approve", "/new", "/status", "/stop",
])
def test_short_followups_and_explicit_commands_are_untouched(monkeypatch, text):
    monkeypatch.setattr(acks, "_capture_request", lambda *_: pytest.fail("unexpected capture"))
    gateway = Gateway()
    assert _run(gateway, _request(text)) == [None]
    assert len(gateway.adapter.sent) == (0 if text.startswith("/") else 1)


@pytest.mark.parametrize("case", [
    "internal", "group", "busy", "unauthorized", "reply", "photo", "bot", "profile",
    "literal", "no_id", "no_bg", "denied", "no_adapter",
])
def test_background_admission_guards(monkeypatch, case):
    gateway = Gateway(busy=case == "busy", authorized=case != "unauthorized")
    event = _request()
    monkeypatch.setattr(acks, "_capture_request", lambda *_: pytest.fail("unexpected capture"))
    if case == "internal":
        event.internal = True
    elif case == "group":
        event.source.chat_type = "group"
    elif case == "reply":
        event.reply_to_message_id = "prior"
    elif case == "photo":
        event.media_urls = ["photo"]
    elif case == "bot":
        event.source.is_bot = True
    elif case == "profile":
        event.source.profile = "other"
    elif case == "literal":
        event.allow_gateway_control = False
    elif case == "no_id":
        event.message_id = None
    elif case == "no_bg":
        gateway._handle_background_command = None
    elif case == "denied":
        async def denied(*_args):
            return "denied"
        gateway._slash_access_reply = denied
    elif case == "no_adapter":
        gateway.adapter = None
    assert _run(gateway, event) == [None]


def test_slow_capture_does_not_block_chat_or_duplicate_work(monkeypatch):
    import threading

    started = threading.Event()
    release = threading.Event()
    calls = []

    def capture(task, key):
        calls.append(key)
        started.set()
        assert release.wait(timeout=5)
        return "demo-id"

    monkeypatch.setattr(acks, "_capture_request", capture)
    gateway = Gateway()

    async def check():
        work = asyncio.create_task(acks.on_dispatch(_request(), gateway))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert not work.done()
            assert await acks.on_dispatch(_event("/agents"), gateway) is None
            assert await acks.on_dispatch(_event("מה המצב?"), gateway) is None
            assert (await acks.on_dispatch(_request(), gateway))["action"] == "skip"
        finally:
            release.set()
        assert (await work)["action"] == "rewrite"
        assert len(calls) == 1

    asyncio.run(check())


def test_failed_tracker_keeps_normal_dispatch(monkeypatch):
    gateway = Gateway()
    monkeypatch.setattr(acks, "_capture_request", lambda *_: None)
    assert _run(gateway, _request()) == [None]
    assert gateway.adapter.sent == [("c1", acks.START_TEXT)]
    assert not acks._background_keys


def test_tracker_checks_receipt_key_and_keeps_text_off_argv(tmp_path, monkeypatch):
    tracker = tmp_path / "cli.py"
    tracker.write_text(
        "import json,sys\n"
        "assert sys.argv[1:3] == ['add', '--idempotency-key']\n"
        "assert sys.argv[4:] == ['--title', 'synthetic text']\n"
        "print(json.dumps(dict(ok=True, verified=True, idempotency_key='demo-key', "
        "commitment_id='demo-id', status='planned')))\n", encoding="utf-8"
    )
    monkeypatch.setenv("MAAKAV_PY", str(tracker))
    run = acks.subprocess.run

    def checked(argv, **kwargs):
        assert "synthetic" not in str(argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(acks.subprocess, "run", checked)
    assert acks._capture_request("synthetic text", "demo-key") == "demo-id"
    assert acks._capture_request("synthetic text", "different-key") is None
