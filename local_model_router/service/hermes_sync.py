"""Restart Hermes when the published context pool changes.

The restart runs only when ``effective_n_ctx`` changes and
``restart_command`` is configured. Hermes config files are not edited.
One attempt: drain in-flight work for the Hermes agent id, run the
command, then one health check.
"""

from __future__ import annotations

import asyncio
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

Inflight = Callable[[str], int]
Runner = Callable[[Sequence[str]], Any]
Health = Callable[[str], bool]
Sleeper = Callable[[float], None]
Clock = Callable[[], float]


@dataclass(frozen=True)
class HermesSyncConfig:
    restart_command: tuple[str, ...] = ()
    drain_notice_seconds: float = 60.0
    health_url: str = "http://127.0.0.1:9000/health"
    agent_id: str = "hermes"


def default_run(command: Sequence[str]) -> int:
    completed = subprocess.run(list(command), check=False, timeout=120)
    return int(completed.returncode)


def default_health(url: str) -> bool:
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status == 200


class HermesSync:
    def __init__(
        self,
        config: HermesSyncConfig,
        *,
        inflight: Optional[Inflight] = None,
        run: Optional[Runner] = None,
        health: Optional[Health] = None,
        sleep: Optional[Sleeper] = None,
        clock: Optional[Clock] = None,
    ) -> None:
        self.config = config
        self._inflight = inflight or (lambda _agent_id: 0)
        self._run = run or default_run
        self._health = health or default_health
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._pool: Optional[int] = None
        self._busy = False
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._task: Optional[asyncio.Task] = None
        self.last: dict[str, Any] = {"triggered": False, "reason": "idle"}

    def on_pool_size(self, current: Optional[int]) -> dict[str, Any]:
        """Record the pool size. A restart is scheduled off the caller thread."""
        previous = self._pool
        if not self.config.restart_command:
            if current is not None:
                self._pool = current
            self.last = {
                "triggered": False,
                "reason": "restart_unconfigured",
                "config_edited": False,
            }
            return self.last
        if current is None:
            self.last = {
                "triggered": False,
                "reason": "context_unknown",
                "config_edited": False,
            }
            return self.last
        self._pool = current
        if previous is None:
            self.last = {
                "triggered": False,
                "reason": "initial",
                "config_edited": False,
            }
            return self.last
        if previous == current:
            self.last = {
                "triggered": False,
                "reason": "unchanged",
                "config_edited": False,
            }
            return self.last
        with self._lock:
            if self._busy:
                self.last = {
                    "triggered": False,
                    "reason": "restart_in_flight",
                    "config_edited": False,
                }
                return self.last
            self._busy = True
        scheduled = {
            "triggered": True,
            "reason": "pool_changed",
            "previous": previous,
            "current": current,
            "scheduled": True,
            "attempts": 1,
            "config_edited": False,
        }
        self.last = scheduled
        self._schedule()
        return dict(scheduled)

    def wait(self, timeout: float = 5.0) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _schedule(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            self._task = loop.create_task(asyncio.to_thread(self._restart_once))
            return
        self._thread = threading.Thread(target=self._restart_once, daemon=True)
        self._thread.start()

    def _restart_once(self) -> None:
        try:
            self._drain()
            started = False
            try:
                self._run(self.config.restart_command)
                started = True
            except Exception:
                started = False
            healthy = False
            if started:
                try:
                    healthy = self._health(self.config.health_url) is True
                except Exception:
                    healthy = False
            self.last = {
                **self.last,
                "started": started,
                "healthy": healthy,
                "scheduled": False,
                "config_edited": False,
            }
        finally:
            with self._lock:
                self._busy = False

    def _drain(self) -> None:
        """Wait out every open request on the slot, not one Hermes agent id.

        Live Hermes traffic often has no ``x-agent-id: hermes``, so counting
        only that id would restart while a request is still running. The
        callback receives ``"*"`` and must count all open work.
        """
        notice = max(0.0, float(self.config.drain_notice_seconds))
        deadline = self._clock() + notice
        while self._inflight("*") > 0 and self._clock() < deadline:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            self._sleep(min(0.25, remaining))
