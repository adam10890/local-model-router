"""Drive ImperiumStudio ``cmd_run`` without writing the Studio checkout.

``load_studio_module`` executes the checkout file in this process. The call
then replaces ``lock``, ``gpu_lease``, ``comfy_running``, ``queue_and_wait``,
and ``http`` for that call only. Intent is noted after the real ``resolve``
succeeds, which is the validated check before the GPU lease. A returned
renderer result records one completion. A terminal exception closes that
attempt. The permanent hook still belongs in ``studio.py``; this module does
not edit that file.
"""
from __future__ import annotations

import importlib.util
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterator, Mapping

from local_model_router.helpers.studio_lifecycle import StudioLifecycle

_PATCHED = (
    "resolve",
    "lock",
    "gpu_lease",
    "comfy_running",
    "queue_and_wait",
    "load_template",
    "http",
)


def load_studio_module(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("imperium_studio_cmd_run", path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def _quiet() -> Iterator[None]:
    yield


def run_observed_template(
    lifecycle: StudioLifecycle,
    studio: ModuleType,
    args: Any,
    *,
    job_id: str,
    intent_at: float,
    prompt_id: str,
    completed_at: float,
    isolated: bool,
    demand: Mapping[str, Any] | None,
    on_lease: Callable[[], None] | None = None,
    renderer: Callable[..., list] | None = None,
) -> dict[str, Any]:
    saved = {name: getattr(studio, name) for name in _PATCHED}
    noted = {"intent": False}
    rendered = {"ok": False}

    def resolve_proxy(*proxy_args: Any, **proxy_kwargs: Any) -> Any:
        value = saved["resolve"](*proxy_args, **proxy_kwargs)
        if not noted["intent"]:
            noted["intent"] = lifecycle.note_intent(job_id, at=intent_at) is not None
        return value

    @contextmanager
    def lease() -> Iterator[None]:
        if on_lease is not None:
            on_lease()
        yield

    def load_template(_name: str) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
        return {"prompt": "{{prompt}}"}, {"defaults": {}}

    def queue_proxy(workflow: dict, timeout: float) -> list:
        rendered["ok"] = True
        if renderer is None:
            return []
        return renderer(workflow, timeout)

    def http_blocked(*_proxy_args: Any, **_proxy_kwargs: Any) -> Any:
        raise AssertionError("studio http is stubbed")

    try:
        studio.load_template = load_template
        studio.resolve = resolve_proxy
        studio.lock = _quiet
        studio.gpu_lease = lease
        studio.comfy_running = _quiet
        studio.queue_and_wait = queue_proxy
        studio.http = http_blocked
        try:
            result = studio.cmd_run(args)
        except Exception:
            lifecycle.note_failure(job_id)
            raise
        if not rendered["ok"]:
            lifecycle.note_failure(job_id)
            learned = False
        else:
            learned = lifecycle.note_completion(
                job_id,
                prompt_id=prompt_id,
                at=completed_at,
                isolated=isolated,
                demand=demand,
            )
        return {
            "result": result,
            "learned": learned,
            "intent_before_lease": noted["intent"],
        }
    finally:
        for name, value in saved.items():
            setattr(studio, name, value)
