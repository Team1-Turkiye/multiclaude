#!/usr/bin/env python3
"""Stand-in for the `claude` CLI used by the test suite.

Reads the prompt from stdin, writes `<task-id>.txt` into the cwd, stores a fake
session transcript under $CLAUDE_CONFIG_DIR/projects/<slug>/ and prints a
`--output-format json` style result. Like the real CLI it uses ~/.claude when
CLAUDE_CONFIG_DIR is not set, accepts `--session-id` for a new session and
`--resume` for an existing one, and answers the two session mistakes with the
same plain-text errors.

Behaviour is controlled by env vars (comma-separated lists unless noted):
  FAKE_LIMITED_ACCOUNTS  config dirs that answer with a usage-limit error
  FAKE_LIMIT_MESSAGE     text of that limit error (default: "Claude AI usage limit reached")
  FAKE_AUTH_FAIL_ACCOUNTS  config dirs that answer with a "please log in" error (HTTP 401)
  FAKE_OVERLOAD_FIRST    number: the first N calls (any account) fail with an "Overloaded" error (HTTP 529)
  FAKE_FAIL_TASKS        task ids that always fail with a non-limit error
  FAKE_DIE_ONCE          task ids whose first call dies without any output, after the transcript exists
  FAKE_HANG_TASKS        task ids that start a child process and then never finish
  FAKE_PARTIAL_TASKS     task ids that report status "partial"
  FAKE_BUDGET_TASKS      task ids that stop with the real CLI's "maximum budget reached" error (no `result` field)
  FAKE_PIDFILE           file that receives the pids of a hanging worker and its child
  FAKE_LOG               file to append one JSON line per invocation to
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

args = sys.argv[1:]
if "--version" in args:
    print("0.0.0-fake (Claude Code)")
    sys.exit(0)
cfg_env = os.environ.get("CLAUDE_CONFIG_DIR")
cfg = cfg_env or os.path.join(os.path.expanduser("~"), ".claude")  # the real CLI defaults to ~/.claude
cwd = os.getcwd()
prompt = sys.stdin.read()


def opt(name):
    return args[args.index(name) + 1] if name in args else None


def env_list(name):
    return [x for x in os.environ.get(name, "").split(",") if x]


resume, new_sid, model, effort = opt("--resume"), opt("--session-id"), opt("--model"), opt("--effort")
slug = re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(cwd))
proj = Path(cfg) / "projects" / slug
sid = None


def log(event):
    if os.environ.get("FAKE_LOG"):
        with open(os.environ["FAKE_LOG"], "a") as f:
            f.write(json.dumps({"account": cfg, "model": model, "resume": resume, "effort": effort,
                                "session": sid, "new_session": new_sid, "config_dir_set": bool(cfg_env),
                                "disallowed": opt("--disallowedTools"), "max_budget": opt("--max-budget-usd"),
                                **event}) + "\n")


def fail(payload):
    print(json.dumps({"is_error": True, "session_id": sid, **payload}))
    sys.exit(1)


if not resume and "# Your task" not in prompt:  # `multiclaude doctor --probe`: one tiny message, no task
    if cfg in env_list("FAKE_AUTH_FAIL_ACCOUNTS"):
        log({"event": "probe-auth"})
        fail({"api_error_status": 401, "result": "Invalid API key · Please run /login"})
    if cfg in env_list("FAKE_LIMITED_ACCOUNTS"):
        log({"event": "probe-limit"})
        fail({"api_error_status": 429, "result": os.environ.get("FAKE_LIMIT_MESSAGE", "Claude AI usage limit reached")})
    log({"event": "probe"})
    print(json.dumps({"is_error": False, "result": "OK", "session_id": str(uuid.uuid4())}))
    sys.exit(0)

if resume:
    transcript = proj / f"{resume}.jsonl"
    if not transcript.exists():
        log({"event": "missing-session"})
        print(f"No conversation found with session ID: {resume}")
        sys.exit(1)
    task_id = json.loads(transcript.read_text().splitlines()[0])["task"]
    sid = resume
else:
    task_id = re.search(r"# Your task \(([^)]+)\)", prompt).group(1)
    sid = new_sid or str(uuid.uuid4())
    transcript = proj / f"{sid}.jsonl"
    if new_sid and transcript.exists():
        log({"event": "session-in-use", "task": task_id})
        print(f"Error: Session ID {sid} is already in use.")
        sys.exit(1)
    proj.mkdir(parents=True, exist_ok=True)
    transcript.write_text(json.dumps({"task": task_id, "prompt": prompt}) + "\n")

if task_id in env_list("FAKE_FAIL_TASKS"):
    log({"event": "error", "task": task_id})
    fail({"result": "Tool crashed"})

if task_id in env_list("FAKE_DIE_ONCE"):
    marker = Path(f"{os.environ['FAKE_LOG']}.died-{task_id}")
    if not marker.exists():
        marker.write_text("x")
        log({"event": "died", "task": task_id})
        sys.exit(1)  # no JSON at all, like a killed process

if task_id in env_list("FAKE_HANG_TASKS"):
    child = subprocess.Popen(["sleep", "600"])
    if os.environ.get("FAKE_PIDFILE"):
        with open(os.environ["FAKE_PIDFILE"], "a") as f:
            f.write(f"{os.getpid()}\n{child.pid}\n")
    log({"event": "hang", "task": task_id})
    time.sleep(600)

if task_id in env_list("FAKE_BUDGET_TASKS"):
    log({"event": "budget", "task": task_id})
    fail({"subtype": "error_max_budget_usd", "terminal_reason": "budget_exhausted",
          "errors": ["Reached maximum budget ($1.0)"], "total_cost_usd": 1.2})

if cfg in env_list("FAKE_AUTH_FAIL_ACCOUNTS"):
    log({"event": "auth", "task": task_id})
    fail({"api_error_status": 401, "result": "Invalid API key · Please run /login"})

overload = int(os.environ.get("FAKE_OVERLOAD_FIRST") or 0)
if overload:
    counter = Path(f"{os.environ['FAKE_LOG']}.overloads")
    seen = int(counter.read_text()) if counter.exists() else 0
    if seen < overload:
        counter.write_text(str(seen + 1))
        log({"event": "overloaded", "task": task_id})
        fail({"api_error_status": 529, "result": "Overloaded"})

if cfg in env_list("FAKE_LIMITED_ACCOUNTS"):
    log({"event": "limit", "task": task_id})
    fail({"api_error_status": 429, "result": os.environ.get("FAKE_LIMIT_MESSAGE", "Claude AI usage limit reached"),
          "total_cost_usd": 0.01})

Path(cwd, f"{task_id}.txt").write_text(f"done by {cfg}\n")
status = "partial" if task_id in env_list("FAKE_PARTIAL_TASKS") else "done"
log({"event": "done", "task": task_id})
print(json.dumps({
    "is_error": False, "session_id": sid, "total_cost_usd": 0.02, "result": "ok",
    "structured_output": {"status": status, "summary": f"{task_id} finished", "files_changed": [f"{task_id}.txt"],
                          "verification": "fake", "notes": "left a TODO" if status == "partial" else ""},
}))
