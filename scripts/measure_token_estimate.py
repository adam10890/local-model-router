#!/usr/bin/env python3
"""Measure how far Imperium's prompt-token estimate is from a real tokenizer.

Read-only measurement, not part of the router. It extracts
_estimate_prompt_tokens from local_model_router/service/context.py (no router
imports needed) and compares it with a Qwen tokenizer.json on message lists
shaped like real traffic. Chat-template overhead follows the Qwen ChatML
layout (<|im_start|>role\n...<|im_end|>\n) and the Qwen tool preamble.

Usage:
  pip install tokenizers
  python scripts/measure_token_estimate.py --tokenizer path/to/tokenizer.json
"""
import argparse, ast, json, pathlib, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_estimator():
    src = (ROOT / "local_model_router/service/context.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.FunctionDef) and node.name == "_estimate_prompt_tokens":
            ns = {"json": json, "Dict": dict, "Any": object}
            exec(compile(ast.Module([node], []), "context.py", "exec"), ns)
            return ns["_estimate_prompt_tokens"]
    sys.exit("estimator not found")


TOOL_PREAMBLE = (
    "# Tools\n\nYou may call one or more functions to assist with the user query.\n\n"
    "You are provided with function signatures within <tools></tools> XML tags:\n<tools>\n"
)
TOOL_TAIL = (
    "\n</tools>\n\nFor each function call, return a json object with function name and "
    "arguments within <tool_call></tool_call> XML tags:\n<tool_call>\n"
    '{"name": <function-name>, "arguments": <args-json-object>}\n</tool_call>'
)

HEBREW = (
    "שלום, אני צריך עזרה בהכנת תוכנית עבודה לשבוע הבא. יש לי שלושה ילדים קטנים, "
    "עבודה במשרה מלאה ופרויקט שצריך להתקדם. תוכל לסדר לי את המשימות לפי עדיפות "
    "ולהזכיר לי מה חשוב לעשות היום לפני שהילדים חוזרים הביתה? "
)
ENGLISH = (
    "The router keeps a bounded queue per slot and books key-value cache tokens for each "
    "admitted request. When the pool cannot hold the prompt plus the expected completion, "
    "the request waits for a release or is refused with an explicit reason code. "
)
JSON_ROWS = json.dumps(
    [{"id": i, "name": f"item_{i}", "price": 12.5 + i, "tags": ["a", "b"], "ok": i % 2 == 0} for i in range(40)]
)


LOG_LINES = (
    "2026-12-12T10:41:07.123Z INFO  worker-3 req=9f3a1c2e path=/v1/chat/completions status=200 "
    "ms=1843 tok=412 slot=gpu0 C:\\Users\\someone\\repo\\src\\main.py:117\n"
)


def tool_schema(n):
    return [
        {
            "type": "function",
            "function": {
                "name": f"tool_{i}",
                "description": "Reads a file from disk and returns the text content of the file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Absolute path of the file"},
                        "limit": {"type": "integer", "description": "Maximum number of lines"},
                    },
                    "required": ["path"],
                },
            },
        }
        for i in range(n)
    ]


def corpora():
    repo_py = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in sorted((ROOT / "local_model_router/service").glob("*.py"))[:6]
    )
    return {
        "english_prose": [{"role": "user", "content": ENGLISH * 40}],
        "hebrew_prose": [{"role": "user", "content": HEBREW * 40}],
        "mixed_he_en_chat": [
            {"role": "system", "content": ENGLISH * 3},
            {"role": "user", "content": HEBREW * 6},
            {"role": "assistant", "content": ENGLISH * 3},
            {"role": "user", "content": HEBREW * 6},
        ],
        "python_code": [{"role": "user", "content": repo_py[:30000]}],
        "json_data": [{"role": "user", "content": JSON_ROWS * 6}],
        "tool_output_log": [{"role": "user", "content": LOG_LINES * 60}],
        "tool_schemas_x20": ([{"role": "user", "content": "List the files."}], tool_schema(20)),
        "short_chat_turn": [{"role": "user", "content": "What is the weather like today?"}],
    }


def real_tokens(tok, messages, tools):
    text = ""
    sys_msgs = [m for m in messages if m["role"] == "system"]
    rest = [m for m in messages if m["role"] != "system"]
    sys_text = sys_msgs[0]["content"] if sys_msgs else ""
    if tools:
        sys_text = (sys_text + "\n\n" if sys_text else "") + TOOL_PREAMBLE + "\n".join(
            json.dumps(t) for t in tools
        ) + TOOL_TAIL
    if sys_text:
        text += "<|im_start|>system\n" + sys_text + "<|im_end|>\n"
    for m in rest:
        text += "<|im_start|>" + m["role"] + "\n" + m["content"] + "<|im_end|>\n"
    text += "<|im_start|>assistant\n"
    return len(tok.encode(text).ids)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tokenizer", required=True)
    args = ap.parse_args()
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(args.tokenizer)
    est = load_estimator()
    print(f"{'case':22} {'estimate':>9} {'real':>9} {'est/real':>9} {'char/4':>9} {'char4/real':>10}")
    for name, case in corpora().items():
        messages, tools = case if isinstance(case, tuple) else (case, None)
        body = {"messages": messages}
        if tools:
            body["tools"] = tools
        e = est(body)
        r = real_tokens(tok, messages, tools)
        chars = sum(len(m["content"]) for m in messages) + (len(json.dumps(tools)) if tools else 0)
        print(f"{name:22} {e:9d} {r:9d} {e / r:9.2f} {chars // 4:9d} {chars // 4 / r:10.2f}")


if __name__ == "__main__":
    main()
