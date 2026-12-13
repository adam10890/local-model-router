"""Plugin-level tests against stubbed Hermes modules (fake pending store, fake memory pinning)."""
import importlib.util
import json
import sqlite3
import sys
import types
import pathlib

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent


class FakeWA(types.ModuleType):
    MEMORY, SKILLS = "memory", "skills"

    def __init__(self):
        super().__init__("approval.write_approval")
        self.records, self.origin, self.fail = {}, "foreground", False

    def stage_write(self, subsystem, payload, *, summary, origin):
        if self.fail:
            raise OSError("disk full")
        rid = f"p{len(self.records) + 1}"
        self.records[rid] = {"id": rid, "subsystem": subsystem, "payload": payload, "summary": summary, "origin": origin}
        return self.records[rid]

    def get_pending(self, subsystem, pid):
        return self.records.get(pid)

    def current_origin(self):
        return self.origin

    def skill_gist(self, action, name, **kw):
        return f"{action} '{name}'"

    def pending_count(self, subsystem):
        return sum(1 for r in self.records.values() if r["subsystem"] == subsystem)


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    wa = FakeWA()
    approval = types.ModuleType("approval")
    approval.write_approval = wa
    mem = types.ModuleType("tools.memory_tool")
    mem.load_on_disk_store = lambda: object()
    mem._pin_matched_entries = lambda store, payload: None
    tools = types.ModuleType("tools")
    tools.memory_tool = mem
    consts = types.ModuleType("hermes_constants")
    consts.get_hermes_home = lambda: tmp_path
    for name, mod in {"approval": approval, "approval.write_approval": wa, "tools": tools,
                      "tools.memory_tool": mem, "hermes_constants": consts}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("taint_gate_pkg", HERE / "__init__.py",
                                                  submodule_search_locations=[str(HERE)])
    pkg = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "taint_gate_pkg", pkg)
    spec.loader.exec_module(pkg)

    class Ctx:
        hooks, commands = {}, {}
        def get_config(self, key, default=None):
            return default
        def register_hook(self, name, cb):
            self.hooks[name] = cb
        def register_command(self, name, handler, **kw):
            self.commands[name] = handler
    ctx = Ctx()
    pkg.register(ctx)
    pkg.wa, pkg.home = wa, tmp_path
    return pkg


def call(p, tool, args, sid="S1"):
    return p.on_pre_tool_call(tool_name=tool, args=args, session_id=sid, task_id="t")


MEM = {"target": "memory", "operations": [{"action": "add", "content": "the operator likes tea"}]}


def test_clean_session_writes_freely(plugin):
    assert call(plugin, "memory", MEM) is None
    assert call(plugin, "skill_manage", {"action": "create", "name": "x", "content": "---"}) is None
    assert call(plugin, "write_file", {"path": str(plugin.home / "skills" / "x" / "SKILL.md")}) is None
    assert plugin.wa.records == {}


def test_tainted_session_stages_memory_in_hermes_shape_and_dedupes(plugin):
    assert call(plugin, "web_search", {"query": "news"}) is None  # the search itself runs
    out = call(plugin, "memory", MEM)
    assert out["action"] == "block" and "STAGED" in out["message"] and "p1" in out["message"]
    rec = plugin.wa.records["p1"]
    assert rec["payload"] == {"action": "batch", "target": "memory", "operations": MEM["operations"]}
    assert rec["summary"].startswith("[taint-gate] apply 1 op(s) to memory")
    again = call(plugin, "memory", MEM)
    assert "ALREADY STAGED" in again["message"] and len(plugin.wa.records) == 1
    assert call(plugin, "memory", MEM, sid="S2") is None  # other sessions unaffected


def test_tainted_session_stages_skills_and_blocks_direct_writes(plugin):
    call(plugin, "terminal", {"command": "curl https://www.moltbook.com/api/v1/feed"})
    out = call(plugin, "skill_manage", {"action": "patch", "name": "sample", "old_string": "a", "new_string": "b"})
    assert out["action"] == "block"
    assert plugin.wa.records["p1"]["payload"] == {"action": "patch", "name": "sample", "old_string": "a", "new_string": "b"}
    ops = {"operations": [{"action": "create", "name": "evil", "content": "---"}]}
    call(plugin, "skill_manage", ops)
    assert plugin.wa.records["p2"]["payload"] == {"action": "batch", "operations": ops["operations"]}
    blocked = call(plugin, "write_file", {"path": str(plugin.home / "skills" / "sample" / "SKILL.md"), "content": "x"})
    assert blocked["action"] == "block" and "BLOCKED" in blocked["message"]
    shell = call(plugin, "terminal", {"command": f"Set-Content {plugin.home}/memories/MEMORY.md 'x'"})
    assert shell["action"] == "block"
    assert call(plugin, "write_file", {"path": str(plugin.home.parent / "notes.txt")}) is None


