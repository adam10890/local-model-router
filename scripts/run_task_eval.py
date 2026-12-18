"""Run a fixed set of real tasks through the router and score them.

Unlike ``local_model_router/evaluation.py`` (six synthetic probes per model), this
measures the routing layer on *your* workload: which model ``auto`` picked, whether
the answer passed its check, how long it took and how many tokens it cost.

Usage::

    python scripts/run_task_eval.py evals/tasks.jsonl --base-url http://127.0.0.1:8080
    python scripts/run_task_eval.py evals/tasks.jsonl --repeat 3 --label baseline

Each JSONL line is one task::

    {"id": "wa-001", "category": "whatsapp_short",
     "messages": [{"role": "user", "content": "..."}],
     "model": "auto",                      # optional, default "auto"
     "params": {"max_tokens": 256},        # optional extra request fields
     "expect": {"contains": ["..."]},      # one or more checks, all must pass
     "expect_route": {"strategy": "..."}}  # optional: assert routing headers

Checks in ``expect``: ``equals``, ``contains`` (list), ``not_contains`` (list),
``regex``, ``json_equals``, ``json_keys`` (list), ``tool_call`` (function name),
``max_chars``. ``expect_route`` matches ``x-a0-router-*`` response headers by suffix
(``model``, ``upstream``, ``strategy``, ``cache``).

Results never contain prompt or answer text (telemetry rule in AGENTS.md); only
pass/fail, the failed check names, routing headers, latency and token usage.
Real task files hold private messages: keep them under ``evals/`` with a name
other than ``*.example.jsonl`` — those paths are git-ignored.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# (payload) -> (status, headers, body)
Sender = Callable[[dict[str, Any]], tuple[int, dict[str, str], Any]]
ROUTE_PREFIX = "x-a0-router-"


def http_sender(base_url: str, api_key: str = "", timeout: float = 300) -> Sender:
    url = base_url.rstrip("/") + "/v1/chat/completions"

    def send(payload: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, json.dumps(payload).encode(), headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return 0, {}, None

    return send


def _content(body: Any) -> str:
    try:
        return str(body["choices"][0]["message"].get("content") or "").strip()
    except (TypeError, KeyError, IndexError, AttributeError):
        return ""


def _tool_names(body: Any) -> list[str]:
    try:
        calls = body["choices"][0]["message"].get("tool_calls") or []
        return [c["function"]["name"] for c in calls]
    except (TypeError, KeyError, IndexError, AttributeError):
        return []


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def check(expect: dict[str, Any], body: Any) -> list[str]:
    """Return the names of the checks that failed (empty list = pass)."""
    text = _content(body)
    failed: list[str] = []
    for name, want in expect.items():
        if name == "equals":
            ok = text == want
        elif name == "contains":
            ok = all(w in text for w in want)
        elif name == "not_contains":
            ok = not any(w in text for w in want)
        elif name == "regex":
            ok = re.search(want, text) is not None
        elif name == "json_equals":
            ok = _json(text) == want
        elif name == "json_keys":
            parsed = _json(text)
            ok = isinstance(parsed, dict) and all(k in parsed for k in want)
        elif name == "tool_call":
            ok = want in _tool_names(body)
        elif name == "max_chars":
            ok = len(text) <= int(want)
        else:
            ok = False
            name = f"unknown:{name}"
        if not ok:
            failed.append(name)
    return failed


def route_info(headers: dict[str, str]) -> dict[str, str]:
    return {k[len(ROUTE_PREFIX):]: v for k, v in headers.items() if k.startswith(ROUTE_PREFIX)}


@dataclass
class Result:
    task_id: str
    category: str
    attempt: int
    passed: bool
    status: int
    latency_s: float
    failed_checks: list[str] = field(default_factory=list)
    route: dict[str, str] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0


def run_task(task: dict[str, Any], send: Sender, attempt: int = 1) -> Result:
    payload = {"model": task.get("model", "auto"), "messages": task["messages"], "stream": False}
    payload.update(task.get("params", {}))
    started = time.perf_counter()
    status, headers, body = send(payload)
    latency = time.perf_counter() - started
    route = route_info(headers)
    failed = ["http_status"] if status != 200 or body is None else check(task.get("expect", {}), body)
    for key, want in task.get("expect_route", {}).items():
        if route.get(key) != want:
            failed.append(f"route:{key}")
    usage = (body.get("usage") or {}) if isinstance(body, dict) else {}
    return Result(
        task_id=str(task["id"]),
        category=str(task.get("category", "uncategorized")),
        attempt=attempt,
        passed=not failed,
        status=status,
        latency_s=round(latency, 3),
        failed_checks=failed,
        route=route,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
    )


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3)


def summarize(results: list[Result]) -> dict[str, Any]:
    """Pass rate, latency percentiles and tokens per *successful* task.

    Tokens are summed over every attempt, failures included, then divided by
    passes — a model that needs retries is not cheap just because each call is.
    """
    def block(rs: list[Result]) -> dict[str, Any]:
        passes = sum(r.passed for r in rs)
        tokens = sum(r.prompt_tokens + r.completion_tokens for r in rs)
        lat = [r.latency_s for r in rs]
        return {
            "runs": len(rs),
            "passed": passes,
            "pass_rate": round(passes / len(rs), 3) if rs else 0.0,
            "p50_s": round(statistics.median(lat), 3) if lat else 0.0,
            "p95_s": _pct(lat, 0.95),
            "tokens_per_success": round(tokens / passes, 1) if passes else None,
        }

    by_cat: dict[str, list[Result]] = {}
    by_model: dict[str, list[Result]] = {}
    for r in results:
        by_cat.setdefault(r.category, []).append(r)
        by_model.setdefault(r.route.get("resolved-model") or r.route.get("model") or "?", []).append(r)
    return {
        "overall": block(results),
        "by_category": {k: block(v) for k, v in sorted(by_cat.items())},
        "by_model": {k: block(v) for k, v in sorted(by_model.items())},
    }


def load_tasks(path: Path) -> list[dict[str, Any]]:
    tasks = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        task = json.loads(line)
        if "id" not in task or "messages" not in task:
            raise ValueError(f"{path}:{n}: a task needs 'id' and 'messages'")
        tasks.append(task)
    ids = [t["id"] for t in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path}: duplicate task ids")
    return tasks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tasks", type=Path)
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--label", default="run")
    ap.add_argument("--out", type=Path, default=Path("evals/results"))
    args = ap.parse_args(argv)

    tasks = load_tasks(args.tasks)
    send = http_sender(args.base_url, args.api_key)
    results = [run_task(t, send, a) for a in range(1, args.repeat + 1) for t in tasks]

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    args.out.mkdir(parents=True, exist_ok=True)
    out = args.out / f"{stamp}-{args.label}.json"
    summary = summarize(results)
    out.write_text(
        json.dumps({"label": args.label, "tasks": str(args.tasks), "summary": summary,
                    "results": [asdict(r) for r in results]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary["overall"], indent=2))
    for r in results:
        if not r.passed:
            print(f"FAIL {r.task_id} (attempt {r.attempt}): {', '.join(r.failed_checks)}")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
