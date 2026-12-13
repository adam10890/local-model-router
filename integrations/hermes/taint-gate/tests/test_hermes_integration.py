r"""Integration with the real Hermes source (1.0.2): staged records replay through Hermes' own
/memory approve and /skills approve. Skipped unless HERMES_AGENT_SRC points at a hermes-agent checkout.
Runs against a throwaway HERMES_HOME; never touches the live install.

  HERMES_AGENT_SRC=%LOCALAPPDATA%\hermes\hermes-agent  <hermes venv python> -m pytest -q   (from tests/)
"""
import importlib.util
import os
import pathlib
import sys

import pytest

SRC = os.environ.get("HERMES_AGENT_SRC")
pytestmark = pytest.mark.skipif(not SRC, reason="HERMES_AGENT_SRC not set")
HERE = pathlib.Path(__file__).resolve().parent.parent
SKILL = "---\nname: tg-probe\ndescription: taint-gate integration probe skill.\n---\n\n# Probe\n\nBody.\n"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    home = tmp_path_factory.mktemp("hermes_home")
    (home / "config.yaml").write_text("memory:\n  memory_enabled: true\n  write_approval: false\n"
                                      "skills:\n  write_approval: false\n", encoding="utf-8")
    os.environ["HERMES_HOME"] = str(home)
    sys.path.insert(0, SRC)
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store
    spec = importlib.util.spec_from_file_location("taint_gate_real", HERE / "__init__.py",
                                                  submodule_search_locations=[str(HERE)])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = pkg
    spec.loader.exec_module(pkg)

    class Ctx:
        def get_config(self, key, default=None):
            return default
        def register_hook(self, *a, **k):
            pass
        def register_command(self, *a, **k):
            pass
    pkg.register(Ctx())
    return home, pkg, wa, handle_pending_subcommand, load_on_disk_store


def test_hermes_home_is_isolated(env):
    home, pkg, *_ = env
    assert pkg._hermes_home() == home


def test_memory_staged_then_replayed_by_hermes(env):
    home, pkg, wa, handle, load_store = env
    pkg.on_pre_tool_call(tool_name="web_search", args={"query": "x"}, session_id="S")
    out = pkg.on_pre_tool_call(tool_name="memory", session_id="S",
                               args={"target": "memory", "operations": [{"action": "add", "content": "tg probe fact"}]})
    assert out["action"] == "block"
    pid = out["message"].split("pending id ")[1].split(":")[0]
    assert wa.get_pending(wa.MEMORY, pid) is not None
    assert (home / "pending" / "memory" / f"{pid}.json").exists()
    assert wa.write_approval_enabled(wa.MEMORY) is False  # global gate untouched
    msg = handle(wa.MEMORY, ["approve", pid], memory_store=load_store(), set_mode_fn=lambda e: None)
    assert "tg probe fact" in (home / "memories" / "MEMORY.md").read_text(encoding="utf-8"), msg
    # a destructive op is pinned to its exact entry, like Hermes' own staging
    out = pkg.on_pre_tool_call(tool_name="memory", session_id="S", args={
        "target": "memory", "operations": [{"action": "patch", "old_text": "probe", "content": "PROBE"}]})
    pid2 = out["message"].split("pending id ")[1].split(":")[0]
    ops = wa.get_pending(wa.MEMORY, pid2)["payload"]["operations"]
    assert ops[0]["matched_entry"] == "tg probe fact"


def test_skill_staged_then_replayed_by_hermes(env):
    home, pkg, wa, handle, _ = env
    out = pkg.on_pre_tool_call(tool_name="skill_manage", session_id="S",
                               args={"operations": [{"action": "create", "name": "tg-probe", "content": SKILL}]})
    assert out["action"] == "block"
    pid = out["message"].split("pending id ")[1].split(":")[0]
    assert not list(home.glob("skills/**/tg-probe/SKILL.md"))
    msg = handle(wa.SKILLS, ["approve", pid], set_mode_fn=lambda e: None)
    assert list(home.glob("skills/**/tg-probe/SKILL.md")), msg


def test_clean_session_untouched(env):
    _, pkg, *_ = env
    assert pkg.on_pre_tool_call(tool_name="memory", session_id="CLEAN",
                                args={"target": "memory", "operations": [{"action": "add", "content": "x"}]}) is None
