import json

from scripts.run_task_eval import check, load_tasks, run_task, summarize


def _body(content="", tool=None, usage=(10, 5)):
    msg = {"content": content}
    if tool:
        msg["tool_calls"] = [{"function": {"name": tool, "arguments": "{}"}}]
    return {"choices": [{"message": msg}], "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


def test_checks_report_only_what_failed():
    assert check({"contains": ["10"], "max_chars": 50}, _body("at 10:00")) == []
    assert check({"json_keys": ["a", "b"]}, _body('{"a": 1}')) == ["json_keys"]
    assert check({"tool_call": "create_reminder"}, _body(tool="create_reminder")) == []
    assert check({"bogus": 1}, _body("x")) == ["unknown:bogus"]


def test_route_headers_are_checked_and_kept():
    def send(payload):
        assert payload["model"] == "auto" and payload["stream"] is False
        return 200, {"x-a0-router-strategy": "fast", "x-a0-router-resolved-model": "m1"}, _body("ok")

    task = {"id": "t", "messages": [], "expect": {"equals": "ok"}, "expect_route": {"strategy": "slow"}}
    r = run_task(task, send)
    assert not r.passed and r.failed_checks == ["route:strategy"]
    assert r.route == {"strategy": "fast", "resolved-model": "m1"}


def test_http_failure_is_a_failed_task_not_a_crash():
    r = run_task({"id": "t", "messages": []}, lambda p: (503, {}, None))
    assert not r.passed and r.failed_checks == ["http_status"]


def test_tokens_per_success_counts_failed_attempts():
    ok = run_task({"id": "a", "messages": [], "expect": {"equals": "ok"}}, lambda p: (200, {}, _body("ok")))
    bad = run_task({"id": "b", "messages": [], "expect": {"equals": "ok"}}, lambda p: (200, {}, _body("no")))
    overall = summarize([ok, bad])["overall"]
    assert overall["pass_rate"] == 0.5
    assert overall["tokens_per_success"] == 30.0


def test_results_never_carry_prompt_or_answer_text():
    r = run_task({"id": "t", "messages": [{"role": "user", "content": "SECRET"}]}, lambda p: (200, {}, _body("SECRET")))
    assert "SECRET" not in json.dumps(r.__dict__)


def test_example_task_file_loads():
    assert len(load_tasks(__import__("pathlib").Path("evals/tasks.example.jsonl"))) == 5
