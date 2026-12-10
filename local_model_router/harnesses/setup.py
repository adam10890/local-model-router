"""Secret-free setup manifests for dedicated harness connections."""
from __future__ import annotations

from typing import Any, Dict, Optional

from .profiles import HarnessProfile


def connection_base_url(profile: HarnessProfile, connection_name: str, *, port: int = 9000) -> str:
    host = "host.docker.internal" if profile.location == "docker" else "127.0.0.1"
    connection_path = "" if set(profile.connections) == {"default"} else f"/{connection_name}"
    return f"http://{host}:{port}/harnesses/{profile.harness_id}{connection_path}/v1"


def _setup(
    profile: HarnessProfile,
    connections: list[Dict[str, Any]],
    *,
    supports_vision: bool = False,
    context_length: Optional[int] = None,
) -> Dict[str, str]:
    first = connections[0]
    base_url = first["base_url"]
    vision_flag = "true" if supports_vision else "false"
    if profile.kind == "pi":
        return {
            "target": "~/.pi/agent/models.json and ~/.pi/agent/settings.json",
            "format": "json",
            "content": (
                '{"providers":{"lmm-router":{"baseUrl":"' + base_url
                + '","apiKey":"${ROUTER_API_KEY:-local}","api":"openai-completions",'
                '"models":[{"id":"local","name":"LMM Router"}]}}}'
            ),
        }
    if profile.kind == "hermes":
        # Shape aligned with Hermes Agent v0.21.0 custom / named OpenAI-compatible
        # providers (https://hermes-agent.nousresearch.com/docs/integrations/providers).
        lines = [
            "model:",
            "  default: local",
            "  provider: custom",
            f"  base_url: {base_url}",
            "  api_key: ${ROUTER_API_KEY:-local}",
        ]
        if context_length:
            lines.append(f"  context_length: {int(context_length)}")
        lines.extend([
            f"  supports_vision: {vision_flag}",
            "# Optional named entry (same endpoint). Prefer provider: custom above.",
            "providers:",
            "  imperium:",
            "    name: Imperium",
            f"    base_url: {base_url}",
            "    api_key: ${ROUTER_API_KEY:-local}",
            "    transport: chat_completions",
            "    default_model: local",
            "    models: [local, uncensored]",
            "    discover_models: true",
        ])
        return {
            "target": "Hermes model provider settings (%LOCALAPPDATA%\\hermes\\config.yaml on Windows)",
            "format": "yaml",
            "content": "\n".join(lines),
        }
    if profile.kind == "agent_zero":
        labels = {"chat": "Main model", "utility": "Utility model"}
        lines = ["Agent Zero v2.7: Settings > Agent > Models > Edit presets"]
        for item in connections:
            lines.append(
                f"{labels.get(item['name'], item['name'])}: "
                f"provider=other model=local api_base={item['base_url']} "
                "api_key=<A0_LMM_ROUTER_API_KEY, or local when auth is disabled>"
            )
        lines.append(
            "provider=other is Agent Zero's 'Other OpenAI compatible' provider "
            "and sets a0_api_mode=chat."
        )
        return {
            "target": "Agent Zero v2.7 Model Presets",
            "format": "text",
            "content": "\n".join(lines),
        }
    if profile.kind == "opencode":
        # Shape per OpenCode docs (opencode.ai/docs/providers, /migrate-v1), checked
        # 2026-12-03: V2 is current stable; the commented V1 block serves pinned 1.x
        # installs (e.g. Harness2's OpenCode 1.14 executor).
        caps = first.get("capabilities") or {}
        tools = "true" if caps.get("tools") else "false"
        return {
            "target": "~/.config/opencode/opencode.jsonc (or <project>/opencode.jsonc)",
            "format": "jsonc",
            "content": (
                "{\n"
                '  "$schema": "https://opencode.ai/config.json",\n'
                '  "model": "imperium/local",\n'
                '  "providers": {\n'
                '    "imperium": {\n'
                '      "name": "Imperium",\n'
                '      "package": "@opencode/ai/providers/openai-compatible",\n'
                '      "settings": {\n'
                f'        "baseURL": "{base_url}",\n'
                '        "apiKey": "{env:ROUTER_API_KEY}"\n'
                "      },\n"
                '      "models": {\n'
                '        "local": {\n'
                '          "name": "Imperium local",\n'
                f'          "capabilities": {{"tools": {tools}, "input": ["text"], "output": ["text"]}},\n'
                f'          "limit": {{"context": {context_length}, "output": 8192}}\n'
                "        }\n"
                "      }\n"
                "    }\n"
                "  }\n"
                "}\n"
                "// OpenCode 1.x (V1 schema) uses this shape instead:\n"
                '// {"provider": {"imperium": {"npm": "@ai-sdk/openai-compatible",\n'
                f'//   "api": "{base_url}", "options": {{"apiKey": "{{env:ROUTER_API_KEY}}"}},\n'
                '//   "models": {"local": {}}}}, "model": "imperium/local"}\n'
                "// Set ROUTER_API_KEY=local when router auth is disabled."
            ),
        }
    if profile.kind == "claude_code":
        return {
            "target": "LiteLLM Proxy config plus a separate claude-local launcher",
            "format": "yaml+powershell",
            "content": (
                "# litellm-config.yaml\n"
                "model_list:\n"
                "  - model_name: local\n"
                "    litellm_params:\n"
                "      model: openai/local\n"
                f"      api_base: {base_url}\n"
                "      api_key: ${ROUTER_API_KEY:-local}\n\n"
                "# Start: litellm --config litellm-config.yaml --port 4000\n"
                "$env:ANTHROPIC_BASE_URL='http://127.0.0.1:4000'\n"
                "$env:ANTHROPIC_AUTH_TOKEN='local'\n"
                "claude --model local"
            ),
        }
    return {
        "target": "OpenAI-compatible client settings",
        "format": "env",
        "content": (
            f"OPENAI_BASE_URL={base_url}\n"
            "OPENAI_API_KEY=${ROUTER_API_KEY:-local}\n"
            "OPENAI_MODEL=local"
        ),
    }


