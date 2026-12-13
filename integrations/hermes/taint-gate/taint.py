"""Pure taint detection and write classification (no Hermes imports, unit-testable).

A session is *tainted* once any tool call in it pulls in content the operator did not write: web search,
pages or URLs outside the allowlist, Moltbook (always), the Moltbook skills, configured
cron jobs, files from untrusted folders (Downloads). In a tainted session, writes that persist into
future sessions (memory, skills, Hermes control files) are staged or blocked by the plugin.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

DEFAULT_ALLOWLIST = ("localhost", "127.0.0.1", "::1")
DEFAULT_UNTRUSTED_SKILLS = ("agent-platform-onboarding", "agent-security-defense")
DEFAULT_UNTRUSTED_CRON_JOBS = ()
DEFAULT_UNTRUSTED_DIRS = ("~/Downloads",)
ALWAYS_UNTRUSTED = ("moltbook",)  # substring anywhere in a call's arguments; never allowlistable

URL_RE = re.compile(r"""\b(?:https?|wss?|ftp)://[^\s'"<>()\[\]{}\x60|\\,;]+""", re.I)
# Commands / code that fetch from the network. A match with no parsable URL counts as untrusted.
NET_RE = re.compile(
    r"\b(?:curl|wget|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|Start-BitsTransfer|DownloadString|"
    r"DownloadFile|WebClient|urlopen|urllib\.request|requests\.(?:get|post|put|request|Session)|httpx|"
    r"aiohttp|http\.client|fetch\s*\(|playwright|selenium|git\s+clone)(?![\w-])", re.I)
# Hermes tools called from inside execute_code may not carry the session id; their names in code taint.
CODE_WEB_TOOL_RE = re.compile(r"\b(?:web_search|web_extract|browser_[a-z_]+|vision_analyze|video_analyze)\b")
CRON_SESSION_RE = re.compile(r"^cron_([0-9a-f]{6,})_\d{8}_\d{6}")

WEB_TOOLS = ("web_extract", "vision_analyze", "video_analyze")
SHELL_TOOLS = ("terminal", "execute_code", "process_manage")
PATH_TOOLS = ("read_file", "search_files")
FILE_WRITE_TOOLS = ("write_file", "patch")
SKILL_ACTIONS = ("create", "edit", "patch", "delete", "write_file", "remove_file")
SHELL_WRITE_RE = re.compile(
    r"(?:>|\bSet-Content\b|\bAdd-Content\b|\bOut-File\b|\bNew-Item\b|\bCopy-Item\b|\bMove-Item\b|"
    r"\bRemove-Item\b|\bRename-Item\b|\bcp\b|\bmv\b|\brm\b|\bdel\b|\bcopy\b|\bmove\b|\btee\b|\bsed\s+-i|"
    r"WriteAll(?:Text|Bytes|Lines)|write_text|write_bytes|open\([^)]*['\"][wax]|\bshutil\.|"
    r"\bos\.(?:remove|rename|replace|unlink)|\bgit\s+(?:checkout|reset|apply|restore|pull|merge|stash)\b)",
    re.I)


