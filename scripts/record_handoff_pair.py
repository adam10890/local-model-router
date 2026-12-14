"""Operator benchmark intake. Do not install this script in the worker skill.

From the repository run scripts/record_handoff_pair.py with --workload,
--cohort (from advise before the trial) and a stable --pair-id. Read a
measurement object on stdin. Use only an independently checked local run.
Input keys are at (UTC epoch seconds), solo_ms, fanout_ms, solo_reply_ms,
fanout_reply_ms and the boolean checks answers_verified, recalled_during,
recalled_after, replied_in_time, overlap_observed, restored, release_verified.
Include failed trials and no prompt text. Keep the local evidence directory
outside worker write access when separating operator and worker accounts.
The ledger is unsigned. The reader can request review, never grant permission.
Use the repo Python environment. No new dependencies. After worker upgrades
rotate the policy version and rerun tests/test_fanout_leases.py.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "integrations/hermes/delegated-worker/scripts"
sys.path.insert(0, str(SCRIPTS))

import handoff_policy  # noqa: E402
import worker_dispatch as worker  # noqa: E402


def record(folder, pair_id, row):
    """One immutable result per paired trial. Retain failed checks too."""
    handoff_policy.validate(row)
    if not isinstance(pair_id, str) or not pair_id.strip():
        raise ValueError("missing pair identifier")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (hashlib.sha256(pair_id.encode()).hexdigest() + ".json")
    with target.open("x", encoding="utf-8") as file:
        json.dump(row, file, allow_nan=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", required=True)
    parser.add_argument("--cohort", required=True)
    parser.add_argument("--pair-id", required=True)
    args = parser.parse_args(argv)
    current = worker._handoff_advice(args.workload)
    if not current.get("cohort") or current["cohort"] != args.cohort:
        worker.emit({"ok": False, "error": "unverified_cohort"}, 1)
    folder = worker.jobs_dir().parent / "handoff-evidence" / current["cohort"]
    try:
        record(folder, args.pair_id, json.load(sys.stdin))
    except (ValueError, OSError, OverflowError):
        worker.emit({"ok": False, "error": "invalid_or_duplicate_pair"}, 1)
    worker.emit({"ok": True, "advice": worker._handoff_advice(args.workload)})


if __name__ == "__main__":
    main()
