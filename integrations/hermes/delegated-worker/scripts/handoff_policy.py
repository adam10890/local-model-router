"""Calculate Pi advice from local, paired trials. No task data or execution here."""

from __future__ import annotations

import hashlib
import json
import math
import statistics
import time
from pathlib import Path

POLICY = Path(__file__).resolve().parents[1] / "handoff-policy.json"
DURATIONS = ("solo_ms", "fanout_ms", "solo_reply_ms", "fanout_reply_ms")
CHECKS = ("answers_verified", "recalled_during", "recalled_after", "replied_in_time",
          "overlap_observed", "restored", "release_verified")


def cohort(policy, version, model, work):
    # A different model, router or policy must earn its own evidence.
    identity = json.dumps([policy, version, model, work], sort_keys=True)
    return hashlib.sha256(identity.encode()).hexdigest()


def validate(row):
    if not isinstance(row, dict) or set(row) != set(DURATIONS + CHECKS + ("at",)):
        raise ValueError("bad measurement fields")
    for key in DURATIONS + ("at",):
        if type(row[key]) not in (int, float) or not math.isfinite(row[key]) or row[key] <= 0:
            raise ValueError("invalid duration or timestamp")
    if any(type(row[key]) is not bool for key in CHECKS):
        raise ValueError("invalid check")


def evaluate(folder, policy, now):
    if (type(policy["minimum_pairs"]) is not int or policy["minimum_pairs"] < 1
            or not 0 < policy["minimum_gain"] < 1 or not 0.5 < policy["minimum_win_rate"] <= 1
            or not 0 < policy["max_age_days"] or not 0 < policy["reply_factor"]
            or not 0 <= policy["reply_slack_ms"]):
        raise ValueError("invalid policy")
    rows = []
    for file in folder.glob("*.json"):
        row = json.loads(file.read_text(encoding="utf-8"))
        validate(row)
        if 0 <= now - row["at"] <= policy["max_age_days"] * 86400:
            rows.append(row)
    n = len(rows)
    out = {"action": "solo", "pairs": n, "reasons": []}
    reasons = out["reasons"]
    if n < policy["minimum_pairs"]:
        reasons.append("insufficient_pairs")
    if not n:
        return out
    ratios = [r["fanout_ms"] / r["solo_ms"] for r in rows]
    gain = 1 - statistics.median(ratios)
    wins = sum(r < 1 for r in ratios)
    out.update(wins=wins, median_gain_pct=round(100 * gain, 2))
    if gain + 1e-12 < policy["minimum_gain"] or wins / n < policy["minimum_win_rate"]:
        reasons.append("speed_unproven")
    for key in CHECKS:
        if not all(row[key] for row in rows):
            reasons.append(key + "_failed")
    # Pair each side question with its own baseline, including slow outliers.
    if any(r["fanout_reply_ms"] > r["solo_reply_ms"] * policy["reply_factor"]
           + policy["reply_slack_ms"] for r in rows):
        reasons.append("slow_conversation")
    if not reasons:
        # Timing rows have no trusted author identity. Never authorize a launch.
        out["action"] = "review_required"
    return out


def bucket_for(home, cfg, version, snapshot, work):
    gpu = snapshot["slots"]["slot_chat"]
    cpu = snapshot["slots"]["utility_cpu"]
    name = gpu.get("model_path") or gpu.get("model") or gpu.get("model_id")
    if not name or not cpu.get("model_path") or not gpu.get("n_ctx") or not cpu.get("n_ctx"):
        raise ValueError("unknown slot identity")
    model = [name, gpu["n_ctx"], cpu["model_path"], cpu["n_ctx"]]
    return home / cohort(cfg, version, model, work)


def advise(work, home, fetch, assess):
    """Read-only. The normal admission check must still run at reservation."""
    try:
        cfg = json.loads(POLICY.read_text(encoding="utf-8"))
        if work not in cfg["workloads"]:
            return {"action": "solo", "reasons": ["unmeasured_workload"]}
        spec = cfg["workloads"][work]
        profiles = fetch("/harnesses")["harnesses"]
        pin = next(c["model"] for p in profiles if p["harness_id"] == "pi"
                   for c in p["connections"] if c["name"] == "default")
        snapshot = fetch("/fleet/capacity")
        if pin != "slot_chat":
            return {"action": "solo", "reasons": ["pi_pin_mismatch"]}
        key = snapshot["slots"][pin]
        cpu = snapshot["slots"]["utility_cpu"]
        if not key["reachable"] or not cpu["reachable"] or cpu.get("is_sleeping"):
            return {"action": "solo", "reasons": ["slot_unavailable"]}
        folder = bucket_for(home, cfg, fetch("/health")["version"], snapshot, work)
        decision = evaluate(folder, cfg, time.time())
        decision["cohort"] = folder.name
        if (not assess(snapshot, spec["pages"])[0]
                or snapshot["context_budget"]["active_reservations"]
                or fetch("/fleet/triggers")["fanout_shifts_hermes"]):
            decision["action"] = "solo"
            decision["reasons"].append("capacity_unavailable")
        return decision
    except (AttributeError, OSError, ValueError, TypeError, KeyError, StopIteration, RuntimeError, OverflowError):
        return {"action": "solo", "reasons": ["evidence_or_router_unavailable"]}
