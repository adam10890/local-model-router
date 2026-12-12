"""Drive Pi through its documented JSONL RPC mode.

Protocol, verified from Pi's own docs (not copied from Spynel):

- ``pi --mode rpc`` reads one JSON object per stdin record, terminated by LF.
- A ``response`` record answers one command id. Session events have no id.
- ``prompt`` acceptance is not completion. Wait for ``agent_settled``.
  ``agent_end`` can still be followed by a retry, a steer, or a follow-up.
- ``steer`` and ``follow_up`` queue text. ``abort`` interrupts the turn.
- The answer arrives as ``message_update`` records whose
  ``assistantMessageEvent.type`` is ``text_delta``. The last run of text is
  what ``pi -p`` used to print, so it is the worker's output.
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
            return False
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
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return True
    try:
        os.killpg(pid, 9)
    except ProcessLookupError:
        return False
    except OSError:
        try:
            os.kill(pid, 9)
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
        self._text: list[str] = []
        self._in_text = False
        self._stderr_bytes = b""
        self.settled = threading.Event()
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
        self._write(body)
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

    def answer(self) -> str:
        """The last run of text Pi streamed."""
        return "".join(self._text)

    def stderr_text(self, wait: float = 2.0) -> str:
        self._stderr.join(wait)
        return self._stderr_bytes.decode("utf-8", errors="replace")[-4000:]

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
        try:
            stdin.write(data)
            stdin.flush()
        except OSError:  # Pi already exited, often because stop killed it
            raise PiRpcError("rpc_closed") from None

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
        event = (
            record.get("assistantMessageEvent") if kind == "message_update" else None
        )
        if isinstance(event, dict) and event.get("type") == "text_delta":
            if not self._in_text:  # a new run of text replaces the previous one
                self._text = []
                self._in_text = True
            self._text.append(str(event.get("delta") or ""))
            return
        self._in_text = False
        if kind == "agent_settled":
            self.settled.set()

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        try:
            self._stderr_bytes = stream.read()
        except OSError:
            return


def _take_message(path) -> str | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        path.unlink()
    except OSError:
        return None
    if not isinstance(payload, dict):
        return None
    message = payload.get("message")
    return message if isinstance(message, str) and message else None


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

    Returns ``(exit_code, output)``. The output is Pi's answer; a failure adds
    Pi's stderr and the reason. ``-15`` means the turn was cancelled.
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
        except PiRpcError:
            pass
        kill(session.proc.pid)
        return -15, "cancelled"

    def _output(reason=""):
        parts = [session.answer()]
        if reason:
            parts += [session.stderr_text(), reason]
        return "\n".join(part.strip("\n") for part in parts if part.strip())

    def _exited():
        code = session.proc.returncode
        return (code if code is not None else 1), _output("worker exited")

    try:
        session.settled.clear()
        try:
            pending = session.start("prompt", {"message": message})
        except PiRpcError:
            return 1, _output("worker did not accept the prompt")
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
                except PiRpcError:
                    return 1, _output("worker did not accept the prompt")
                break
            if session.proc.poll() is not None:
                return _exited()
        if accepted is None:
            kill(session.proc.pid)
            return -1, _output("TIMEOUT")
        disposition = (accepted.get("data") or {}).get("disposition")
        if disposition == "handled":
            session.close()
            return 0, "handled"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if beat is not None:
                beat()
            if control is not None and (control / "stop.request").is_file():
                return _cancelled()
            if control is not None:
                steer = _take_message(control / "steer.json")
                if steer:
                    try:
                        session.steer(steer, timeout=5)
                    except PiRpcError:
                        pass
                follow = _take_message(control / "follow_up.json")
                if follow:
                    try:
                        session.follow_up(follow, timeout=5)
                    except PiRpcError:
                        pass
            if session.settled.wait(0.05):
                session.close()
                try:
                    rc = session.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    kill(session.proc.pid)
                    rc = 0
                if rc not in (0, None):
                    return rc, _output("worker exited")
                return 0, _output()
            if session.proc.poll() is not None:
                return _exited()
            pause(0.01)
        kill(session.proc.pid)
        return -1, _output("TIMEOUT")
    finally:
        session.close()
