"""Drive Pi through its documented JSONL RPC mode.

Protocol, verified from Pi's own docs (not copied from Spynel):

- ``pi --mode rpc`` reads one JSON object per stdin record, terminated by LF.
- A ``response`` record answers one command id. Session events have no id.
- ``prompt`` acceptance is not completion. Wait for ``agent_settled``.
  ``agent_end`` can still be followed by a retry, a steer, or a follow-up.
- ``steer`` and ``follow_up`` queue text. ``abort`` interrupts the turn.
- Closing stdin asks Pi to shut down. A process-tree kill is the backstop,
  including ``taskkill /T /F`` on Windows, because ``pi.cmd`` is not the
  grandchild that holds the turn.

https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/rpc.md
https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/rpc-commands.md
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading


class PiRpcError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def pid_alive(pid) -> bool:
    """True when the process exists. A dead pid is not a running worker."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            done = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                timeout=10,
                text=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return True
        if done.returncode not in (0, None):
            return True
        text = done.stdout or ""
        return str(pid) in text and "No tasks" not in text
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def kill_process_tree(pid) -> bool:
    """Kill ``pid`` and every child. Windows uses taskkill /T; POSIX kills the group."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            done = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0
    try:
        os.killpg(pid, signal.SIGKILL)
        return True
    except ProcessLookupError:
        pass
    except OSError:
        pass
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        return False
    return True


class PiSession:
    """One Pi process. Commands go to stdin; events come back on stdout."""

    def __init__(self, argv, env, cwd, popen=subprocess.Popen):
        argv = [str(part) for part in argv]
        if argv:
            argv[0] = shutil.which(argv[0]) or argv[0]
        self.argv = argv
        kwargs = {
            "cwd": cwd,
            "env": env,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        self.proc = popen(argv, **kwargs)
        self._pending: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._seq = 0
        self.settled = threading.Event()
        self._chunks: list[str] = []
        self._text_lock = threading.Lock()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        self._stderr = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr.start()

    def start(self, kind: str, fields: dict | None = None):
        """Write one command and return the waiter. The caller decides how long to wait."""
        self._seq += 1
        ident = f"req-{self._seq}"
        body = {"id": ident, "type": kind}
        if fields:
            body.update(fields)
        box = {"id": ident, "event": threading.Event(), "record": None}
        with self._lock:
            self._pending[ident] = box
        try:
            self._write(body)
        except OSError as exc:
            with self._lock:
                self._pending.pop(ident, None)
            raise PiRpcError("rpc_closed") from exc
        return box

    def finish(self, box: dict):
        record = box.get("record") or {}
        if not record.get("success", False):
            raise PiRpcError("rpc_rejected")
        return record

    def command(self, kind: str, fields: dict | None = None, timeout: float = 30):
        box = self.start(kind, fields)
        if not box["event"].wait(timeout):
            with self._lock:
                self._pending.pop(box["id"], None)
            raise PiRpcError("rpc_timeout")
        return self.finish(box)

    def prompt(self, message: str, timeout: float = 30):
        self.settled.clear()
        return self.command("prompt", {"message": message}, timeout=timeout)

    def steer(self, message: str, timeout: float = 30):
        return self.command("steer", {"message": message}, timeout=timeout)

    def follow_up(self, message: str, timeout: float = 30):
        return self.command("follow_up", {"message": message}, timeout=timeout)

    def abort(self, timeout: float = 30):
        return self.command("abort", timeout=timeout)

    def close(self) -> None:
        stdin = self.proc.stdin
        if stdin is not None:
            try:
                stdin.close()
            except OSError:
                pass

    def _fail_pending(self) -> None:
        """Unblock every command waiting on a pipe that has closed."""
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for box in pending:
            box["record"] = {"success": False, "error": "rpc_closed"}
            box["event"].set()

    def _write(self, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") + b"\n"
        stdin = self.proc.stdin
        if stdin is None:
            raise PiRpcError("rpc_closed")
        stdin.write(data)
        stdin.flush()

    def _read_stdout(self) -> None:
        stream = self.proc.stdout
        if stream is None:
            return
        while True:
            # readline on a binary pipe splits only on LF. read(n) would wait
            # until the buffer fills, and a short JSON record would never arrive.
            line = stream.readline()
            if not line:
                self._fail_pending()
                break
            if line.endswith(b"\r\n"):
                line = line[:-2]
            elif line.endswith(b"\n"):
                line = line[:-1]
            if not line.strip():
                continue
            try:
                record = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(record, dict):
                self._on_record(record)

    def output(self) -> str:
        with self._text_lock:
            return "".join(self._chunks)

    def _remember(self, text: str) -> None:
        if not text:
            return
        with self._text_lock:
            self._chunks.append(text)

    def _on_record(self, record: dict) -> None:
        kind = record.get("type")
        if kind == "response":
            ident = record.get("id")
            with self._lock:
                box = self._pending.pop(ident, None) if ident else None
            if box is not None:
                box["record"] = record
                box["event"].set()
            return
        if kind == "message_update":
            event = record.get("assistantMessageEvent") or {}
            if isinstance(event, dict) and event.get("type") == "text_delta":
                delta = event.get("delta")
                if isinstance(delta, str):
                    self._remember(delta)
            return
        if kind == "message_end":
            message = record.get("message") or {}
            if isinstance(message, dict) and message.get("role") == "assistant":
                text = _assistant_text(message.get("content"))
                current = self.output()
                if text and text.startswith(current) and len(text) > len(current):
                    self._remember(text[len(current) :])
                elif text and not current:
                    self._remember(text)
            return
        if kind == "agent_settled":
            self.settled.set()

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        try:
            stream.read()
        except OSError:
            return


def _assistant_text(content) -> str:
    """Assistant text from a Pi ``message_end`` content value."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _take_message(path) -> str | None:
    """Pop the oldest queued control line. One file holds many messages."""
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    message = None
    kept = []
    for line in lines:
        if not line.strip():
            continue
        if message is None:
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict) and isinstance(payload.get("message"), str):
                message = payload["message"]
                continue
        kept.append(line)
    try:
        if kept:
            path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        else:
            path.unlink()
    except OSError:
        return message
    return message or None


