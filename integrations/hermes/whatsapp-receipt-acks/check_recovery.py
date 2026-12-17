"""Run with Hermes' Python. Temporary profile, real dispatcher, synthetic worker and chat."""
import asyncio
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch


def run_phase(root, phase):
    from gateway.config import Platform
    from gateway.kanban_watchers import GatewayKanbanWatchersMixin
    from gateway.kanban_watchers_notifier import _KanbanNotification, _notifier_collect
    from gateway.platforms.event import MessageEvent
    from gateway.run_inbound_hooks import GatewayInboundHooksMixin
    from gateway.session import SessionSource
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_db_notify
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.middleware import apply_llm_request_middleware
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest, get_pre_tool_call_block_message

    assert kb.kanban_db_path(board="default").resolve().is_relative_to(root)
    assert kb.workspaces_root(board="default").resolve().is_relative_to(root)
    spec = importlib.util.spec_from_file_location("receipts", Path(__file__).with_name("__init__.py"))
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    manager = PluginManager()
    ctx = PluginContext(PluginManifest(name="whatsapp-receipt-acks"), manager)
    plugin.register(ctx)
    manager._publish_staged_registrations(ctx)
    # Only load this plugin, never the operator's environment or a real adapter.
    patch("hermes_cli.plugins._delivery_manager", return_value=manager).start()
    plugin._capture_request = lambda text, key: "synthetic-commitment"
    key = "synthetic-session"

    sent = []

    class Gateway(GatewayInboundHooksMixin, GatewayKanbanWatchersMixin):
        adapters = {Platform.WHATSAPP: object()}
        _authorization_adapter = lambda self, *_: self
        _owns_kanban_dispatcher_lock = lambda self: True
        config = SimpleNamespace(multiplex_profiles=False)

        async def send(self, chat_id, text, **_):
            sent.append((chat_id, text))
            return SimpleNamespace(success=True)

        async def _deliver_kanban_artifacts(self, **_):
            pass

        _handle_background_command = lambda *_: None
        _is_user_authorized_for_source = lambda *_: True
        _session_key_for_source = lambda *_: key
        _is_session_running = lambda *_: False
        _delivery_adapter_for = lambda self, *_: self
        session_store = None

        async def _slash_access_reply(self, *_):
            return None

    def priority(platform):
        routed = apply_llm_request_middleware({}, platform=platform,
                                               base_url="http://127.0.0.1:9000/harnesses/hermes/v1")
        return routed.payload["extra_headers"]["X-Priority"]

    async def intake():
        gateway = Gateway()
        source = SessionSource(platform=Platform.WHATSAPP, chat_id="example", user_id="example")
        event = MessageEvent(text="Research synthetic options", source=source, message_id="test")
        assert priority("whatsapp") == "high"
        assert await gateway._hm_pre_gateway_dispatch_hook(event, source) is event
        return await gateway._hm_post_admission_consume(event, source, key)

    handled, reply = asyncio.run(intake())
    assert handled and bool(reply) == (phase == "start"), (handled, reply)
    assert not plugin._job_status("unrelated")
    with connect_closing(board="default") as conn:
        (row,) = conn.execute("SELECT id, body FROM tasks").fetchall()
        tid = row["id"]
        assert "synthetic-commitment" in row["body"]
        assert len(kanban_db_notify.list_notify_subs(conn)) == 1

        def check_worker(task, retry):
            with patch.dict(os.environ, HERMES_KANBAN_TASK=tid, HERMES_KANBAN_RUN_ID=str(task.current_run_id),
                            HERMES_KANBAN_DB=str(kb.kanban_db_path()), HERMES_KANBAN_CLAIM_LOCK=task.claim_lock):
                assert priority("cli") == "low"
                assert not get_pre_tool_call_block_message("read_file", {})
                assert bool(get_pre_tool_call_block_message("write_file", {})) == retry
                assert not get_pre_tool_call_block_message("kanban_complete", {})

        if phase == "start":
            def start(task, workspace, **_):
                check_worker(task, False)
                (Path(workspace) / "progress").write_text("step one")
                return os.getpid()

            tick = dispatch.dispatch_once(conn, board="default", spawn_fn=start)
            assert len(tick.spawned) == 1, tick
            assert "פעילות" in plugin._job_status(key)
            # A bound, non-listening loopback socket deterministically refuses a provider call.
            with socket.socket() as unavailable:
                unavailable.bind(("127.0.0.1", 0))
                try:
                    socket.create_connection(unavailable.getsockname(), timeout=4).close()
                except ConnectionRefusedError:
                    return  # Exit with an outstanding worker claim.
                raise AssertionError("expected a disconnected local provider")
        if phase == "restart":
            assert "התאוששות" in plugin._job_status(key)
            resumed = []

            def resume(task, workspace, **_):
                check_worker(task, True)
                resumed.append((Path(workspace) / "progress").read_text())
                return os.getpid()

            # The dispatcher deliberately protects newly launched workers for 30s.
            started = kb.get_task(conn, tid).started_at
            time.sleep(max(0, started + kb._resolve_crash_grace_seconds() + 1 - time.time()))
            tick = dispatch.dispatch_once(conn, board="default", spawn_fn=resume)
            assert resumed == ["step one"], (resumed, tick)
            task = kb.get_task(conn, tid)
            assert not kb.claim_task(conn, tid)
            assert kb.complete_task(conn, tid, summary="Synthetic result after recovery",
                                    expected_run_id=task.current_run_id)
        assert "הסתיימה" in plugin._job_status(key)
        gateway = Gateway()
        for item in _notifier_collect(gateway, kb, notifier_profile="default", gc_due=False, gc_retention_days=30):
            asyncio.run(_KanbanNotification(gateway, item, platform_cls=Platform, sub_fail_counts={}).deliver())
        finals = [msg for chat, msg in sent if chat == "example" and "Synthetic result" in msg]
        assert len(finals) == int(phase == "restart"), sent


if __name__ == "__main__":
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
            env.update(HERMES_HOME=tmp, HERMES_KANBAN_HOME=tmp, PYTHONDONTWRITEBYTECODE="1")
            for step in ("start", "restart", "redelivery"):
                subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), step],
                               check=True, env=env, cwd=tmp)
                print(step, "OK", flush=True)
    else:
        run_phase(Path(os.environ["HERMES_HOME"]).resolve(), sys.argv[1])
