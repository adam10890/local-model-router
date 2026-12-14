"""Hermetic tests for worker_dispatch.py and scribe_sink.py.

pnp, maakav and the worker CLIs are fakes in tests/, state in a temporary data dir. The
disclosure gate runs for real against this repo (local code only). No network, no real stores.
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
SKILL = TESTS.parent
SCRIPTS = SKILL / "scripts"
DISPATCH = SCRIPTS / "worker_dispatch.py"
FAKE_PNP = TESTS / "fake_pnp.py"
FAKE_WORKER = TESTS / "fake_worker.py"
MAAKAV = TESTS / "fake_maakav.py"
IMPERIUM = os.environ.get("IMPERIUM_REPO") or str(SKILL.parents[2])
CLEAN_TASK = "Write a function that parses CSV rows into dicts."
CLEAN_ACCEPT = "Two sample rows parse into two dicts with the same keys."
TOKEN = "sk-TESTTOKEN0123456789"

sys.path.insert(0, str(SCRIPTS))
import scribe_sink  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.jobs = root / "jobs"
        self.data = root / "data"
        self.target = root / "target"
        self.target.mkdir()
        self.data.mkdir()
        self.state = root / "pnp.json"
        self.marker = root / "marker.jsonl"
        worker = [sys.executable, str(FAKE_WORKER)]
        self.env = {
            **os.environ,
            "PNP_CMD": json.dumps([sys.executable, str(FAKE_PNP)]),
            "FAKE_PNP_STATE": str(self.state),
            "FAKE_WORKER_MARKER": str(self.marker),
            "FAKE_WORKER_EXIT": "0",
            "WORKER_JOBS_DIR": str(self.jobs),
            "WORKER_CMD_PI": json.dumps([*worker, "pi"]),
            "WORKER_CMD_CLAUDE": json.dumps([*worker, "claude"]),
            "WORKER_CMD_CODEX": json.dumps([*worker, "codex"]),
            "MAAKAV_PY": str(MAAKAV),
            "PERSONAL_DASHBOARD_DATA_DIR": str(self.data),
            "IMPERIUM_REPO": IMPERIUM,
            "SCRIBE_URL": "http://127.0.0.1:9/",
            "PYTHONIOENCODING": "utf-8",
        }
        self.env.pop("PERSONAL_DASHBOARD_REPO", None)
        self.env.pop("WORKER_PERSONAL_MARKERS", None)
        self.env.pop("IMPERIUM_API_KEY", None)
        self.cid = self.maakav("add", "--title", "Test commitment")["commitment_id"]

    def maakav(self, *args):
        p = subprocess.run(
            [sys.executable, str(MAAKAV), *args],
            env=self.env,
            capture_output=True,
            timeout=300,
        )
        return json.loads(p.stdout.decode("utf-8"))

    def dispatch(self, *args):
        p = subprocess.run(
            [sys.executable, str(DISPATCH), *args],
            env=self.env,
            capture_output=True,
            timeout=600,
        )
        return p.returncode, json.loads(p.stdout.decode("utf-8"))

    def launch(self, *extra, executor="auto", task=CLEAN_TASK, session=None):
        args = [
            "launch",
            "--executor",
            executor,
            "--task",
            task,
            "--acceptance",
            CLEAN_ACCEPT,
            "--target-dir",
            str(self.target),
            "--commitment-id",
            self.cid,
            *extra,
        ]
        if session:
            args += ["--pnp-session", session]
        return self.dispatch(*args)

    def stored(self):
        data = json.loads((self.data / "fake_maakav.json").read_text(encoding="utf-8"))
        return next(c for c in data["commitments"] if c["commitment_id"] == self.cid)

    def pnp_session(self, name):
        return json.loads(self.state.read_text(encoding="utf-8"))["sessions"][name][
            "sections"
        ]

    def marker_lines(self):
        if not self.marker.exists():
            return []
        return [
            json.loads(line)
            for line in self.marker.read_text(encoding="utf-8").splitlines()
        ]


class DispatchTests(Base):
    def test_personal_brief_blocked_for_claude(self):
        for extra in ([], ["--approve-cloud"]):
            rc, out = self.launch(
                *extra, executor="claude", task="Summarize about_user preferences"
            )
            self.assertEqual(rc, 3)
            self.assertTrue(out["blocked_by_disclosure"])
            self.assertFalse(out["overridable"])
            self.assertIn("path_marker:about_user", out["reason_codes"])
        self.assertFalse(self.marker.exists())

    def test_operator_markers_block_cloud(self):
        self.env["WORKER_PERSONAL_MARKERS"] = "secretproject"
        for extra in ([], ["--approve-cloud"]):
            rc, out = self.launch(
                *extra, executor="claude", task="Refactor secretproject parser"
            )
            self.assertEqual(rc, 3)
            self.assertFalse(out["overridable"])
            self.assertIn("path_marker:operator_marker", out["reason_codes"])
        self.assertFalse(self.marker.exists())
        self.env.pop("WORKER_PERSONAL_MARKERS")
        self.env["PERSONAL_DASHBOARD_REPO"] = str(self.data.parent / "tracker-repo")
        for extra in ([], ["--approve-cloud"]):
            rc, out = self.launch(
                *extra, executor="claude", task="Refactor tracker-repo parser"
            )
            self.assertEqual(rc, 3)
            self.assertFalse(out["overridable"])
            self.assertIn("path_marker:personal_workspace", out["reason_codes"])
        self.assertFalse(self.marker.exists())

    def test_secret_brief_never_overridable(self):
        for extra in ([], ["--approve-cloud"]):
            rc, out = self.launch(
                *extra, executor="claude", task=f"Call the API with key {TOKEN}"
            )
            self.assertEqual(rc, 3)
            self.assertFalse(out["overridable"])
            self.assertNotIn(TOKEN, json.dumps(out, ensure_ascii=False))
        self.assertFalse(self.marker.exists())
        self.assertEqual(list(self.jobs.iterdir()) if self.jobs.exists() else [], [])

    def test_auto_routing(self):
        rc, out = self.launch(task="Summarize about_user preferences")
        self.assertEqual((rc, out["executor"]), (0, "pi"))
        rc, out = self.launch("--heavy-code")
        self.assertEqual((rc, out["executor"]), (0, "claude"))
        rc, out = self.launch()
        self.assertEqual((rc, out["executor"]), (0, "pi"))
        self.assertEqual(
            [m["name"] for m in self.marker_lines()], ["pi", "claude", "pi"]
        )
        self.assertIn("parses CSV rows", self.marker_lines()[1]["stdin"])
        pi = self.marker_lines()[
            2
        ]  # brief text rides the RPC prompt, never argv (pi.cmd / cmd.exe)
        self.assertIn("parses CSV rows", pi["stdin"])
        self.assertIn("--mode", pi["argv"])
        self.assertNotIn("-p", pi["argv"])
        self.assertFalse(any("CSV" in arg for arg in pi["argv"]))

    def test_fellowship_resume_uses_checked_brief_and_existing_records(self):
        session = f"delegation_{self.cid}_parser_20261214"
        with mock.patch.dict(os.environ, self.env):
            scribe_sink.init_work_page(
                session, self.cid, "Parser", ["obsolete instruction"], ["plan"]
            )
        brief = self.target / "step.md"
        brief.write_text(f"{CLEAN_TASK}\n{CLEAN_ACCEPT}", encoding="utf-8")
        rc, out = self.dispatch(
            "launch", "--executor", "pi", "--target-dir", str(self.target),
            "--commitment-id", self.cid, "--pnp-session", session,
            "--step-id", "implement", "--brief-file", str(brief),
        )
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertEqual(self.stored()["pnp_session"], session)
        ledger = self.data / "fake_maakav.json"
        self.assertEqual(len(json.loads(ledger.read_text(encoding="utf-8"))["commitments"]), 1)
        notebooks = json.loads(self.state.read_text(encoding="utf-8"))["sessions"]
        self.assertEqual(list(notebooks), [session])
        self.assertIn("obsolete instruction", str(notebooks[session]))
        [worker] = self.marker_lines()
        self.assertEqual(worker["name"], "pi")
        self.assertIn(CLEAN_TASK, worker["stdin"])
        self.assertIn(CLEAN_ACCEPT, worker["stdin"])
        self.assertNotIn("obsolete instruction", worker["stdin"])

    def test_replaying_completed_step_never_starts_second_worker(self):
        rc, _ = self.launch(executor="pi", session="once")
        self.assertEqual(rc, 0)
        rc, out = self.launch(executor="pi", session="once")
        self.assertEqual((rc, out["error"]), (1, "notebook_step_unavailable"))
        self.assertEqual(len(self.marker_lines()), 1)

    def test_lifecycle_done_and_failed(self):
        rc, out = self.launch(executor="pi", session="slug-ok")
        self.assertEqual((rc, out["status"], out["exit_code"]), (0, "done", 0))
        done_job = out["job_id"]
        stored = self.stored()
        self.assertEqual(
            (stored["agent_status"], stored["pnp_session"]), ("done", "slug-ok")
        )
        self.assertIn("pnp:slug-ok", stored["completion_evidence"])
        sections = self.pnp_session("slug-ok")
        self.assertIn({"step_id": "s1", "status": "done"}, sections["execution_log"])
        self.assertTrue(sections["findings"])
        rc, stopped = self.dispatch("stop", "--job-id", done_job)
        self.assertEqual(
            (rc, stopped["status"], stopped["terminal"]), (0, "done", False)
        )
        self.assertEqual(self.stored()["agent_status"], "done")

        self.env["FAKE_WORKER_EXIT"] = "1"
        rc, out = self.launch(executor="pi", session="slug-bad")
        self.assertEqual((out["status"], out["exit_code"]), ("failed", 1))
        self.assertEqual(self.stored()["agent_status"], "failed")
        backtrack = [
            e.get("content", "") for e in self.pnp_session("slug-bad")["backtrack"]
        ]
        self.assertTrue(any(t.startswith("Step s1 failed") for t in backtrack))

    def test_background_launch_then_status(self):
        self.env["FAKE_MAAKAV_DELAY"] = "1"  # status must wait for the tracker
        rc, out = self.launch("--background", executor="pi", session="slug-bg")
        self.assertEqual(rc, 0)
        self.assertTrue(out["launched"])
        deadline = time.monotonic() + 20
        job = None
        while time.monotonic() < deadline:
            _, st = self.dispatch("status", "--commitment-id", self.cid)
            job = next(j for j in st["jobs"] if j["job_id"] == out["job_id"])
            if job["state"] != "running":
                break
            time.sleep(0.5)
        self.assertIsNotNone(job)
        self.assertEqual(job["state"], "done")
        self.assertEqual(self.stored()["agent_status"], "done")

    def test_pi_blocked_answer_marks_the_commitment_blocked(self):
        self.env["FAKE_WORKER_SAY"] = "BLOCKED: needs the DB password"
        rc, out = self.launch(executor="pi", session="slug-blocked")
        self.assertEqual(out["status"], "blocked")
        self.assertIn("BLOCKED: needs the DB password", out["tail"])
        self.assertEqual(self.stored()["agent_status"], "blocked")

    def test_stop_job_marks_the_commitment_cancelled(self):
        hold = [sys.executable, str(TESTS / "fake_pi_rpc.py"), "hold"]
        self.env["WORKER_CMD_PI"] = json.dumps(hold)
        rc, out = self.launch("--background", executor="pi", session="slug-stop")
        job = self.jobs / out["job_id"]
        deadline = time.monotonic() + 20

        def read(path):
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}

        while time.monotonic() < deadline and not read(job / "lease.json").get(
            "worker_pid"
        ):
            time.sleep(0.1)
        rc, stopped = self.dispatch("stop", "--job-id", out["job_id"])
        self.assertEqual((rc, stopped["status"]), (0, "cancelled"))
        while time.monotonic() < deadline and not (job / "result.json").is_file():
            time.sleep(0.1)
        self.assertEqual(read(job / "result.json").get("status"), "cancelled")
        self.assertEqual(self.stored()["agent_status"], "cancelled")
        _, again = self.dispatch("stop", "--job-id", out["job_id"])
        self.assertEqual((again["status"], again["terminal"]), ("cancelled", False))


class ScribeTests(Base):
    def serve(self, status, body):
        payload = body.encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/chat"

    def test_scribe_failures_skipped_success_used(self):
        pnp_env = {
            "PNP_CMD": self.env["PNP_CMD"],
            "FAKE_PNP_STATE": self.env["FAKE_PNP_STATE"],
        }
        with mock.patch.dict(os.environ, pnp_env):
            scribe_sink.init_work_page("scribe-test", "cid-1", "Goal text", [], ["s1"])
            for status in (503, 429):
                url = self.serve(status, '{"error": "busy"}')
                with mock.patch.dict(os.environ, {"SCRIBE_URL": url}):
                    r = scribe_sink.record_worker_outcome(
                        "scribe-test",
                        "s1",
                        "pi",
                        "done",
                        "Finished.",
                        [],
                        use_scribe_model=True,
                    )
                self.assertFalse(r["scribe_used"])
                self.assertTrue(r["ok"])
            url = self.serve(
                200, json.dumps({"choices": [{"message": {"content": "note"}}]})
            )
            with mock.patch.dict(os.environ, {"SCRIBE_URL": url}):
                r = scribe_sink.record_worker_outcome(
                    "scribe-test",
                    "s1",
                    "pi",
                    "done",
                    "Finished.",
                    [],
                    use_scribe_model=True,
                )
            self.assertTrue(r["scribe_used"])
        sections = self.pnp_session("scribe-test")
        findings = [e["content"] for e in sections["findings"] if "content" in e]
        self.assertEqual(len(findings), 4)  # three outcome notes plus one Scribe note
        self.assertIn("Scribe note: note", findings)
        self.assertEqual(
            sum(1 for e in sections["execution_log"] if e.get("status") == "done"), 1
        )


if __name__ == "__main__":
    unittest.main()
