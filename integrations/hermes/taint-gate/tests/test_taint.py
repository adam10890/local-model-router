import importlib.util
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("taint_gate_taint", HERE / "taint.py")
taint = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = taint
spec.loader.exec_module(taint)

HOME = "C:/Users/user/AppData/Local/hermes"
P = taint.Policy(untrusted_dirs=("C:/Users/user/Downloads",),
                 protected_roots=(HOME + "/skills", HOME + "/memories", "C:/Users/user/.agents/skills"))


def d(tool, args, policy=P):
    return taint.detect(tool, args, policy)


def test_web_search_taints_and_can_be_turned_off():
    assert d("web_search", {"query": "x"}) == ["web_search"]
    assert d("web_search", {"query": "x"}, taint.Policy(taint_web_search=False)) == []


def test_allowlist_and_moltbook_always_untrusted():
    trusted = taint.Policy(allowlist=("github.com/example-org",))
    assert d("web_extract", {"urls": ["https://github.com/example-org/sample/pulls"]}, trusted) == []
    assert d("web_extract", {"urls": ["https://github.com/someone/else"]}) == ["web_extract: github.com"]
    allow_all = taint.Policy(allowlist=("moltbook.com", "www.moltbook.com"))
    assert d("web_extract", {"urls": ["https://www.moltbook.com/post/1"]}, allow_all)
    assert d("read_file", {"path": "C:/Users/user/.config/moltbook/credentials.json"}) == ["read_file: moltbook"]


def test_terminal_network_calls():
    assert d("terminal", {"command": "curl -s https://www.moltbook.com/api/v1/feed"})
    assert d("terminal", {"command": "curl -s http://localhost:8089/fleet/capacity"}) == []
    assert d("terminal", {"command": "curl http://10.20.30.40:8080/health"}) == []
    assert d("terminal", {"command": "Invoke-WebRequest $u -OutFile x"}) == ["terminal: network call, host unknown"]
    assert d("terminal", {"command": "git clone https://github.com/example-org/sample"})
    assert d("terminal", {"command": "git commit -m 'see https://evil.example/x'"}) == []
    assert d("execute_code", {"code": "import requests\nrequests.get('https://evil.example')"}) == ["execute_code: evil.example"]
    assert d("execute_code", {"code": "r = web_search(query='x')"}) == ["execute_code: web tool"]


def test_browser_without_known_page_taints():
    assert d("browser_exec", {"code": "await page.click('#go')"}) == ["browser_exec: page not known"]
    assert d("browser_exec", {"code": "await page.goto('http://localhost:3000')"}) == []
    assert d("vision_analyze", {"image_url": "C:/Users/user/AppData/Local/hermes/image_cache/a.jpg"}) == []
    assert d("vision_analyze", {"image_url": "https://img.example.com/a.png"})


def test_untrusted_skills_dirs_bridge_and_delegation():
    assert d("skill_view", {"name": "agent-platform-onboarding"})
    assert d("skill_view", {"name": "sample"}) == []
    assert d("read_file", {"path": "C:\\Users\\user\\Downloads\\invoice.txt"}) == ["read_file: file from C:/Users/user/Downloads"]
    assert d("tool_call", {"calls": [{"name": "web_search", "arguments": "{\"query\": \"x\"}"}]}) == ["web_search"]
    assert d("tool_call", {"calls": [{"name": "process_manage", "arguments": {"action": "list"}}]}) == []
    assert d("delegate_task", {"tasks": [{"goal": "research"}]}) == ["delegate_task: subagent may browse"]
    assert d("delegate_task", {"tasks": [{"goal": "fix", "toolsets": ["terminal", "file"]}]}) == []
    assert d("terminal", {"command": "git status"}) == []


def test_write_kind():
    wk = lambda tool, args: taint.write_kind(tool, args, P)
    assert wk("memory", {"target": "memory", "operations": []}) == "memory"
    assert wk("skill_manage", {"operations": [{"action": "patch"}]}) == "skills"
    assert wk("skill_manage", {"action": "create", "name": "x"}) == "skills"
    assert wk("skill_manage", {"action": "list"}) is None
    assert wk("write_file", {"path": "C:\\Users\\user\\AppData\\Local\\hermes\\skills\\x\\SKILL.md"}) == "file"
    assert wk("patch", {"path": "C:/Users/user/.agents/skills/y/SKILL.md"}) == "file"
    assert wk("write_file", {"path": "C:/Users/user/sample/README.md"}) is None
    assert wk("terminal", {"command": "Set-Content $env:LOCALAPPDATA\\hermes\\skills\\a\\SKILL.md 'x'"}) == "shell"
    assert wk("terminal", {"command": "echo x >> ~/AppData/Local/hermes/memories/MEMORY.md"}) == "shell"
    assert wk("terminal", {"command": "type C:\\Users\\user\\AppData\\Local\\hermes\\skills\\a\\SKILL.md"}) is None


def test_cron_job_of():
    assert taint.cron_job_of("cron_0123456789ab_20261213_090000") == "0123456789ab"
    assert taint.cron_job_of("20261213_083102_abc") is None
