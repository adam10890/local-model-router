"""Command-line interface for local-model-router.

    python -m local_model_router serve          # start the router (default)
    python -m local_model_router doctor         # environment + fleet checks
    python -m local_model_router list-models    # aliases + live slot models
    python -m local_model_router test-route     # dry-run a routing decision
    python -m local_model_router config-check   # validate the fleet YAML
    python -m local_model_router disclosure     # task-brief rules and checks
    python -m local_model_router calc           # real-time compute & terminal equation solver
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Optional

from local_model_router.diagnostics import collect_doctor_checks, probe_url


_SHUTDOWN_DRAIN_TIMEOUT_SECONDS = 180


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-model-router",
        description="Local-first model router: one OpenAI-compatible gateway for a local llama.cpp fleet.",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="start the router HTTP service (default)")
    sub.add_parser("shutdown", help="drain managed requests and stop the verified local router")
    sub.add_parser("mcp", help="start the MCP server (Streamable HTTP, requires the 'mcp' extra)")
    doctor = sub.add_parser("doctor", help="check python, config, dependencies, and slot reachability")
    doctor.add_argument("--json", action="store_true", help="print structured checks as JSON")
    sub.add_parser("list-models", help="print router aliases and live slot models")
    sub.add_parser("config-check", help="parse and sanity-check the fleet config")

    route = sub.add_parser("test-route", help="dry-run a routing decision")
    route.add_argument("--role", default=None, help="explicit fleet role (chat|utility|embed|scribe)")
    route.add_argument("--task-type", default="chat", help="task type for auto-routing")
    route.add_argument("--model", default=None, help="model alias to resolve (auto, fast, coder, ...)")

    disclosure = sub.add_parser(
        "disclosure", help="task-disclosure rules: brief templates, classification, and checks"
    )
    disclosure.add_argument("--template", metavar="CONTENT_CLASS", help="print an empty brief skeleton")
    disclosure.add_argument("--classify", metavar="FILE", help="report the content class of a brief")
    disclosure.add_argument("--check", metavar="FILE", help="validate a brief and scan it")
    disclosure.add_argument(
        "--target", default=None, help="executor id to check the brief against (e.g. an upstream name)"
    )
    disclosure.add_argument("--list", action="store_true", help="print the trust ladder and content classes")
    disclosure.add_argument("--json", action="store_true", help="print structured output as JSON")

    evaluate = sub.add_parser("evaluate-models", help="benchmark reachable local models and save ranking hints")
    evaluate.add_argument(
        "--base-url",
        default=os.environ.get("A0_LMM_ROUTER_BASE_URL")
        or f"http://127.0.0.1:{os.environ.get('OBSERVER_PORT', '9000')}",
        help="running router base URL",
    )
    evaluate.add_argument("--force", action="store_true", help="ignore unchanged model fingerprints")

    setup = sub.add_parser("setup", help="open first-run setup or inspect managed runtime state")
    setup.add_argument("--status", action="store_true", help="print current setup state as JSON")
    setup.add_argument("--repair", action="store_true", help="inspect setup and repair it when combined with --yes")
    setup.add_argument("--plan", help="apply a reviewed setup plan from a JSON file")
    setup.add_argument("--yes", action="store_true", help="confirm downloads and configuration writes")
    setup.add_argument("--start-runtime", action="store_true", help="start the configured managed llama.cpp server")
    setup.add_argument("--stop-runtime", action="store_true", help="stop the managed llama.cpp server")
    setup.add_argument("--terminal", action="store_true", help="show llama.cpp in its own terminal window")

    update = sub.add_parser("update", help="check or install the latest stable managed llama.cpp runtime")
    update.add_argument("--check", action="store_true", help="check without installing")
    update.add_argument("--yes", action="store_true", help="confirm the runtime download and activation")
    update.add_argument("--tag", help="install one rolling build, for example b12359")
    sub.add_parser("rollback", help="switch back to the previous managed llama.cpp runtime")

    calc = sub.add_parser(
        "calc",
        help="solve deterministic real-time compute, memory, and terminal allocation equations",
    )
    calc.add_argument(
        "-w",
        "--workloads",
        default=None,
        help="workloads as 'task[:terminals[:ctx]],...' (e.g. coding:1,sub_agent_task:3,utility:2) or JSON list",
    )
    calc.add_argument(
        "-p",
        "--profile",
        default=None,
        help="GPU profile override (e.g. local or uncensored)",
    )
    calc.add_argument(
        "--no-live",
        action="store_true",
        help="plan from static YAML hardware budgets without probing live GPU/RAM or slots",
    )
    calc.add_argument("--json", action="store_true", help="print full solved payload as JSON")

    return parser


def _resolve_config() -> str:
    from local_model_router.helpers.conf_resolver import resolve_conf_path

    return resolve_conf_path(__file__)


_probe = probe_url


def cmd_serve(_args: argparse.Namespace) -> int:
    from local_model_router.service.__main__ import main as serve_main

    serve_main()
    return 0


def cmd_mcp(_args: argparse.Namespace) -> int:
    try:
        from local_model_router.mcp.server import main as mcp_main
    except ImportError as exc:
        print(f"MCP support is not installed: {exc}")
        print('Install it with: pip install -e ".[mcp]"')
        return 1
    mcp_main()
    return 0


def _verified_router_process(state: dict[str, Any]):
    import psutil
    from pathlib import Path

    pid = int(state.get("pid") or 0)
    expected_executable = str(state.get("process_executable") or "")
    expected_created = state.get("process_created_at")
    if pid <= 0 or not expected_executable or not isinstance(expected_created, (int, float)):
        raise RuntimeError("router_ownership_unverified")
    try:
        process = psutil.Process(pid)
        actual_executable = str(Path(process.exe()).resolve(strict=False)).casefold()
        recorded_executable = str(Path(expected_executable).resolve(strict=False)).casefold()
        command = [str(part).casefold() for part in process.cmdline()]
        try:
            module_index = command.index("-m")
            module = command[module_index + 1]
            module_args = command[module_index + 2 :]
        except (ValueError, IndexError):
            module = ""
            module_args = []
        console_args = command[1:]
        console_stem = Path(command[0]).stem if command else ""
        console_command = (
            console_stem in {"imperium", "local-model-router"}
            and (not console_args or console_args[0] == "serve")
        )
        router_command = (
            module in {"local_model_router.service", "local_model_router.service.__main__"}
            or (
                module == "local_model_router"
                and (not module_args or module_args[0] == "serve")
            )
            or console_command
        )
        if (
            actual_executable != recorded_executable
            or abs(process.create_time() - float(expected_created)) > 0.001
            or not router_command
        ):
            raise RuntimeError("router_ownership_unverified")
        return process
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError, ValueError, TypeError) as exc:
        raise RuntimeError("router_ownership_unverified") from exc


def cmd_shutdown(_args: argparse.Namespace) -> int:
    import psutil

    from local_model_router.service.__main__ import router_process_state_path

    state_path = router_process_state_path()
    port = int(os.environ.get("OBSERVER_PORT", "9000"))
    if not state_path.is_file():
        if _probe(f"http://127.0.0.1:{port}/health"):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "router_ownership_unverified",
                        "stop_state": "outcome_unknown",
                    }
                )
            )
            return 1
        print(json.dumps({"ok": True, "already_stopped": True, "stop_state": "stopped_confirmed"}))
        return 0
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        process = _verified_router_process(state)
        if process is None:
            state_path.unlink(missing_ok=True)
            print(json.dumps({"ok": True, "already_stopped": True, "stop_state": "stopped_confirmed"}))
            return 0
        process_pid = process.pid

        port = int(state.get("port") or port)
        headers = {"Content-Type": "application/json"}
        api_key = os.environ.get("A0_LMM_ROUTER_API_KEY", "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/fleet/prepare-shutdown",
            data=json.dumps({"cause": "cli_shutdown", "actor": "cli"}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(
            request, timeout=_SHUTDOWN_DRAIN_TIMEOUT_SECONDS
        ) as response:
            if response.status != 200:
                raise RuntimeError("router_drain_failed")
            payload = json.loads(response.read().decode("utf-8") or "{}")
            if not isinstance(payload, dict) or not payload.get("ok"):
                raise RuntimeError("router_drain_failed")

        try:
            process.terminate()
            try:
                process.wait(timeout=10)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        except psutil.NoSuchProcess:
            pass
        state_path.unlink(missing_ok=True)
        print(
            json.dumps(
                {
                    "ok": True,
                    "stopped": True,
                    "pid": process_pid,
                    "stop_state": "stopped_confirmed",
                    "cause": "cli_shutdown",
                }
            )
        )
        return 0
    except urllib.error.HTTPError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "router_drain_failed",
                    "status": exc.code,
                    "stop_state": "outcome_unknown",
                }
            )
        )
        return 1
    except TimeoutError:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "router_drain_timeout",
                    "stop_state": "outcome_unknown",
                }
            )
        )
        return 1
    except (OSError, ValueError, TypeError, json.JSONDecodeError, RuntimeError) as exc:
        code = str(exc) if str(exc) in {"router_ownership_unverified", "router_drain_failed"} else "router_shutdown_failed"
        print(json.dumps({"ok": False, "error": code, "stop_state": "outcome_unknown"}))
        return 1


def cmd_config_check(_args: argparse.Namespace) -> int:
    import yaml
    from pathlib import Path

    from local_model_router.upstreams.registry import load_upstreams

    config_path = _resolve_config()
    print(f"config: {config_path}")
    if not os.path.exists(config_path):
        print("FAIL: config file not found")
        return 1
    try:
        with open(config_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        print(f"FAIL: YAML parse error: {exc}")
        return 1
    if not isinstance(data, dict):
        print("FAIL: top level of config must be a mapping")
        return 1

    slots = data.get("active_slots") or []
    enabled = [s for s in slots if isinstance(s, dict) and s.get("enabled", True)]
    print(f"OK: parsed; {len(slots)} slot(s) defined, {len(enabled)} enabled")
    for slot in enabled:
        slot_id = slot.get("id") or f"slot_{slot.get('port', '?')}"
        print(f"  - {slot_id}: role={slot.get('role', '?')} port={slot.get('port', '?')} router_mode={bool(slot.get('router_mode'))}")
    if not enabled:
        print("WARN: no enabled slots — the router will have nothing to route to")
    upstream_errors = [
        upstream for upstream in load_upstreams(Path(config_path).resolve().parent / "upstreams.yaml")
        if upstream.config_error
    ]
    for upstream in upstream_errors:
        print(f"FAIL: upstream {upstream.name}: {upstream.config_error}")
    return 1 if upstream_errors else 0


def cmd_list_models(_args: argparse.Namespace) -> int:
    from local_model_router.service.models_listing import list_models
    from local_model_router.service.observer import ObserverBackend

    observer = ObserverBackend(_resolve_config())
    listing = asyncio.run(list_models(observer))
    for row in listing.get("data", []):
        meta = row.get("meta") or {}
        if meta.get("kind") == "alias":
            live = meta.get("live") or {}
            suffix = ""
            if live:
                suffix = f"  [live: slot={live.get('slot_id')} n_ctx={live.get('n_ctx') or '?'}]"
            print(f"alias  {row['id']:<14} -> role {meta.get('maps_to_role')}{suffix}")
        else:
            n_ctx = meta.get("n_ctx") or "?"
            print(f"model  {row['id']:<40} slot={meta.get('slot_id')} n_ctx={n_ctx}")
    return 0


def cmd_test_route(args: argparse.Namespace) -> int:
    from local_model_router.routing.aliases import resolve_alias
    from local_model_router.service.observer import ObserverBackend
    from local_model_router.service.routing_intent import (
        RoutingIntentHandler,
        RoutingIntentRequest,
    )

    role: Optional[str] = args.role
    if role is None and args.model:
        resolution = resolve_alias(args.model, task_type=args.task_type)
        role = resolution.role
        print(f"alias '{args.model}' -> role {role} (recognized={resolution.recognized})")

    from pathlib import Path

    from local_model_router.upstreams.registry import load_upstreams

    config_path = _resolve_config()
    observer = ObserverBackend(config_path)
    upstreams = load_upstreams(Path(config_path).resolve().parent / "upstreams.yaml")
    handler = RoutingIntentHandler(
        observer,
        upstream_rows_fn=lambda: [upstream.describe() for upstream in upstreams],
    )
    intent = RoutingIntentRequest(
        agent_id="cli",
        agent_type="custom",
        role=role,
        task_type=args.task_type,
    )
    decision = asyncio.run(handler.handle(intent))
    print(json.dumps(decision.model_dump(), indent=2))
    return 0 if not decision.no_slot_available else 2


def _disclosure_policy():
    """Load disclosure rules, preferring conf/disclosure.yaml beside the fleet config."""
    from pathlib import Path

    from local_model_router.disclosure import CONFIG_FILENAME, load_policy

    override = Path(_resolve_config()).resolve().parent / CONFIG_FILENAME
    return load_policy(override)


def _disclosure_executor(policy, target: Optional[str]):
    """Resolve --target against configured upstreams; unknown targets fail closed."""
    from pathlib import Path

    from local_model_router.disclosure import find_upstream_executor, resolve_executor
    from local_model_router.upstreams.registry import load_upstreams

    if not target:
        return None
    upstreams = load_upstreams(Path(_resolve_config()).resolve().parent / "upstreams.yaml")
    executor = find_upstream_executor(policy, upstreams, target)
    if executor.declared:
        return executor
    return resolve_executor(policy, executor_id=target, kind=executor.kind, config=None)


def _read_brief(path: str) -> str:
    # Windows editors commonly leave a UTF-8 BOM; utf-8-sig strips it.
    with open(path, encoding="utf-8-sig") as handle:
        return handle.read()


def cmd_disclosure(args: argparse.Namespace) -> int:
    """Task-disclosure helper: templates, classification, and brief checks.

    Output never quotes matched text — findings carry pattern ids and line
    numbers only, so the output of a leak check is itself safe to paste.
    """
    from local_model_router.disclosure import (
        DisclosureConfigError,
        evaluate,
        template_for,
        validate,
    )
    from local_model_router.disclosure.brief import declared_class_of
    from local_model_router.disclosure.classifier import classify

    try:
        policy = _disclosure_policy()
    except DisclosureConfigError as exc:
        print(f"FAIL: disclosure rules are invalid: {exc}")
        return 1

    if args.list or not (args.template or args.classify or args.check):
        described = policy.describe()
        if args.json:
            print(json.dumps(described, indent=2))
            return 0
        print(f"rules: {described['source']}")
        print("trust ladder (most trusted first):")
        for tier in described["trust_tiers"]:
            print(f"  {tier['rank']}. {tier['id']:<18} {tier['label']}")
        print(f"undeclared executors resolve to: {described['default_executor_tier']}")
        print("content classes:")
        for item in described["content_classes"]:
            print(
                f"  {item['id']:<18} -> max {item['max_executor_tier']:<16} form {item['form']}"
            )
        return 0

    if args.template:
        try:
            print(template_for(policy, args.template), end="")
        except ValueError as exc:
            print(f"FAIL: {exc}")
            return 1
        return 0

    path = args.classify or args.check
    try:
        text = _read_brief(path)
    except OSError as exc:
        print(f"FAIL: could not read {path}: {exc}")
        return 1

    if args.classify:
        result = classify(policy, text, declared_class=declared_class_of(text))
        if args.json:
            print(json.dumps(result.describe(), indent=2))
            return 0
        print(f"content class : {result.content_class}")
        print(f"required form : {result.form}")
        print(f"max executor  : {result.max_executor_tier}")
        print(f"reasons       : {', '.join(result.reason_codes)}")
        return 0

    validation = validate(policy, text)
    payload = {"brief": validation.describe()}
    executor = _disclosure_executor(policy, args.target)
    if executor is not None:
        decision = evaluate(
            policy,
            executor=executor,
            text=text,
            declared_class=validation.content_class,
            scan=validation.scan,
        )
        payload["decision"] = decision.describe()

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"content class : {validation.content_class}")
        print(f"required form : {validation.required_form}")
        for section in validation.missing_sections:
            print(f"MISSING       : section '{section}'")
        for finding in validation.scan.findings:
            lines = ", ".join(str(line) for line in finding.lines)
            print(
                f"FORBIDDEN     : {finding.pattern_id} ({finding.severity}) "
                f"x{finding.count} on line(s) {lines}"
            )
        if executor is not None:
            decision = payload["decision"]
            tier = decision["executor"]["trust_tier"]
            declared = "declared" if decision["executor"]["declared"] else "undeclared"
            print(f"target        : {executor.id} [{tier}, {declared}]")
            print(f"decision      : {decision['outcome']}")
            print(f"reasons       : {', '.join(decision['reason_codes'])}")
        if validation.valid and (executor is None or payload["decision"]["outcome"] == "allow"):
            print("OK: brief satisfies the disclosure policy")

    if not validation.valid:
        return 1
    if executor is not None and payload["decision"]["outcome"] != "allow":
        return 1
    return 0


def cmd_evaluate_models(args: argparse.Namespace) -> int:
    from local_model_router.evaluation import evaluate_models, http_requester
    from local_model_router.service.fleet_manager import FleetStore

    try:
        payload = evaluate_models(
            http_requester(args.base_url, os.environ.get("A0_LMM_ROUTER_API_KEY", "")),
            FleetStore(),
            force=args.force,
        )
    except RuntimeError as exc:
        print(json.dumps({"error": "evaluation_failed", "detail": str(exc)}, indent=2))
        return 2
    print(json.dumps(payload, indent=2))
    return 0 if payload["models"] else 2


def cmd_doctor(args: argparse.Namespace) -> int:
    result = collect_doctor_checks(
        _resolve_config(),
        probe=_probe,
        import_module=importlib.import_module,
        include_locations=True,
    )
    if args.json:
        print(json.dumps({"ok": result["ok"], "checks": result["checks"]}, indent=2))
    else:
        for check in result["checks"]:
            status = "PASS" if check["status"] == "pass" else "FAIL"
            suffix = f" — {check['detail']}" if check["detail"] else ""
            print(f"[{status}] {check['label']}{suffix}")
        summary = result["summary"]
        if summary["enabled_slots"] and summary["reachable_slots"] == 0:
            print("       hint: is the llama.cpp fleet running? The router routes to it; it does not start it.")
        failures = sum(check["status"] == "fail" for check in result["checks"])
        print(f"\n{'all checks passed' if not failures else f'{failures} check(s) failed'}")
    return 0 if result["ok"] else 1


def _setup_engine():
    from local_model_router.setup import SetupEngine

    return SetupEngine(config_path=_resolve_config())


def cmd_setup(args: argparse.Namespace) -> int:
    from pathlib import Path

    from local_model_router.setup import SetupError

    engine = _setup_engine()
    try:
        if args.status:
            print(json.dumps(engine.state(), indent=2))
            return 0
        if args.repair:
            result = engine.repair(confirm=bool(args.yes))
            print(json.dumps(result, indent=2))
            return 0 if result.get("ok") else 1
        if args.start_runtime:
            print(json.dumps(engine.start_managed(visible_terminal=args.terminal), indent=2))
            return 0
        if args.stop_runtime:
            print(json.dumps(engine.stop_managed(), indent=2))
            return 0
        if args.plan:
            payload = json.loads(Path(args.plan).read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise SetupError("invalid_plan", "The setup plan must be a JSON object")
            payload["confirm_download"] = bool(args.yes)
            payload["confirm_write"] = bool(args.yes)
            print(json.dumps(engine.apply(payload), indent=2))
            return 0

        import threading
        import time
        import webbrowser

        import uvicorn

        from local_model_router.service.app import create_app

        host = "127.0.0.1"
        port = int(os.environ.get("OBSERVER_PORT", "9000"))
        url = f"http://{host}:{port}/ui#/setup"

        def open_wizard() -> None:
            for _ in range(60):
                if _probe(f"http://{host}:{port}/health"):
                    webbrowser.open(url)
                    return
                time.sleep(0.25)

        threading.Thread(target=open_wizard, daemon=True).start()
        uvicorn.run(
            create_app(
                engine.config_path,
                setup_home=str(engine.home),
                setup_api_enabled=True,
            ),
            host=host,
            port=port,
        )
        return 0
    except (SetupError, OSError, ValueError, json.JSONDecodeError) as exc:
        code = getattr(exc, "code", "setup_failed")
        payload = exc.payload() if isinstance(exc, SetupError) else {"error": code, "detail": str(exc)}
        print(json.dumps(payload, indent=2))
        return 1


def cmd_update(args: argparse.Namespace) -> int:
    from local_model_router.setup import SetupError

    engine = _setup_engine()
    try:
        tag = str(args.tag or "").strip()
        status = engine.update_status()
        if tag:
            status = {**status, "requested_tag": tag}
        if args.check or (not tag and not status["update_available"]):
            print(json.dumps(status, indent=2))
            return 0
        if not args.yes:
            nxt = f"imperium update --tag {tag} --yes" if tag else "imperium update --yes"
            print(json.dumps({**status, "confirmation_required": True, "next": nxt}, indent=2))
            return 2
        runtime = engine._managed_runtime()
        if not runtime:
            raise SetupError("runtime_missing", "Install the recommended runtime before switching to latest")
        if tag:
            result = engine.install_runtime(str(runtime["backend"]), channel="pinned", tag=tag)
        else:
            result = engine.install_runtime(str(runtime["backend"]), channel="latest")
        print(json.dumps({"ok": True, "runtime": result}, indent=2))
        return 0
    except SetupError as exc:
        print(json.dumps(exc.payload(), indent=2))
        return 1


def cmd_rollback(_args: argparse.Namespace) -> int:
    from local_model_router.setup import SetupError

    try:
        print(json.dumps({"ok": True, "runtime": _setup_engine().rollback()}, indent=2))
        return 0
    except SetupError as exc:
        print(json.dumps(exc.payload(), indent=2))
        return 1


def cmd_calc(args: argparse.Namespace) -> int:
    from pathlib import Path
    import yaml

    from local_model_router.helpers.compute_calculator import (
        parse_workloads_spec,
        solve_fleet_allocation,
    )
    from local_model_router.helpers.compute_monitor import scan_hardware

    conf_path = Path(_resolve_config())
    fleet_conf: dict[str, Any] = {}
    if conf_path.is_file():
        with open(conf_path, encoding="utf-8") as fh:
            fleet_conf = yaml.safe_load(fh) or {}

    gpu_profiles_path = conf_path.parent / "hermes_gpu_profiles.yaml"
    gpu_profiles: dict[str, Any] | None = None
    gpu_slot_id = "slot_chat"
    default_prof: str | None = None
    if gpu_profiles_path.is_file():
        with open(gpu_profiles_path, encoding="utf-8") as fh:
            gpu_raw = yaml.safe_load(fh) or {}
        if isinstance(gpu_raw.get("profiles"), dict):
            gpu_profiles = gpu_raw["profiles"]
            gpu_slot_id = str(gpu_raw.get("slot_id") or "slot_chat")
            default_prof = str(gpu_raw.get("default_profile") or "") or None

    try:
        workloads = parse_workloads_spec(args.workloads) if args.workloads else None
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": "invalid_workloads", "detail": str(exc)}, indent=2))
        return 2

    selected_prof = (str(args.profile).strip() if args.profile else None) or default_prof
    if args.profile and gpu_profiles and selected_prof not in gpu_profiles:
        print(
            json.dumps(
                {"ok": False, "error": "invalid_gpu_profile", "allowed": sorted(gpu_profiles.keys())},
                indent=2,
            )
        )
        return 2

    healthy_ids: set[str] | None = None
    live_hw: dict[str, Any] | None = None
    if not args.no_live:
        healthy_ids = set()
        for sl in fleet_conf.get("active_slots") or []:
            if sl.get("enabled", True) and sl.get("port"):
                host = sl.get("host") or "127.0.0.1"
                if _probe(f"http://{host}:{sl['port']}/health"):
                    healthy_ids.add(str(sl.get("id") or ""))
        live_hw = scan_hardware().to_dict()
        if args.profile and default_prof and selected_prof != default_prof:
            healthy_ids.discard(gpu_slot_id)
            if live_hw.get("gpus"):
                live_hw["gpus"] = [
                    {**g, "free_vram_mb": g.get("total_vram_mb", 0), "used_vram_mb": 0}
                    for g in live_hw["gpus"]
                    if isinstance(g, dict)
                ]

    models_dir = (
        os.environ.get("LLAMA_MODELS_DIR", "").strip()
        or str((fleet_conf.get("global") or {}).get("models_dir", "") or "").strip()
        or None
    )
    res = solve_fleet_allocation(
        slots=fleet_conf.get("active_slots") or [],
        slot_defaults=fleet_conf.get("slot_defaults"),
        gpu_profiles=gpu_profiles,
        gpu_slot_id=gpu_slot_id,
        loaded_gpu_profile=selected_prof,
        healthy_slot_ids=healthy_ids,
        hardware_cfg=fleet_conf.get("hardware"),
        context_policy=fleet_conf.get("context_policy"),
        live_hardware=live_hw,
        workloads=workloads,
        models_dir=models_dir,
    )
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res["feasible"] else 1

    hb = res["hardware_budget"]
    print(
        f"Imperium Compute Solver | feasible={res['feasible']} | "
        f"VRAM usable={hb['vram_usable_before_mib']:.0f}->{hb['vram_remaining_after_mib']:.0f} MiB ({hb['vram_source']}) | "
        f"RAM usable={hb['ram_usable_before_mib']:.0f}->{hb['ram_remaining_after_mib']:.0f} MiB | "
        f"BW={hb['gpu_bandwidth_gbps']:.0f}/{hb['ram_bandwidth_gbps']:.0f} GB/s"
    )
    print("-" * 104)
    for s in res["slots"]:
        rc = s["reference_capacity"]
        st = s["reference_single_terminal"]
        print(
            f"[SLOT] {s['slot_id']:<12} {s['device'].upper():<3} res={str(s['resident']):<5} "
            f"model={s['model_id']} ({s['params_total_b']}B/{s['params_active_b']}B active, kv={s['kv_bytes_per_token']:.0f} B/tok) "
            f"| 1-term={st['estimated_tps_single']:.1f} tok/s | max_N={rc['max_feasible_terminals']} (bottleneck={rc['bottleneck']})"
        )
    print("-" * 104)
    for w in res["workloads"]:
        parts = [
            f"{p['slot_id']}x{p['allocated_terminals']} @ {p['solved_for_slot_concurrency']['estimated_tps_per_terminal']:.1f} tok/s "
            f"({p['solved_for_slot_concurrency']['estimated_wall_seconds']:.1f}s, +{p['solved_for_slot_concurrency']['marginal_memory_needed_mib']:.0f} MiB)"
            for p in w["placements"]
        ]
        joined = ", ".join(parts) if parts else "NONE"
        print(
            f"[TASK] {w['workload_id']:<18} ({w['task']}, req={w['requested_terminals']}) -> "
            f"{w['reason_code']:<21} | {joined}"
        )
    return 0 if res["feasible"] else 1


_COMMANDS = {
    "serve": cmd_serve,
    "shutdown": cmd_shutdown,
    "mcp": cmd_mcp,
    "doctor": cmd_doctor,
    "list-models": cmd_list_models,
    "test-route": cmd_test_route,
    "disclosure": cmd_disclosure,
    "evaluate-models": cmd_evaluate_models,
    "config-check": cmd_config_check,
    "setup": cmd_setup,
    "update": cmd_update,
    "rollback": cmd_rollback,
    "calc": cmd_calc,
}


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "serve"
    return _COMMANDS[command](args)


if __name__ == "__main__":
    raise SystemExit(main())