@dataclass
class Policy:
    allowlist: tuple = DEFAULT_ALLOWLIST
    untrusted_skills: tuple = DEFAULT_UNTRUSTED_SKILLS
    untrusted_cron_jobs: tuple = DEFAULT_UNTRUSTED_CRON_JOBS
    untrusted_dirs: tuple = DEFAULT_UNTRUSTED_DIRS
    untrusted_tools: tuple = ()
    taint_web_search: bool = True
    taint_on_delegate: bool = True
    trust_private_networks: bool = True
    protected_roots: tuple = field(default_factory=tuple)
    review_only_paths: tuple = ()

    @classmethod
    def from_settings(cls, get, protected_roots: Iterable[str] = ()) -> "Policy":
        """Build from a `get(key, default)` reader (PluginContext.get_config)."""
        def tup(key, default):
            value = get(key, None)
            return tuple(str(v) for v in value) if isinstance(value, (list, tuple)) else default

        def flag(key, default):
            value = get(key, None)
            return value if isinstance(value, bool) else default
        review_paths = get("review_only_paths", [])
        if not isinstance(review_paths, (list, tuple)) or any(
            not isinstance(path, str) or not norm_path(path.strip()) or path.strip() in (".", "..") for path in review_paths
        ):
            raise ValueError("review_only_paths must be a list of non-empty paths")
        return cls(
            allowlist=tup("allowlist", DEFAULT_ALLOWLIST),
            untrusted_skills=tup("untrusted_skills", DEFAULT_UNTRUSTED_SKILLS),
            untrusted_cron_jobs=tup("untrusted_cron_jobs", DEFAULT_UNTRUSTED_CRON_JOBS),
            untrusted_dirs=tup("untrusted_dirs", DEFAULT_UNTRUSTED_DIRS),
            untrusted_tools=tup("untrusted_tools", ()),
            taint_web_search=flag("taint_web_search", True),
            taint_on_delegate=flag("taint_on_delegate", True),
            trust_private_networks=flag("trust_private_networks", True),
            protected_roots=tuple(protected_roots),
            review_only_paths=tuple(p.strip() for p in review_paths),
        )


def norm_path(p: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(p))).replace("\\", "/").rstrip("/").lower()


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def url_allowed(url: str, policy: Policy) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host or any(m in url.lower() for m in ALWAYS_UNTRUSTED):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or (policy.trust_private_networks and ip.is_private):
            return True
    except ValueError:
        if policy.trust_private_networks and (host.endswith(".local") or host.endswith(".lan")):
            return True
    path = (parts.path or "/").lower()
    for entry in policy.allowlist:
        e_host, _, e_path = entry.lower().strip().partition("/")
        if not e_host or not (host == e_host or host.endswith("." + e_host)):
            continue
        if not e_path:
            return True
        prefix = "/" + e_path.strip("/")
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or url[:60]
    except ValueError:
        return url[:60]


def _first_bad(urls: list, policy: Policy) -> Optional[str]:
    return next((u for u in urls if not url_allowed(u, policy)), None)


def detect(tool_name: str, args: Any, policy: Policy) -> list:
    """Reasons this call taints its session; empty list when it does not."""
    args = args if isinstance(args, dict) else {}
    name = str(tool_name or "")
    reasons: list = []

    if name == "tool_call":  # Tool Search bridge: inspect each underlying call too
        for item in args.get("calls") or []:
            if isinstance(item, dict):
                inner = item.get("arguments")
                if isinstance(inner, str):
                    try:
                        inner = json.loads(inner)
                    except ValueError:
                        inner = {"raw": inner}
                reasons += detect(str(item.get("name") or ""), inner, policy)
        return list(dict.fromkeys(reasons))

    blob = " ".join(_strings(args))
    low = blob.lower()
    for marker in ALWAYS_UNTRUSTED:
        if marker in low:
            reasons.append(f"{name}: {marker}")

    if any(name == t or (t.endswith("*") and name.startswith(t[:-1])) for t in policy.untrusted_tools):
        reasons.append(f"{name}: untrusted tool")
    elif name == "web_search":
        if policy.taint_web_search:
            reasons.append("web_search")
    elif name.startswith("browser_"):
        urls = URL_RE.findall(blob)
        bad = _first_bad(urls, policy)
        if bad:
            reasons.append(f"{name}: {_host(bad)}")
        elif not urls:
            reasons.append(f"{name}: page not known")
    elif name in WEB_TOOLS or name.startswith("web_"):
        bad = _first_bad(URL_RE.findall(blob), policy)
        if bad:
            reasons.append(f"{name}: {_host(bad)}")
    elif name in SHELL_TOOLS:
        if NET_RE.search(blob):
            urls = URL_RE.findall(blob)
            bad = _first_bad(urls, policy)
            if bad:
                reasons.append(f"{name}: {_host(bad)}")
            elif not urls:
                reasons.append(f"{name}: network call, host unknown")
        if name == "execute_code" and CODE_WEB_TOOL_RE.search(blob):
            reasons.append("execute_code: web tool")
    elif name == "skill_view" or name.startswith("skills_"):
        skill = str(args.get("name") or "").lower()
        if any(skill == s.lower() for s in policy.untrusted_skills):
            reasons.append(f"{name}: {skill}")
    elif name == "delegate_task" and policy.taint_on_delegate:
        tasks = args.get("tasks")
        for task in tasks if isinstance(tasks, list) and tasks else [args]:
            ts = task.get("toolsets") if isinstance(task, dict) else None
            if not isinstance(ts, list) or any(str(t).startswith(("web", "browser")) for t in ts):
                reasons.append("delegate_task: subagent may browse")
                break

    if name in PATH_TOOLS or name in SHELL_TOOLS:
        npath = low.replace("\\", "/")
        for d in policy.untrusted_dirs:
            if norm_path(d) in npath:
                reasons.append(f"{name}: file from {d}")
                break
        if name in PATH_TOOLS:
            for s in policy.untrusted_skills:
                if f"/{s.lower()}/" in npath:
                    reasons.append(f"{name}: skill {s}")
                    break
    return list(dict.fromkeys(reasons))