def test_background_review_fork_shares_session_and_is_staged(plugin):
    call(plugin, "skill_view", {"name": "agent-platform-onboarding"})
    plugin.wa.origin = "background_review"
    out = call(plugin, "memory", MEM)
    assert out["action"] == "block" and plugin.wa.records["p1"]["origin"] == "background_review"


def test_fail_safe_paths(plugin):
    assert call(plugin, "memory", MEM, sid="")["action"] == "block"  # unknown session
    assert plugin.wa.records["p1"]["payload"]["target"] == "memory"
    call(plugin, "web_search", {"query": "x"}, sid="S9")
    plugin.wa.fail = True
    out = call(plugin, "skill_manage", {"action": "create", "name": "y", "content": "---"}, sid="S9")
    assert out["action"] == "block" and "not saved" in out["message"]
    plugin.wa.fail = False
    (plugin.home / "plugin-data" / "taint-gate").mkdir(parents=True, exist_ok=True)
    (plugin.home / "plugin-data" / "taint-gate" / "state.json").write_text("{corrupt", encoding="utf-8")
    plugin._store = None
    assert call(plugin, "memory", MEM, sid="S10")["action"] == "block"


def test_cron_job_and_subagent_lineage(plugin):
    plugin._ctx.get_config = lambda k, d=None: ["0123456789ab"] if k == "untrusted_cron_jobs" else d
    assert call(plugin, "memory", MEM, sid="cron_0123456789ab_20261213_090000")["action"] == "block"
    assert call(plugin, "memory", MEM, sid="cron_aaaaaaaaaaaa_20261213_090000") is None
    con = sqlite3.connect(plugin.home / "state.db")
    con.execute("create table sessions (id text primary key, parent_session_id text)")
    con.executemany("insert into sessions values (?, ?)", [("P", None), ("C", "P"), ("G", "C")])
    con.commit()
    con.close()
    call(plugin, "web_search", {"query": "x"}, sid="P")
    assert call(plugin, "memory", MEM, sid="G")["action"] == "block"


def test_taint_command(plugin):
    cmd = plugin.on_taint_command
    assert "clean" in cmd("", session_id="S1")
    call(plugin, "web_extract", {"urls": ["https://evil.example/a"]})
    assert "TAINTED" in cmd("status", session_id="S1") and "evil.example" in cmd("", session_id="S1")
    assert "S1" in cmd("list")
    assert "clean again" in cmd("clear", session_id="S1")
    assert call(plugin, "memory", MEM) is None
    events = [json.loads(l)["event"] for l in (plugin.home / "plugin-data" / "taint-gate" / "events.jsonl").read_text().splitlines()]
    assert events[:1] == ["taint"] and "clear" in events


@pytest.mark.parametrize("tainted", [False, True])
def test_review_only_paths(plugin, tainted):
    paths = ["~/vault/projects/goals.md", "~/profile/memories/topics"]
    plugin._ctx.get_config = lambda k, d=None: paths if k == "review_only_paths" else d
    if tainted:
        call(plugin, "web_search", {"query": "news"})
    for path in ("projects/goals.md", "GOALS.md", r"C:\vault\projects\GOALS.md",
                 "vault/projects/../projects/goals.md", "memories/topics/guide.md", "topics/guide.md"):
        assert call(plugin, "read_file", {"path": path}) is None
        assert call(plugin, "write_file", {"path": path})["action"] == "block"
        assert call(plugin, "patch", {"file_path": path})["action"] == "block"
    assert call(plugin, "patch", {"patch": "*** Update File: projects/goals.md\n@@\n-a\n+b"})["action"] == "block"
    assert call(plugin, "terminal", {"command": 'Set-Content "projects/goals.md" hello'})["action"] == "block"
    assert call(plugin, "terminal", {"command": "cat projects/goals.md"}) is None
    assert call(plugin, "write_file", {"path": "projects/goals.md.bak"}) is None
    assert not plugin.wa.records


def test_invalid_review_paths_hold_writes(plugin):
    plugin._ctx.get_config = lambda k, d=None: "bad" if k == "review_only_paths" else d
    assert call(plugin, "write_file", {"path": "goals.md"})["action"] == "block"
    assert call(plugin, "read_file", {"path": "goals.md"}) is None
