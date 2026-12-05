"""Host Scribe / Pi harness pins, plus the delegated-worker suite under pytest."""
import importlib.util
from pathlib import Path

from local_model_router.harnesses.profiles import HarnessProfiles

ROOT = Path(__file__).resolve().parents[1]
WORKER_TESTS = ROOT / "integrations" / "hermes" / "delegated-worker" / "tests" / "test_worker_dispatch.py"


def test_host_scribe_pi_and_docker_scribe_pins():
    profiles = HarnessProfiles.load(ROOT / "conf" / "harnesses.yaml")
    for harness_id, model, location in (
        ("pi", "slot_chat", "host"),
        ("scribe", "scribe", "host"),
        ("a0_scribe", "scribe", "docker"),
    ):
        assert profiles.resolve(harness_id).model == model
        assert profiles.get(harness_id).location == location


# ponytail: re-export the hermetic unittest classes so `pytest tests/` (and CI) runs them too.
_spec = importlib.util.spec_from_file_location("delegated_worker_tests", WORKER_TESTS)
_worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_worker)
DelegatedWorkerDispatchTests = _worker.DispatchTests
DelegatedWorkerScribeTests = _worker.ScribeTests
