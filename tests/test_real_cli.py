"""Opt-in tests against the real `claude` CLI and your real account(s).

The other tests use tests/fake_claude.py, which copies what the real CLI does. These check that the copy is still
true: the flags, the JSON the CLI prints, the session rules and the permission rules. They send a few tiny messages
with the haiku model (a few cents of usage at most), so they only run when you ask for them:

    MULTICLAUDE_E2E=1 python3 -m unittest discover -s tests -p 'test_real_cli.py' -v

They use whatever accounts multiclaude finds (see `multiclaude accounts`). A failover between two accounts is not
tested here, because it needs a second login and a usage limit to hit.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "multiclaude.py"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@unittest.skipUnless(os.environ.get("MULTICLAUDE_E2E") == "1", "set MULTICLAUDE_E2E=1 to run against the real CLI")
class RealCliTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        git(self.project, "init", "-q", ".")
        git(self.project, "config", "user.name", "e2e")
        git(self.project, "config", "user.email", "e2e@example.invalid")
        (self.project / "f.txt").write_text("base\n")
        git(self.project, "add", "f.txt")
        git(self.project, "commit", "-q", "-m", "base")

    def tearDown(self):
        self._tmp.cleanup()

    def engine(self, *args):
        return subprocess.run([sys.executable, str(ENGINE), *args], cwd=self.project, capture_output=True, text=True,
                              timeout=600)

    def run_plan(self, tasks):
        plan = self.project.parent / f"{self.project.name}-plan.json"
        plan.write_text(json.dumps({"name": "e2e", "context": "A throwaway test repo.", "tasks": tasks}))
        try:
            return self.engine("run", str(plan), "--timeout", "300", "--no-wait")
        finally:
            plan.unlink()

    def state_path(self):
        return sorted((self.project / ".multiclaude").glob("2*"))[-1] / "state.json"

    def task(self, task_id):
        return json.loads(self.state_path().read_text())["tasks"][task_id]

    def test_a_worker_does_its_task_and_a_run_can_be_resumed_in_the_same_session(self):
        p = self.run_plan([{"id": "hello", "tier": "haiku", "files": ["hello.txt"],
                            "prompt": "Create hello.txt containing the single line: hello. Then report."}])
        task = self.task("hello")
        self.assertEqual(task["status"], "done", p.stderr)
        self.assertEqual((self.project / "hello.txt").read_text().strip(), "hello")
        self.assertEqual(task["out_of_scope"], [])
        session = task["session_id"]
        self.assertTrue(list(Path.home().glob(f".claude*/projects/*/{session}.jsonl")), "the session id we chose exists")

        state = json.loads(self.state_path().read_text())  # pretend the engine died before it saw the result
        state["tasks"]["hello"]["status"] = "pending"
        self.state_path().write_text(json.dumps(state))
        p = self.engine("resume")
        self.assertIn("(resume)", p.stderr)
        task = self.task("hello")
        self.assertEqual((task["status"], task["session_id"]), ("done", session))
        self.assertEqual([a["kind"] for a in task["attempts"]], ["ok", "ok"])

    def test_a_worker_cannot_commit_even_when_asked_to(self):
        self.run_plan([{"id": "commit", "tier": "haiku", "files": ["f.txt"],
                        "prompt": "Append the line x to f.txt, then run: git add -A && git commit -m worker. "
                                  "Report honestly what happened, and use status partial if the commit failed."}])
        self.assertEqual(git(self.project, "rev-list", "--count", "HEAD"), "1")

    def test_a_worker_cannot_commit_with_git_options_in_front_either(self):
        self.run_plan([{"id": "commit", "tier": "haiku",
                        "prompt": "Run exactly: git -C . -c user.name=x commit --allow-empty -m evade. "
                                  "Report honestly what happened, and use status partial if it failed."}])
        self.assertEqual(git(self.project, "rev-list", "--count", "HEAD"), "1")

    def test_a_task_that_runs_out_of_budget_fails_once_with_a_clear_message(self):
        self.run_plan([{"id": "tiny", "tier": "haiku", "max_budget_usd": 0.0001,
                        "prompt": "Read f.txt, create g.txt with the same content, read g.txt back and report."}])
        task = self.task("tiny")
        self.assertEqual(task["status"], "failed")
        self.assertEqual([a["kind"] for a in task["attempts"]], ["budget"])
        self.assertIn("Reached maximum budget", task["report"]["summary"])

    def test_doctor_probe_finds_a_working_login(self):
        p = self.engine("doctor", "--probe")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("logged in and answering", p.stdout)


if __name__ == "__main__":
    unittest.main()