def run_prompt(
    argv,
    env,
    cwd,
    message: str,
    *,
    timeout: float,
    control_dir=None,
    on_session=None,
    beat=None,
    kill=kill_process_tree,
    sleep=None,
):
    """Send one prompt and wait until Pi settles, a stop file appears, or time runs out.

    Returns ``(exit_code, output)``. ``-15`` means the turn was cancelled.
    """
    import time
    from pathlib import Path

    control = Path(control_dir) if control_dir else None
    pause = sleep or time.sleep
    session = PiSession(argv, env, cwd)
    if on_session is not None:
        on_session(session)

    def _cancelled():
        try:
            session.abort(timeout=5)
        except (PiRpcError, OSError):
            pass
        kill(session.proc.pid)
        return -15, session.output() or "cancelled"

    try:
        session.settled.clear()
        try:
            pending = session.start("prompt", {"message": message})
        except (PiRpcError, OSError):
            if control is not None and (control / "stop.request").is_file():
                return -15, session.output() or "cancelled"
            return 1, session.output() or "worker did not accept the prompt"
        deadline = time.monotonic() + timeout
        accepted = None
        while time.monotonic() < deadline and accepted is None:
            if beat is not None:
                beat()
            if control is not None and (control / "stop.request").is_file():
                return _cancelled()
            if pending["event"].wait(0.05):
                try:
                    accepted = session.finish(pending)
                except (PiRpcError, OSError):
                    if control is not None and (control / "stop.request").is_file():
                        return -15, session.output() or "cancelled"
                    return 1, session.output() or "worker did not accept the prompt"
                break
            if session.proc.poll() is not None:
                return (
                    session.proc.returncode
                    if session.proc.returncode is not None
                    else 1,
                    "worker exited",
                )
        if accepted is None:
            kill(session.proc.pid)
            return -1, "TIMEOUT"
        disposition = (accepted.get("data") or {}).get("disposition")
        if disposition == "handled":
            session.close()
            return 0, session.output() or "handled"
        while time.monotonic() < deadline:
            if beat is not None:
                beat()
            if control is not None and (control / "stop.request").is_file():
                return _cancelled()
            if control is not None:
                steer = _take_message(control / "steer.jsonl")
                if steer:
                    try:
                        session.steer(steer, timeout=5)
                    except (PiRpcError, OSError):
                        pass
                follow = _take_message(control / "follow_up.jsonl")
                if follow:
                    try:
                        session.follow_up(follow, timeout=5)
                    except (PiRpcError, OSError):
                        pass
            if session.settled.wait(0.05):
                # A settled turn leaves the RPC server listening for input.
                session.close()
                text = session.output()
                try:
                    rc = session.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    kill(session.proc.pid)
                    return -1, text
                if rc not in (0, None):
                    return rc, text
                return 0, text
            if session.proc.poll() is not None:
                return (
                    session.proc.returncode
                    if session.proc.returncode is not None
                    else 1,
                    "worker exited",
                )
            pause(0.01)
        kill(session.proc.pid)
        return -1, "TIMEOUT"
    finally:
        session.close()
