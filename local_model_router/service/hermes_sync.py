"""Restart Hermes when the published context pool changes.

The restart runs only when ``effective_n_ctx`` changes and
``restart_command`` is configured. Hermes config files are not edited.
One attempt: drain in-flight work for the Hermes agent id, run the
command, then one health check.
"""

from __future__ import annotations

import subprocess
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
        self.last: dict[str, Any] = {"triggered": False, "reason": "idle"}

    def on_pool_size(self, current: Optional[int]) -> dict[str, Any]:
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
            "triggered": True,
            "reason": "pool_changed",
            "previous": previous,
            "current": current,
            "attempts": 1,
            "started": started,
            "healthy": healthy,
            "config_edited": False,
        }
        return self.last

    def _drain(self) -> None:
        notice = max(0.0, float(self.config.drain_notice_seconds))
        deadline = self._clock() + notice
        agent_id = self.config.agent_id
        while self._inflight(agent_id) > 0 and self._clock() < deadline:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            self._sleep(min(0.25, remaining))
