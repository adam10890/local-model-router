"""The one stale-heartbeat rule.

Fanout leases and swarm terminals both ask this module whether a holder is
stale. A second comparison would let one of them drift, which is how a dead
dispatcher used to keep a reservation for hours.
"""

from __future__ import annotations


def credit_stall(last_heartbeat: float, now: float, stall_s: float) -> float:
    """Move a heartbeat forward across time the holder could not speak.

    Host sleep and a blocked event loop are not evidence that the holder died.
    """
    if stall_s <= 0:
        return float(last_heartbeat)
    return min(float(now), float(last_heartbeat) + float(stall_s))


def is_stale(
    last_heartbeat: float,
    now: float,
    ttl_s: float,
    *,
    pid: int | None = None,
    alive=None,
) -> bool:
    """True when the owner process is gone or the heartbeat is older than the TTL."""
    if pid is not None and alive is not None and not alive(pid):
        return True
    try:
        age = float(now) - float(last_heartbeat)
        ttl = float(ttl_s)
    except (TypeError, ValueError):
        return True
    return age > ttl