def _readiness_for_connection(
    connection: Dict[str, Any],
    verification: Dict[str, Any],
) -> Dict[str, Any]:
    caps = connection.get("capabilities") or {}
    state = str(verification.get("state") or "not_seen")
    pinned = str(connection.get("model") or "").strip()
    unmanaged_upstream = "/" in pinned and not pinned.startswith("alias:")
    configured = bool(pinned)
    reachable = state in {"connected", "seen", "verified", "client_verified", "text_ready"} or bool(
        verification.get("reachable_at")
    )
    completion_verified = state in {"verified", "client_verified", "text_ready"} or bool(
        verification.get("completion_verified_at")
    )
    client_verified = (
        state == "client_verified"
        or bool(verification.get("client_verified"))
        or bool(verification.get("client_verified_at"))
    )
    evidence_level = (
        "client_verified"
        if client_verified
        else "completion_verified"
        if completion_verified
        else "reachable"
        if reachable
        else "configured"
        if configured
        else "unconfigured"
    )
    return {
        "service_alive": True,
        "configured": configured,
        "reachable": reachable,
        "completion_verified": completion_verified,
        "client_verified": client_verified,
        "evidence_level": evidence_level,
        "upstream_connected": reachable,
        "model_ready": completion_verified,
        "vision_ready": bool(caps.get("vision")),
        "lifecycle_managed": not unmanaged_upstream,
        "repair_hint": (
            "Start the pinned local slot via fleet control when enabled"
            if not unmanaged_upstream
            else "Pinned upstream is not managed by Imperium; verify the upstream host directly"
        ),
    }


def setup_manifest(
    profile: HarnessProfile,
    *,
    auth_required: bool,
    verification_by_connection: Optional[Dict[str, Dict[str, Any]]] = None,
    capabilities_by_connection: Optional[Dict[str, Dict[str, bool]]] = None,
    context_by_connection: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    activity = verification_by_connection or {}
    caps_map = capabilities_by_connection or {}
    context_map = context_by_connection or {}
    connections = []
    for connection in profile.connections.values():
        caps = caps_map.get(
            connection.name,
            {"tools": False, "vision": False, "json_mode": True},
        )
        verification = activity.get(
            connection.name, {"state": "not_seen", "last_seen": None}
        )
        row = {
            **connection.describe(),
            "client_model": "local",
            "base_url": connection_base_url(profile, connection.name),
            "endpoints": ["models", "chat/completions"],
            "capabilities": caps,
            "verification": verification,
        }
        row["readiness"] = _readiness_for_connection(row, verification)
        connections.append(row)
    seen = [item["verification"] for item in connections if item["verification"]["last_seen"]]
    state = max(seen, key=lambda item: item["last_seen"]) if seen else {
        "state": "not_seen",
        "last_seen": None,
    }
    smoke_url = connections[0]["base_url"] + "/models"
    default_caps = connections[0].get("capabilities") or {}
    supports_vision = bool(default_caps.get("vision"))
    first_connection = next(iter(profile.connections.values()))
    raw_context = context_map.get(first_connection.name)
    try:
        context_length = int(raw_context) if raw_context else None
    except (TypeError, ValueError):
        context_length = None
    if context_length is not None and context_length <= 0:
        context_length = None
    return {
        "harness_id": profile.harness_id,
        "display_name": profile.display_name,
        "kind": profile.kind,
        "protocol": profile.protocol,
        "location": profile.location,
        "connections": connections,
        "authentication_required": auth_required,
        "setup": _setup(
            profile,
            connections,
            supports_vision=supports_vision,
            context_length=context_length,
        ),
        "smoke": f"curl {smoke_url}",
        "verification": state,
        "readiness": connections[0]["readiness"],
    }