def cron_job_of(session_id: str) -> Optional[str]:
    m = CRON_SESSION_RE.match(session_id or "")
    return m.group(1) if m else None


def _markers(roots: Iterable[str]) -> list:
    """Last two path parts of each protected root ('hermes/skills'), matched inside any spelling
    of the path (absolute, %LOCALAPPDATA%, forward or back slashes)."""
    out = []
    for r in roots:
        parts = [p for p in norm_path(r).split("/") if p]
        if parts:
            out.append("/".join(parts[-2:]))
    return out


def write_kind(tool_name: str, args: Any, policy: Policy) -> Optional[str]:
    """What persistent write this call makes: 'memory', 'skills', 'file' (write_file/patch into a
    protected root) or 'shell' for a protected root, 'review' for an always-held destination; None otherwise."""
    args = args if isinstance(args, dict) else {}
    name = str(tool_name or "")
    if name == "memory":
        return "memory"
    if name == "skill_manage":
        if args.get("operations") is not None or str(args.get("action") or "") in SKILL_ACTIONS:
            return "skills"
        return None
    if name not in FILE_WRITE_TOOLS and name not in SHELL_TOOLS:
        return None
    if name in FILE_WRITE_TOOLS:
        # Multi-file patches can carry paths in the diff instead of a path argument.
        targets = [str(args.get(k) or "") for k in ("path", "file_path")]
        if name == "patch":
            targets.extend(re.findall(
                r"(?m)^\*{3} (?:Add File|Update File|Delete File|Move to):\s*(.+)$",
                str(args.get("patch") or args.get("input") or ""),
            ))
        direct = [norm_path(os.path.normpath(t.strip().replace("\\", "/"))) for t in targets if t.strip()]
        text = "\n".join(direct)
        kind = "file"
    else:
        text = " ".join(_strings(args)).replace("\\", "/").lower()
        if not SHELL_WRITE_RE.search(text):
            return None
        direct = []
        kind = "shell"
    # A review-only target cannot be edited through file tools even in a clean session.
    # Match a path component boundary, including workspace-relative paths.
    for marker in _markers(policy.review_only_paths):
        if re.search(r"(?:^|[/\s'\"])" + re.escape(marker) + r"(?=$|[/\s'\";])", text):
            return "review"
        leaf = marker.rsplit("/", 1)[-1]
        if any(t == leaf or t.startswith(leaf + "/") for t in direct):
            return "review"
    if any(m in text for m in _markers(policy.protected_roots)):
        return kind
    return None
