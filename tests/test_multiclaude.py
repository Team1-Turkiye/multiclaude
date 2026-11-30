"""End-to-end tests for the multiclaude engine, using tests/fake_claude.py instead of the real CLI.

Run with:  python3 -m unittest discover -s tests -v
"""
import calendar
import importlib.util
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "multiclaude.py"
FAKE = Path(__file__).resolve().parent / "fake_claude.py"


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")  # a zombie is dead, it is only waiting to be reaped


def wait_for(condition, seconds=30):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.2)
    return False


def load_engine():
    """Import multiclaude.py as a module, for tests that need to patch or call its internals."""
    spec = importlib.util.spec_from_file_location("multiclaude_engine", ENGINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MulticlaudeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.accounts = []
        for i in range(3):
            d = self.tmp / f"account{i}"
            d.mkdir()
            (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": f"user{i}@example.com"}}))
            self.accounts.append(str(d))
        self.log = self.tmp / "calls.jsonl"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli_env(self, limited=(), fail=(), env=None):
        """`env` overrides the defaults below; a value of None removes the variable."""
        full = {**os.environ,
                "MULTICLAUDE_CLAUDE_BIN": str(FAKE),
                "MULTICLAUDE_ACCOUNTS": ",".join(self.accounts),
                "FAKE_LOG": str(self.log),
                "FAKE_LIMITED_ACCOUNTS": ",".join(limited),
                "FAKE_FAIL_TASKS": ",".join(fail)}
        for key, value in (env or {}).items():
            if value is None:
                full.pop(key, None)
            else:
                full[key] = value
        return full

    def run_cli(self, *args, limited=(), fail=(), check=True, env=None, timeout=120):
        p = subprocess.run([sys.executable, str(ENGINE), *args], cwd=self.project,
                           env=self.cli_env(limited, fail, env), capture_output=True, text=True, timeout=timeout)
        if check and p.returncode != 0:
            self.fail(f"exit {p.returncode}\nstdout:\n{p.stdout}\nstderr:\n{p.stderr}")
        return p

    def write_plan(self, tasks, name="t"):
        path = self.tmp / "plan.json"
        path.write_text(json.dumps({"name": name, "context": "test project", "tasks": tasks}))
        return str(path)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def state(self):
        runs = sorted((self.project / ".multiclaude").glob("2*"))
        return json.loads((runs[-1] / "state.json").read_text())

    # ------------------------------------------------------------------

    def test_runs_dag_in_dependency_order(self):
        plan = self.write_plan([
            {"id": "core", "tier": "opus", "prompt": "core"},
            {"id": "tests", "tier": "sonnet", "depends_on": ["core"], "prompt": "tests"},
            {"id": "docs", "tier": "haiku", "prompt": "docs"},
        ])
        out = self.run_cli("run", plan).stdout
        self.assertTrue(all((self.project / f"{t}.txt").exists() for t in ("core", "tests", "docs")))
        order = [c["task"] for c in self.calls() if c["event"] == "done"]
        self.assertLess(order.index("core"), order.index("tests"))
        models = {c["task"]: c["model"] for c in self.calls()}
        self.assertEqual(models, {"core": "opus", "tests": "sonnet", "docs": "haiku"})
        self.assertIn("multiclaude report", out)
        self.assertTrue(all(t["status"] == "done" for t in self.state()["tasks"].values()))

    def test_limit_moves_session_to_another_account_and_resumes(self):
        plan = self.write_plan([{"id": "solo", "tier": "sonnet", "prompt": "x"}])
        self.run_cli("run", plan, limited=[self.accounts[0]])
        calls = self.calls()
        self.assertEqual(calls[0]["event"], "limit")
        self.assertEqual(calls[0]["account"], self.accounts[0])
        self.assertEqual(calls[-1]["event"], "done")
        self.assertNotEqual(calls[-1]["account"], self.accounts[0])
        self.assertIsNotNone(calls[-1]["resume"], "second attempt should resume the same session")
        self.assertEqual(self.state()["tasks"]["solo"]["status"], "done")

    def test_all_limited_no_wait_then_resume(self):
        plan = self.write_plan([{"id": "a", "tier": "sonnet", "prompt": "x"}])
        self.run_cli("run", plan, "--no-wait", limited=self.accounts)
        self.assertEqual(self.state()["tasks"]["a"]["status"], "pending")
        self.run_cli("resume")
        self.assertEqual(self.state()["tasks"]["a"]["status"], "done")
        self.assertIsNotNone(self.calls()[-1]["resume"])

    def test_failed_task_skips_dependents(self):
        plan = self.write_plan([
            {"id": "base", "tier": "sonnet", "prompt": "x"},
            {"id": "child", "tier": "sonnet", "depends_on": ["base"], "prompt": "y"},
            {"id": "other", "tier": "sonnet", "prompt": "z"},
        ])
        self.run_cli("run", plan, fail=["base"])
        tasks = self.state()["tasks"]
        self.assertEqual(tasks["base"]["status"], "failed")
        self.assertEqual(tasks["child"]["status"], "skipped")
        self.assertEqual(tasks["other"]["status"], "done")
        self.assertEqual(len([c for c in self.calls() if c["task"] == "base"]), 2, "retried once")

    def test_rejects_invalid_plans(self):
        for tasks in ([{"id": "a", "prompt": "x"}, {"id": "a", "prompt": "y"}],
                      [{"id": "a", "depends_on": ["nope"], "prompt": "x"}],
                      [{"id": "a", "tier": "gpt", "prompt": "x"}]):
            p = self.run_cli("run", self.write_plan(tasks), check=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("Plan error", p.stderr)

    # ------------------------------------------------------------------ plan validation

    def write_raw_plan(self, plan):
        path = self.tmp / "plan.json"
        path.write_text(plan if isinstance(plan, str) else json.dumps(plan))
        return str(path)

    def assert_plan_rejected(self, plan_path, *expected):
        p = self.run_cli("run", plan_path, check=False, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Plan error", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        for text in expected:
            self.assertIn(text, p.stderr)
        self.assertFalse((self.project / ".multiclaude").exists(), "a rejected plan must not create a run")

    def test_rejects_dependency_cycles_instead_of_hanging(self):
        cases = {
            "two tasks": ([{"id": "a", "depends_on": ["b"], "prompt": "x"},
                           {"id": "b", "depends_on": ["a"], "prompt": "y"}], "a -> b -> a"),
            "a task on itself": ([{"id": "a", "depends_on": ["a"], "prompt": "x"}], "a -> a"),
            "a cycle with a task behind it": ([{"id": "ok", "prompt": "x"},
                                               {"id": "a", "depends_on": ["b"], "prompt": "x"},
                                               {"id": "b", "depends_on": ["c"], "prompt": "y"},
                                               {"id": "c", "depends_on": ["b"], "prompt": "z"},
                                               {"id": "d", "depends_on": ["a"], "prompt": "w"}], "b -> c -> b"),
        }
        for name, (tasks, cycle) in cases.items():
            with self.subTest(name):
                self.assert_plan_rejected(self.write_plan(tasks), f"dependency cycle: {cycle}")

    def test_rejects_malformed_plans_with_a_clear_message(self):
        ok = {"id": "a", "prompt": "x"}
        cases = {
            "plan is not an object": [ok],
            "no tasks": {"name": "t"},
            "empty tasks": {"tasks": []},
            "tasks is not a list": {"tasks": {"a": ok}},
            "task is not an object": {"tasks": ["a"]},
            "missing id": {"tasks": [{"prompt": "x"}]},
            "missing prompt": {"tasks": [{"id": "a"}]},
            "blank prompt": {"tasks": [{"id": "a", "prompt": "  "}]},
            "bad effort": {"tasks": [{**ok, "effort": "ultra"}]},
            "tier is not a string": {"tasks": [{**ok, "tier": ["opus"]}]},
            "depends_on is not a list": {"tasks": [{**ok, "depends_on": "b"}]},
            "files is not a list": {"tasks": [{**ok, "files": "src/**"}]},
            "context is not a string": {"context": ["x"], "tasks": [ok]},
        }
        for name, plan in cases.items():
            with self.subTest(name):
                self.assert_plan_rejected(self.write_raw_plan(plan))

    def test_unreadable_plan_files_get_a_clear_message(self):
        self.assert_plan_rejected(str(self.tmp / "missing.json"), "cannot read")
        self.assert_plan_rejected(self.write_raw_plan("{not json"), "not valid JSON")

    def test_every_documented_effort_level_is_accepted_and_passed_on(self):
        levels = ("low", "medium", "high", "xhigh", "max")
        self.run_cli("run", self.write_plan([{"id": f"t_{lvl}", "effort": lvl, "prompt": "x"} for lvl in levels]))
        got = {c["task"]: c["effort"] for c in self.calls() if c["event"] == "done"}
        self.assertEqual(got, {f"t_{lvl}": lvl for lvl in levels})

    def test_rejects_non_positive_parallel(self):
        p = self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), "--parallel", "0",
                         check=False, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("at least 1", p.stderr)
        self.assertFalse((self.project / ".multiclaude").exists())

    # ------------------------------------------------------------------ crashes and a missing CLI

    def test_missing_claude_cli_exits_before_starting_anything(self):
        env = {"MULTICLAUDE_CLAUDE_BIN": str(self.tmp / "no-such-claude")}
        for args in (("run", self.write_plan([{"id": "a", "prompt": "x"}])), ("resume",)):
            with self.subTest(args[0]):
                p = self.run_cli(*args, env=env, check=False, timeout=30)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("Cannot find the Claude Code CLI", p.stderr)
                self.assertFalse((self.project / ".multiclaude").exists())

    def test_engine_error_in_a_worker_fails_the_task_instead_of_hanging(self):
        engine = load_engine()
        plan = {"name": "crash", "context": "", "tasks": [
            {"id": "a", "prompt": "x"},
            {"id": "b", "prompt": "y", "depends_on": ["a"]},
        ]}
        run = engine.Run.create(plan, self.project)
        accounts = [{"dir": d, "email": f"user{i}@example.com", "implicit_config": False,
                     "running": 0, "started": 0, "limited_until": 0} for i, d in enumerate(self.accounts)]

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        scheduler = engine.Scheduler(run, accounts, parallel=2, timeout=5, wait=False)
        with mock.patch.object(engine, "call_claude", boom):
            thread = threading.Thread(target=scheduler.loop, daemon=True)
            thread.start()
            thread.join(30)
        self.assertFalse(thread.is_alive(), "the scheduler hung after a worker thread crashed")
        self.assertEqual(run.tasks["a"]["status"], "failed")
        self.assertIn("boom", run.tasks["a"]["report"]["summary"])
        self.assertEqual(run.tasks["b"]["status"], "skipped")
        self.assertEqual([a["running"] for a in accounts], [0, 0, 0])

    # ------------------------------------------------------------------ stopping workers

    def test_timeout_stops_the_worker_and_everything_it_started(self):
        pidfile = self.tmp / "pids.txt"
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), "--timeout", "2",
                     env={"FAKE_HANG_TASKS": "a", "FAKE_PIDFILE": str(pidfile)}, timeout=90)
        pids = [int(x) for x in pidfile.read_text().split()]
        self.assertEqual(len(pids), 4, "two attempts, each with a worker and the child it started")
        self.assertTrue(wait_for(lambda: not any(pid_alive(p) for p in pids), 10), "a worker process survived")
        self.assertEqual(self.state()["tasks"]["a"]["status"], "failed")

    def test_ctrl_c_stops_the_workers_and_leaves_the_run_resumable(self):
        pidfile = self.tmp / "pids.txt"
        engine = subprocess.Popen([sys.executable, str(ENGINE), "run", self.write_plan([{"id": "a", "prompt": "x"}])],
                                  cwd=self.project, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                  env=self.cli_env(env={"FAKE_HANG_TASKS": "a", "FAKE_PIDFILE": str(pidfile)}))
        try:
            self.assertTrue(wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) == 2),
                            "the worker never started")
            pids = [int(x) for x in pidfile.read_text().split()]
            engine.send_signal(signal.SIGINT)
            engine.wait(timeout=30)
        finally:
            if engine.poll() is None:
                engine.kill()
        err = engine.stderr.read()
        engine.stderr.close()
        self.assertEqual(engine.returncode, 130, err)
        self.assertIn("multiclaude resume", err)
        self.assertTrue(wait_for(lambda: not any(pid_alive(p) for p in pids), 10), "a worker process survived")
        self.assertIn(self.state()["tasks"]["a"]["status"], ("pending", "running"))

    def test_a_closed_terminal_stops_the_workers(self):
        # Workers run in their own session, so the terminal's SIGHUP only reaches the engine; it must pass it on.
        pidfile = self.tmp / "pids.txt"
        engine = subprocess.Popen([sys.executable, str(ENGINE), "run", self.write_plan([{"id": "a", "prompt": "x"}])],
                                  cwd=self.project, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env=self.cli_env(env={"FAKE_HANG_TASKS": "a", "FAKE_PIDFILE": str(pidfile)}))
        try:
            self.assertTrue(wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) == 2),
                            "the worker never started")
            pids = [int(x) for x in pidfile.read_text().split()]
            engine.send_signal(signal.SIGHUP)
            engine.wait(timeout=30)
        finally:
            if engine.poll() is None:
                engine.kill()
        self.assertEqual(engine.returncode, 129)
        self.assertTrue(wait_for(lambda: not any(pid_alive(p) for p in pids), 10), "a worker process survived")

    # ------------------------------------------------------------------ file scopes

    def test_scope_overlap_is_found_without_inventing_any(self):
        overlap = load_engine().scopes_overlap
        overlapping = [
            ("package.json", "package.json"), ("src/**", "src/db/**"), ("src/db", "src/db/schema.ts"),
            ("src/*.ts", "src/index.ts"), ("src/**", "src/**/*.test.ts"), ("**", "docs/readme.md"),
            ("./src/", "src/a.ts"), ("src/*", "src/*.ts"), ("**/*.ts", "src/a.ts"),
        ]
        separate = [
            ("src/a/**", "src/b/**"), ("src/*.ts", "src/*.tsx"), ("src/*", "src/db/x.ts"),
            ("README.md", "docs/**"), ("src/db", "src/dbx/a.ts"), ("a.txt", "b.txt"),
        ]
        for a, b in overlapping:
            with self.subTest(a=a, b=b):
                self.assertTrue(overlap(a, b) and overlap(b, a))
        for a, b in separate:
            with self.subTest(a=a, b=b):
                self.assertFalse(overlap(a, b) or overlap(b, a))

    def test_tasks_that_can_run_together_must_not_share_files(self):
        shared = [{"id": "a", "prompt": "x", "files": ["src/**"]}, {"id": "b", "prompt": "y", "files": ["src/db/**"]}]
        self.assert_plan_rejected(self.write_plan(shared), "'a' and 'b' can run at the same time", "src/db/**")
        # Ordering them, directly or through a third task, makes the overlap fine.
        direct = [shared[0], {**shared[1], "depends_on": ["a"]}]
        chain = [shared[0], {"id": "m", "prompt": "m", "depends_on": ["a"]}, {**shared[1], "depends_on": ["m"]}]
        for name, tasks in (("directly", direct), ("through another task", chain)):
            with self.subTest(name):
                self.run_cli("run", self.write_plan(tasks, name=name.replace(" ", "-")))
        self.assertTrue(all(t["status"] == "done" for t in self.state()["tasks"].values()))

    def test_every_example_plan_is_valid(self):
        engine = load_engine()
        examples = sorted((ROOT / "examples").glob("*.json"))
        self.assertTrue(examples)
        for path in examples:
            with self.subTest(path.name):
                engine.validate_plan(json.loads(path.read_text()))

    def test_a_worker_that_changed_files_outside_its_scope_is_flagged(self):
        plan = self.write_plan([
            {"id": "a", "prompt": "x", "files": ["src/**"]},       # a.txt is not under src/
            {"id": "b", "prompt": "y", "files": ["b.txt"]},        # b.txt is its own file
            {"id": "c", "prompt": "z"},                            # no scope given: nothing to check
        ])
        out = self.run_cli("run", plan).stdout
        tasks = self.state()["tasks"]
        self.assertEqual((tasks["a"]["out_of_scope"], tasks["b"]["out_of_scope"], tasks["c"]["out_of_scope"]),
                         (["a.txt"], [], []))
        self.assertIn("Outside its scope: a.txt", out)
        self.assertEqual(tasks["a"]["status"], "done", "a warning, not a failure")

    def test_out_of_scope_handles_absolute_paths_and_folders(self):
        out_of_scope = load_engine().out_of_scope
        t = {"files": ["src/**", "docs"]}
        cwd = str(self.project)
        changed = ["src/a.ts", f"{cwd}/src/b.ts", "src/db", "docs/x/y.md", "./src/c.ts", f"{self.tmp}/elsewhere.txt", "README.md"]
        self.assertEqual(out_of_scope(t, changed, cwd), [f"{self.tmp}/elsewhere.txt", "README.md"])

    # ------------------------------------------------------------------ what workers may do

    def test_workers_may_not_rewrite_the_shared_tree(self):
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]))
        denied = self.calls()[-1]["disallowed"].split(",")
        for command in ("commit", "reset", "checkout", "stash", "clean", "rebase", "push"):
            for shape in (f"Bash(git {command}*)", f"Bash(git * {command} *)", f"Bash(git * {command})"):
                self.assertIn(shape, denied)

    def test_budget_is_passed_on_per_task_and_as_a_default(self):
        plan = self.write_plan([{"id": "a", "prompt": "x", "max_budget_usd": 0.5}, {"id": "b", "prompt": "y"}])
        self.run_cli("run", plan, "--max-budget-usd", "2.5")
        budgets = {c["task"]: c["max_budget"] for c in self.calls()}
        self.assertEqual(budgets, {"a": "0.5", "b": "2.5"})
        self.run_cli("run", self.write_plan([{"id": "c", "prompt": "z"}]))
        self.assertIsNone(self.calls()[-1]["max_budget"], "no budget unless asked for one")

    def test_resume_can_change_the_default_budget(self):
        plan = self.write_plan([{"id": "a", "prompt": "x"}])
        self.run_cli("run", plan, "--max-budget-usd", "1.5", "--no-wait", limited=self.accounts, check=False)
        self.assertEqual(self.calls()[-1]["max_budget"], "1.5")
        self.assertNotIn("max_budget_usd", self.state()["tasks"]["a"], "the CLI default is not frozen into the run")
        self.run_cli("resume", "--max-budget-usd", "5.5")
        self.assertEqual(self.calls()[-1]["max_budget"], "5.5")

    def test_a_task_that_ran_out_of_budget_is_not_retried(self):
        plan = self.write_plan([{"id": "a", "prompt": "x", "max_budget_usd": 1}, {"id": "b", "prompt": "y", "depends_on": ["a"]}])
        self.run_cli("run", plan, env={"FAKE_BUDGET_TASKS": "a"})
        tasks = self.state()["tasks"]
        self.assertEqual((tasks["a"]["status"], tasks["b"]["status"]), ("failed", "skipped"))
        self.assertIn("Reached maximum budget", tasks["a"]["report"]["summary"])
        self.assertIn("max_budget_usd", tasks["a"]["report"]["summary"])
        self.assertEqual(len(self.calls()), 1, "a second attempt would only spend the budget again")
        self.assertEqual(tasks["a"]["cost"], 1.2, "what the worker spent is still counted")

    def test_budgets_must_be_positive_numbers(self):
        for bad in (0, -1, "5", True, None, []):
            with self.subTest(bad=bad):
                self.assert_plan_rejected(self.write_raw_plan(
                    {"tasks": [{"id": "a", "prompt": "x", "max_budget_usd": bad}]}), "max_budget_usd")
        p = self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), "--max-budget-usd", "0",
                         check=False, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("greater than 0", p.stderr)

    # ------------------------------------------------------------------ telling errors apart

    def test_classify_tells_limits_logins_and_outages_apart(self):
        classify = load_engine().classify
        ok = {"is_error": False, "structured_output": {"status": "done"}}
        cases = [
            (ok, "ok"),
            ({"is_error": False}, "error"),
            ({"_timeout": True, "is_error": True}, "timeout"),
            ({"is_error": True, "api_error_status": 429, "result": "x"}, "limit"),
            ({"is_error": True, "result": "Claude AI usage limit reached|1790000000"}, "limit"),
            ({"is_error": True, "result": "You've hit your limit · resets 3pm (Europe/Istanbul)"}, "limit"),
            ({"is_error": True, "api_error_status": 401, "result": "x"}, "auth"),
            ({"is_error": True, "result": "Invalid API key · Please run /login"}, "auth"),
            ({"is_error": True, "result": "OAuth token has expired. Please run /login"}, "auth"),
            ({"is_error": True, "api_error_status": 529, "result": "x"}, "transient"),
            ({"is_error": True, "result": "Overloaded"}, "transient"),
            ({"is_error": True, "result": "Service Unavailable"}, "transient"),
            ({"is_error": True, "result": "Tool crashed"}, "error"),
            ({"is_error": True, "result": "failed at line 429 of build.log"}, "error"),  # "429" alone is not a limit
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(classify(data), expected)

    def test_limit_reset_time_is_read_from_the_message(self):
        engine = load_engine()
        now = calendar.timegm((2026, 11, 29, 10, 0, 0))  # 10:00 UTC
        day = 86400

        def at(hour, minute):
            return float(calendar.timegm((2026, 11, 29, hour, minute, 0)))

        cases = [
            ("usage limit reached|1790000000", 1790000000.0),
            ("hit your limit · resets 3pm (UTC)", at(15, 0)),
            ("resets 3:30pm (UTC)", at(15, 30)),
            ("resets 9am (UTC)", at(9, 0) + day),        # already past today: tomorrow
            ("resets 12am (UTC)", at(0, 0) + day),
            ("resets 12pm (UTC)", at(12, 0)),
            ("5-hour limit reached", None),
            ("resets 13pm (UTC)", None),
            ("resets 3:75pm (UTC)", None),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(engine.limit_reset(text, now), expected)

    def test_cooldown_follows_the_reset_time_and_falls_back_to_a_fixed_one(self):
        engine = load_engine()
        now = calendar.timegm((2026, 11, 29, 10, 0, 0))
        self.assertEqual(engine.cooldown_until(f"usage limit reached|{now + 3 * 3600}", now), now + 3 * 3600 + 60)
        for text in ("usage limit reached", f"usage limit reached|{now - 100}",
                     f"usage limit reached|{now + 30 * 86400}"):  # no time, already past, absurdly far
            with self.subTest(text=text):
                self.assertEqual(engine.cooldown_until(text, now), now + engine.LIMIT_COOLDOWN)

    def test_account_is_cooled_down_until_the_reset_time_in_the_message(self):
        engine = load_engine()
        reset = int(time.time()) + 3 * 3600
        run = engine.Run.create({"name": "r", "tasks": [{"id": "a", "prompt": "x"}]}, self.project)
        accounts = [{"dir": d, "email": f"user{i}@example.com", "implicit_config": False,
                     "running": 0, "started": 0, "limited_until": 0} for i, d in enumerate(self.accounts[:2])]

        def fake_call(account, t, prompt, cwd, sid, resume, timeout):
            if account is accounts[0]:
                return {"is_error": True, "session_id": sid, "result": f"Claude AI usage limit reached|{reset}"}
            return {"is_error": False, "session_id": sid, "structured_output": {
                "status": "done", "summary": "ok", "files_changed": [], "verification": "", "notes": ""}}

        scheduler = engine.Scheduler(run, accounts, parallel=1, timeout=5, wait=False)
        with mock.patch.object(engine, "call_claude", fake_call):
            thread = threading.Thread(target=scheduler.loop, daemon=True)
            thread.start()
            thread.join(30)
        self.assertEqual(run.tasks["a"]["status"], "done")
        self.assertEqual(accounts[0]["limited_until"], reset + 60)

    def test_account_that_is_not_logged_in_is_skipped_for_the_rest_of_the_run(self):
        plan = self.write_plan([{"id": "a", "prompt": "x"}, {"id": "b", "prompt": "y"}, {"id": "c", "prompt": "z"}])
        p = self.run_cli("run", plan, "--parallel", "1", env={"FAKE_AUTH_FAIL_ACCOUNTS": self.accounts[0]})
        self.assertTrue(all(t["status"] == "done" for t in self.state()["tasks"].values()))
        self.assertEqual(len([c for c in self.calls() if c["event"] == "auth"]), 1, "tried once, then left alone")
        self.assertIn("not logged in", p.stderr)
        self.assertIn("claude", p.stderr)

    def test_run_stops_with_a_clear_message_when_no_account_is_logged_in(self):
        p = self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), timeout=60,
                         env={"FAKE_AUTH_FAIL_ACCOUNTS": ",".join(self.accounts)})
        self.assertIn("No account is logged in", p.stderr)
        self.assertEqual(self.state()["tasks"]["a"]["status"], "pending")

    def test_an_overloaded_api_is_retried_without_cooling_down_the_account(self):
        self.accounts = self.accounts[:1]  # one account: a cooldown would stall the run
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), timeout=60,
                     env={"FAKE_OVERLOAD_FIRST": "3", "MULTICLAUDE_RETRY_DELAY": "0"})
        events = [c["event"] for c in self.calls()]
        self.assertEqual(events, ["overloaded"] * 3 + ["done"], "overload must not use up the error retries")
        self.assertEqual(self.state()["tasks"]["a"]["status"], "done")

    def test_a_task_gives_up_after_repeated_overload(self):
        plan = self.write_plan([{"id": "a", "prompt": "x"}, {"id": "b", "prompt": "y", "depends_on": ["a"]}])
        self.run_cli("run", plan, timeout=90, env={"FAKE_OVERLOAD_FIRST": "99", "MULTICLAUDE_RETRY_DELAY": "0"})
        tasks = self.state()["tasks"]
        self.assertEqual((tasks["a"]["status"], tasks["b"]["status"]), ("failed", "skipped"))
        self.assertEqual(len(self.calls()), 5)

    # ------------------------------------------------------------------ partial results

    def test_a_partial_result_is_shown_as_partial_and_passed_on_to_dependents(self):
        plan = self.write_plan([{"id": "a", "prompt": "x"}, {"id": "b", "prompt": "y", "depends_on": ["a"]}])
        out = self.run_cli("run", plan, env={"FAKE_PARTIAL_TASKS": "a"}).stdout
        tasks = self.state()["tasks"]
        self.assertEqual((tasks["a"]["status"], tasks["b"]["status"]), ("partial", "done"))
        self.assertIn("| partial |", out)
        self.assertIn("Partial: a", out)
        prompts = {json.loads(f.read_text().splitlines()[0])["task"]: json.loads(f.read_text().splitlines()[0])["prompt"]
                   for f in self.tmp.glob("account*/projects/*/*.jsonl")}
        self.assertIn("(PARTIAL", prompts["b"], "a dependent worker must be told its input is incomplete")

    # ------------------------------------------------------------------ sessions

    def test_a_worker_that_dies_without_output_is_resumed_in_the_same_session(self):
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), env={"FAKE_DIE_ONCE": "a"})
        died, done = [c for c in self.calls() if c["task"] == "a"]
        self.assertEqual((died["event"], done["event"]), ("died", "done"))
        self.assertTrue(died["new_session"], "the engine chooses the session id itself")
        self.assertEqual(done["resume"], died["new_session"], "the retry must continue the session that died")
        self.assertEqual(self.state()["tasks"]["a"]["session_id"], died["new_session"])

    def test_run_continues_the_same_session_after_the_engine_was_killed(self):
        pidfile = self.tmp / "pids.txt"
        plan = self.write_plan([{"id": "a", "prompt": "x"}])
        engine = subprocess.Popen([sys.executable, str(ENGINE), "run", plan], cwd=self.project,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env=self.cli_env(env={"FAKE_HANG_TASKS": "a", "FAKE_PIDFILE": str(pidfile)}))
        try:
            self.assertTrue(wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) == 2),
                            "the worker never started")
            worker = int(pidfile.read_text().split()[0])
            engine.kill()  # kill -9: nothing gets a chance to clean up
            engine.wait(timeout=10)
        finally:
            if engine.poll() is None:
                engine.kill()
            os.killpg(worker, signal.SIGKILL)
        sid = self.state()["tasks"]["a"]["session_id"]
        self.assertTrue(sid, "the session id must be on disk before the worker is started")
        self.run_cli("resume")
        last = self.calls()[-1]
        self.assertEqual((last["event"], last["resume"]), ("done", sid))
        self.assertEqual(self.state()["tasks"]["a"]["status"], "done")

    def test_a_lost_transcript_starts_a_new_session_with_the_same_id(self):
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), "--no-wait", limited=self.accounts)
        sid = self.state()["tasks"]["a"]["session_id"]
        for transcript in Path(self.tmp).glob("account*/projects/*/*.jsonl"):
            transcript.unlink()
        self.run_cli("resume")
        last = self.calls()[-1]
        self.assertEqual(last["event"], "done", self.calls())
        self.assertEqual((last["new_session"], last["resume"]), (sid, None))

    def test_migrating_a_session_keeps_the_project_folder_name_of_the_source(self):
        engine = load_engine()
        src, dst = self.tmp / "src", self.tmp / "dst"
        (src / "projects" / "some-other-slug").mkdir(parents=True)
        (src / "projects" / "some-other-slug" / "abc.jsonl").write_text("{}\n")
        self.assertTrue(engine.migrate_session("abc", str(src), str(dst), str(self.project)))
        self.assertTrue((dst / "projects" / "some-other-slug" / "abc.jsonl").exists())

    # ------------------------------------------------------------------ what a run leaves behind

    def run_dir(self):
        return sorted((self.project / ".multiclaude").glob("2*"))[-1]

    def test_every_worker_call_keeps_its_full_output(self):
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}, {"id": "b", "prompt": "y"}]), fail=["b"])
        logs = sorted((self.run_dir() / "logs").glob("*.json"))
        self.assertEqual([f.name for f in logs], ["a-1.json", "b-1.json", "b-2.json"])
        a, b = json.loads(logs[0].read_text()), json.loads(logs[1].read_text())
        self.assertEqual((a["task"], a["attempt"], a["kind"]), ("a", 1, "ok"))
        self.assertEqual(a["output"]["structured_output"]["status"], "done")
        self.assertEqual((b["kind"], b["output"]["result"]), ("error", "Tool crashed"))

    def test_a_task_id_cannot_make_a_log_leave_the_logs_folder(self):
        self.run_cli("run", self.write_plan([{"id": "../evil", "prompt": "x"}]))
        self.assertEqual([f.name for f in (self.run_dir() / "logs").glob("*")], [".._evil-1.json"])
        self.assertFalse((self.run_dir() / "evil-1.json").exists())

    def test_watch_shows_a_finished_run_and_returns(self):
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}, {"id": "b", "prompt": "y"}]), fail=["b"])
        out = self.run_cli("watch", timeout=30).stdout
        self.assertIn("1/2 done", out)
        self.assertIn("1 failed", out)
        self.assertRegex(out, r"✓ a\s+sonnet\s+done")
        self.assertRegex(out, r"✗ b\s+sonnet\s+failed\s+attempt 2")

    def test_watch_stops_when_no_engine_is_running_an_unfinished_run(self):
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]), "--no-wait", limited=self.accounts)
        out = self.run_cli("watch", timeout=30).stdout
        self.assertIn("0/1 done", out)
        self.assertIn("No multiclaude process is running this run", out)

    def test_watch_follows_a_live_run_until_the_engine_is_gone(self):
        pidfile = self.tmp / "pids.txt"
        engine = subprocess.Popen([sys.executable, str(ENGINE), "run", self.write_plan([{"id": "a", "prompt": "x"}])],
                                  cwd=self.project, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env=self.cli_env(env={"FAKE_HANG_TASKS": "a", "FAKE_PIDFILE": str(pidfile)}))
        watcher = None
        try:
            self.assertTrue(wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) == 2),
                            "the worker never started")
            watcher = subprocess.Popen([sys.executable, str(ENGINE), "watch", "--interval", "0.5"], cwd=self.project,
                                       stdout=subprocess.PIPE, text=True, env=self.cli_env())
            self.assertTrue(select.select([watcher.stdout], [], [], 20)[0], "watch printed nothing")
            self.assertIn("1 running", watcher.stdout.readline())
            self.assertIsNone(watcher.poll(), "watch must keep following a run that is still going")
            engine.send_signal(signal.SIGINT)  # the engine goes away, taking its worker with it
            engine.wait(timeout=30)
            rest = watcher.communicate(timeout=30)[0]
        finally:
            for proc in (engine, watcher):
                if proc is not None and proc.poll() is None:
                    proc.kill()
        self.assertIn("No multiclaude process is running this run", rest)
        self.assertEqual(watcher.returncode, 0)

    def test_doctor_passes_on_a_healthy_setup_without_spending_anything(self):
        out = self.run_cli("doctor").stdout
        self.assertIn("✓ Claude Code CLI: 0.0.0-fake", out)
        self.assertIn("✓ Accounts: 3 found", out)
        self.assertIn("Everything a run needs is in place", out)
        self.assertEqual(self.calls(), [], "without --probe no message is sent")

    def test_doctor_probe_tests_every_login_for_real(self):
        p = self.run_cli("doctor", "--probe", check=False, timeout=60,
                         env={"FAKE_AUTH_FAIL_ACCOUNTS": self.accounts[1], "FAKE_LIMITED_ACCOUNTS": self.accounts[2]})
        self.assertEqual(p.returncode, 1, p.stdout)
        lines = p.stdout.splitlines()
        self.assertTrue(any("✓ login: logged in and answering" in line for line in lines))
        self.assertTrue(any("✗ login: not logged in" in line and "/login" in line for line in lines))
        self.assertTrue(any("! login: logged in, but its usage limit is reached" in line for line in lines))
        self.assertIn("1 problem(s) to fix first", p.stdout)
        self.assertEqual(sorted(c["event"] for c in self.calls()), ["probe", "probe-auth", "probe-limit"])

    def test_doctor_reports_a_missing_cli_and_missing_accounts(self):
        env, _ = self.make_home()
        env["MULTICLAUDE_CLAUDE_BIN"] = str(self.tmp / "no-such-claude")
        p = self.run_cli("doctor", env=env, check=False, timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertIn("✗ Claude Code CLI", p.stdout)
        self.assertIn("✗ Accounts: No logged-in accounts found", p.stdout)
        self.assertIn("2 problem(s) to fix first", p.stdout)

    def test_version_is_reported(self):
        self.assertRegex(self.run_cli("--version").stdout, r"^multiclaude \d+\.\d+\.\d+")

    def test_state_files_carry_a_schema_version_and_newer_ones_are_refused(self):
        self.run_cli("run", self.write_plan([{"id": "a", "prompt": "x"}]))
        path = self.run_dir() / "state.json"
        state = json.loads(path.read_text())
        self.assertEqual(state["schema"], 1)
        del state["schema"]  # a run written before the version existed
        path.write_text(json.dumps(state))
        self.assertIn("multiclaude report", self.run_cli("status").stdout)
        state["schema"] = 99
        path.write_text(json.dumps(state))
        p = self.run_cli("status", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("newer multiclaude", p.stderr)

    # ------------------------------------------------------------------ the default account (~/.claude)

    def make_home(self, *, home_json=False, dir_json=False, second=False):
        """A fake $HOME laid out like the real CLI does it. Returns (env overrides, home)."""
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True)
        login = json.dumps({"oauthAccount": {"emailAddress": "default@example.com"}})
        if home_json:  # written by the CLI when CLAUDE_CONFIG_DIR is not set
            (home / ".claude.json").write_text(login)
        if dir_json:  # written by the CLI when CLAUDE_CONFIG_DIR=~/.claude is set
            (home / ".claude" / ".claude.json").write_text(login)
        if second:
            (home / ".claude_2").mkdir()
            (home / ".claude_2" / ".claude.json").write_text(
                json.dumps({"oauthAccount": {"emailAddress": "second@example.com"}}))
        return {"HOME": str(home), "MULTICLAUDE_ACCOUNTS": None, "CLAUDE_CONFIG_DIR": None}, home

    def test_default_account_is_found_through_home_claude_json(self):
        env, home = self.make_home(home_json=True)
        out = self.run_cli("accounts", env=env).stdout
        self.assertIn("default@example.com", out)
        self.assertIn(str(home / ".claude"), out)
        self.run_cli("run", self.write_plan([{"id": "solo", "prompt": "x"}]), env=env)
        call = self.calls()[-1]
        self.assertEqual(call["event"], "done")
        self.assertEqual(call["account"], str(home / ".claude"))
        self.assertFalse(call["config_dir_set"], "the default account must run with the CLI's own defaults")
        self.assertTrue(list((home / ".claude" / "projects").glob("*/*.jsonl")))

    def test_default_account_with_its_own_claude_json_still_gets_config_dir(self):
        env, home = self.make_home(dir_json=True)
        self.run_cli("run", self.write_plan([{"id": "solo", "prompt": "x"}]), env=env)
        call = self.calls()[-1]
        self.assertEqual(call["event"], "done")
        self.assertTrue(call["config_dir_set"])

    def test_limit_on_the_default_account_moves_the_session_to_another_account(self):
        env, home = self.make_home(home_json=True, second=True)
        self.run_cli("run", self.write_plan([{"id": "solo", "prompt": "x"}]), env=env,
                     limited=[str(home / ".claude")])
        calls = self.calls()
        self.assertEqual((calls[0]["event"], calls[0]["account"]), ("limit", str(home / ".claude")))
        self.assertEqual((calls[-1]["event"], calls[-1]["account"]), ("done", str(home / ".claude_2")))
        self.assertIsNotNone(calls[-1]["resume"], "second attempt should resume the same session")

    def test_no_login_anywhere_means_no_accounts(self):
        env, _ = self.make_home()
        p = self.run_cli("accounts", env=env, check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("No logged-in accounts", p.stderr)


if __name__ == "__main__":
    unittest.main()
