#!/usr/bin/env python3
"""multiclaude: run a project plan (a task DAG) in parallel across multiple
Claude Code accounts. Each task runs on its own model tier (opus/sonnet/haiku).
If an account hits its usage limit, the task's session is moved to another
account and continues FROM THE SAME POINT.

Commands:
  multiclaude run plan.json        run a plan
  multiclaude resume [run_dir]     continue the latest (or given) unfinished run
  multiclaude status [run_dir]     print the run report
  multiclaude watch [run_dir]      follow a run until it ends
  multiclaude accounts             list discovered accounts
  multiclaude doctor [--probe]     check the setup: CLI, accounts, logins

Plan format (JSON):
{
  "name": "short-name",
  "context": "Shared project context given to every task (keep it short)",
  "tasks": [
    {"id": "db", "title": "...", "tier": "opus|sonnet|haiku", "effort": "high (optional)",
     "depends_on": [], "files": ["src/db/**"], "prompt": "Clear, self-contained instructions",
     "use_skills": false}
  ]
}

Accounts are separate CLAUDE_CONFIG_DIRs (default: ~/.claude and ~/.claude_*),
override with MULTICLAUDE_ACCOUNTS=dir1,dir2,...
"""
from __future__ import annotations

import argparse
import atexit
import fcntl
import glob
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

__version__ = "0.1.0"
STATE_SCHEMA = 1  # bump when state.json changes in a way an older multiclaude cannot read

CLAUDE_BIN = os.environ.get("MULTICLAUDE_CLAUDE_BIN", "claude")
DEFAULT_BUDGET_USD = None  # --max-budget-usd: the cap for tasks without their own max_budget_usd
MODELS = {"opus": "opus", "sonnet": "sonnet", "haiku": "haiku"}
LIMIT_RE = re.compile(r"usage limit|rate limit|limit reached|hit your limit|quota|"
                      r"requires usage credits|out of (extra )?usage", re.I)
AUTH_RE = re.compile(r"invalid api key|please run /login|not logged in|oauth token.{0,40}(expired|revoked)|"
                     r"authentication_error|invalid authentication", re.I)
TRANSIENT_RE = re.compile(r"overloaded|service unavailable|bad gateway|gateway time-?out|temporarily unavailable", re.I)
LIMIT_COOLDOWN = int(os.environ.get("MULTICLAUDE_COOLDOWN", 15 * 60))  # fallback when a limit message has no reset time
RETRY_DELAY = int(os.environ.get("MULTICLAUDE_RETRY_DELAY", 30))  # seconds, times the attempt, after a transient API error
MAX_TRANSIENT = 5  # transient API errors per task before it is given up
WAIT_POLL = int(os.environ.get("MULTICLAUDE_WAIT_POLL", 5 * 60))  # poll interval when every account is limited

WORKER_RULES = """You are one worker in a parallel team of AI engineers sharing ONE working tree.
Other workers are editing other files at the same time.
- Only create/modify files inside your assigned scope. If you truly must touch something outside it, keep it minimal and mention it in `notes`.
- Never run git commit/reset/checkout/stash/clean/rebase or anything that rewrites the shared tree. Never delete files you did not create.
- Do not start long-running servers/watchers. Run quick, relevant checks (typecheck/tests/build for your part) when cheap.
- Be token-efficient: don't re-read files needlessly, no long explanations, no unrequested extras.
- If a decision is genuinely ambiguous, pick the most sensible default and record it in `notes`.
- Your final answer is a structured report for the orchestrator: concise and factual."""

RESUME_PROMPT = ("Your previous session was interrupted (usage limit / error). Files you already wrote are "
                 "still on disk. Check where you left off and FINISH the task, then give the final report.")

# Git commands that rewrite the shared tree or history. The three shapes of each also catch
# `git -C . commit` and `git -c x=y commit`, not only `git commit`.
GIT_REWRITES = ("commit", "reset", "checkout", "switch", "restore", "stash", "clean", "rebase", "merge",
                "cherry-pick", "revert", "pull", "push")
DENIED_TOOLS = ",".join(f"Bash(git {g}*),Bash(git * {g} *),Bash(git * {g})" for g in GIT_REWRITES)

REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "partial", "failed"]},
        "summary": {"type": "string", "description": "What was done, max 4 sentences"},
        "files_changed": {"type": "array", "items": {"type": "string"}},
        "verification": {"type": "string", "description": "What you ran/checked and the result"},
        "notes": {"type": "string", "description": "Decisions made, risks, follow-ups for the orchestrator. Empty if none."},
    },
    "required": ["status", "summary", "files_changed", "verification", "notes"],
}

lock = threading.RLock()
CHILDREN: set = set()                   # running worker processes, stopped if the engine exits
SHUTTING_DOWN = threading.Event()


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def stop_groups(procs, grace: float = 3.0) -> None:
    """Stop workers and everything they started. Each worker runs in its own process group."""
    def kill(sig):
        for p in procs:
            try:
                os.killpg(p.pid, sig)
            except OSError:
                pass  # the group is already gone
    kill(signal.SIGTERM)
    deadline = time.time() + grace
    for p in procs:
        try:
            p.wait(max(deadline - time.time(), 0))
        except subprocess.TimeoutExpired:
            pass
    kill(signal.SIGKILL)  # also reaches anything the worker left behind


def stop_all_workers() -> None:
    SHUTTING_DOWN.set()
    stop_groups(list(CHILDREN), grace=2)


atexit.register(stop_all_workers)


# ---------------------------------------------------------------- accounts

def discover_accounts() -> list[dict]:
    env = os.environ.get("MULTICLAUDE_ACCOUNTS")
    dirs = ([os.path.expanduser(d) for d in env.split(",")] if env
            else sorted(glob.glob(os.path.expanduser("~/.claude"))
                        + glob.glob(os.path.expanduser("~/.claude_*"))))
    accounts = []
    for d in dirs:
        cfg = Path(d) / ".claude.json"
        implicit = False
        if not cfg.exists() and os.path.realpath(d) == os.path.realpath(os.path.expanduser("~/.claude")):
            # Without CLAUDE_CONFIG_DIR the CLI keeps its global config in ~/.claude.json, not ~/.claude/.claude.json.
            cfg, implicit = Path(os.path.expanduser("~/.claude.json")), True
        if not Path(d).is_dir() or not cfg.exists():
            continue
        try:
            email = json.loads(cfg.read_text()).get("oauthAccount", {}).get("emailAddress")
        except Exception:
            email = None
        if email:
            accounts.append({"dir": d, "email": email, "implicit_config": implicit,
                             "running": 0, "started": 0, "limited_until": 0})
    if not accounts:
        sys.exit("No logged-in accounts found (~/.claude, ~/.claude_* or MULTICLAUDE_ACCOUNTS).")
    return accounts


def session_file(account_dir: str, cwd: str, sid: str) -> Path | None:
    slug = re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(cwd))
    p = Path(account_dir) / "projects" / slug / f"{sid}.jsonl"
    if p.exists():
        return p
    hits = glob.glob(str(Path(account_dir) / "projects" / "*" / f"{sid}.jsonl"))
    return Path(hits[0]) if hits else None


def migrate_session(sid: str, src_dir: str, dst_dir: str, cwd: str) -> bool:
    """Copy a session transcript from one account to another (cross-account resume)."""
    src = session_file(src_dir, cwd, sid)
    if not src:
        return False
    dst = Path(dst_dir) / "projects" / src.parent.name / f"{sid}.jsonl"  # same project folder name as the source
    if src.resolve() != dst.resolve():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return True


# ---------------------------------------------------------------- run state

EFFORTS = ("low", "medium", "high", "xhigh", "max")


# ---------------------------------------------------------------- file scopes

def _norm_path(p: str) -> str:
    p = p.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    return "**" if p in ("", ".") else p


def _glob_re(pattern: str):
    """`**` crosses folders; `*` and `?` stay inside one folder."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def scope_matches(pattern: str, path: str) -> bool:
    """Does a `files` entry claim this path? A plain name (no wildcard) also claims everything under it."""
    if _glob_re(pattern).match(path):
        return True
    return not any(c in pattern for c in "*?") and path.startswith(pattern + "/")


def scopes_overlap(a: str, b: str) -> bool:
    """Best effort: is there a path both entries claim? It can miss glob-against-glob overlaps, never invents one."""
    def witness(p: str) -> str:  # one concrete path the entry claims
        return p.replace("**", "\0").replace("*", "x").replace("?", "x").replace("\0", "x/y")
    a, b = _norm_path(a), _norm_path(b)
    return a == b or scope_matches(a, witness(b)) or scope_matches(b, witness(a))


def out_of_scope(t: dict, changed: list, cwd: str) -> list:
    """Files a worker reported as changed that none of its `files` entries claim (no `files`, nothing to check)."""
    scope = [_norm_path(f) for f in t.get("files") or []]
    if not scope:
        return []
    out = []
    for f in map(str, changed):
        path = _norm_path(os.path.relpath(os.path.realpath(f), os.path.realpath(cwd)) if os.path.isabs(f) else f)
        if not any(scope_matches(e, path) or scope_matches(e, path + "/x") for e in scope):
            out.append(f)
    return out


def validate_plan(plan) -> None:
    """Exit with a clear `Plan error:` before anything runs, instead of crashing or hanging halfway through."""
    def bad(msg: str):
        sys.exit(f"Plan error: {msg}")

    def str_list(value) -> bool:
        return isinstance(value, list) and all(isinstance(v, str) for v in value)

    if not isinstance(plan, dict):
        bad("the plan must be a JSON object")
    for key in ("name", "context"):
        if key in plan and not isinstance(plan[key], str):
            bad(f"'{key}' must be a string")
    tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        bad("'tasks' must be a non-empty list")
    for n, t in enumerate(tasks, 1):
        if not isinstance(t, dict):
            bad(f"task #{n} must be an object")
        if not isinstance(t.get("id"), str) or not t["id"]:
            bad(f"task #{n} needs a non-empty string 'id'")
    ids = [t["id"] for t in tasks]
    for tid in ids:
        if ids.count(tid) > 1:
            bad(f"duplicate task id '{tid}'")
    for t in tasks:
        tid = t["id"]
        if not isinstance(t.get("prompt"), str) or not t["prompt"].strip():
            bad(f"{tid}: 'prompt' must be a non-empty string")
        tier = t.get("tier", "sonnet")
        if not isinstance(tier, str) or tier not in MODELS:
            bad(f"{tid} invalid tier {tier!r} (use {', '.join(MODELS)})")
        if t.get("effort") not in (None, *EFFORTS):
            bad(f"{tid} invalid effort {t['effort']!r} (use {', '.join(EFFORTS)})")
        if not str_list(t.get("depends_on", [])):
            bad(f"{tid}: 'depends_on' must be a list of task ids")
        if t.get("files") is not None and not str_list(t["files"]):
            bad(f"{tid}: 'files' must be a list of paths")
        budget = t.get("max_budget_usd")
        if "max_budget_usd" in t and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0):
            bad(f"{tid}: 'max_budget_usd' must be a positive number")
        for d in t.get("depends_on", []):
            if d not in ids:
                bad(f"{tid} -> unknown dependency {d}")
    # A dependency cycle (or a task depending on itself) would never become ready and the run would wait forever.
    deps = {t["id"]: t.get("depends_on", []) for t in tasks}
    left = set(deps)
    peeled = True
    while peeled:  # drop tasks whose dependencies are all dropped; what stays is in, or behind, a cycle
        peeled = False
        for tid in sorted(left):
            if all(d not in left for d in deps[tid]):
                left.discard(tid)
                peeled = True
    if left:
        path, cur = [], min(left)
        while cur not in path:  # every task left depends on another one that is left, so this walk must repeat
            path.append(cur)
            cur = next(d for d in deps[cur] if d in left)
        bad("dependency cycle: " + " -> ".join(path[path.index(cur):] + [cur]))
    # Tasks that can run at the same time share one working tree, so their files must not overlap.
    before: dict = {}

    def must_finish_before(tid: str) -> set:
        if tid not in before:
            before[tid] = set()
            for d in deps[tid]:
                before[tid] |= {d} | must_finish_before(d)
        return before[tid]

    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if a in must_finish_before(b) or b in must_finish_before(a):
                continue
            for fa in next(t for t in tasks if t["id"] == a).get("files") or []:
                for fb in next(t for t in tasks if t["id"] == b).get("files") or []:
                    if scopes_overlap(fa, fb):
                        bad(f"tasks '{a}' and '{b}' can run at the same time but both claim files ('{fa}' and "
                            f"'{fb}'). Make one depend on the other, or give them separate files")


class Run:
    def __init__(self, run_dir: Path):
        self.dir = run_dir
        self.state_path = run_dir / "state.json"
        self.state = json.loads(self.state_path.read_text())
        if self.state.get("schema", 1) > STATE_SCHEMA:
            sys.exit(f"{run_dir} was written by a newer multiclaude (state schema {self.state['schema']}). "
                     "Update multiclaude to use it.")
        self.cwd = self.state["cwd"]

    @classmethod
    def create(cls, plan: dict, cwd: Path) -> "Run":
        validate_plan(plan)
        base = cwd / ".multiclaude"
        base.mkdir(exist_ok=True)
        (base / ".gitignore").write_text("*\n")
        name = re.sub(r"[^a-zA-Z0-9_-]", "-", plan.get("name", "run"))[:40]
        run_dir = base / f"{datetime.now():%Y%m%d-%H%M%S}-{name}"
        run_dir.mkdir()
        git_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True)
        state = {
            "schema": STATE_SCHEMA, "name": plan.get("name", "run"), "context": plan.get("context", ""),
            "cwd": str(cwd),
            "created": datetime.now().isoformat(timespec="seconds"),
            "git_base": git_head.stdout.strip() if git_head.returncode == 0 else None,
            "tasks": {t["id"]: {**t, "tier": t.get("tier", "sonnet"), "depends_on": t.get("depends_on", []),
                                "status": "pending", "attempts": [], "session_id": None,
                                "account": None, "report": None, "cost": 0.0, "seconds": 0.0}
                      for t in plan["tasks"]},
        }
        (run_dir / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False))
        (run_dir / "state.json").write_text(json.dumps(state, indent=2, ensure_ascii=False))
        return cls(run_dir)

    def save(self) -> None:
        with lock:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, indent=2, ensure_ascii=False))
            tmp.replace(self.state_path)

    @property
    def tasks(self) -> dict:
        return self.state["tasks"]


# ---------------------------------------------------------------- worker

def save_worker_log(run: Run, t: dict, attempt: int, account: dict, seconds: float, kind: str, data: dict) -> None:
    """Keep the worker's whole output: state.json only holds the first 300 characters of an error."""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", t["id"])
    try:
        (run.dir / "logs").mkdir(exist_ok=True)
        (run.dir / "logs" / f"{name}-{attempt}.json").write_text(json.dumps(
            {"task": t["id"], "attempt": attempt, "account": account["email"], "seconds": round(seconds, 1),
             "kind": kind, "output": data}, indent=2, ensure_ascii=False))
    except OSError:
        pass  # a missing log must never fail a task


def build_prompt(run: Run, t: dict) -> str:
    parts = []
    if run.state["context"]:
        parts += ["# Project context", run.state["context"], ""]
    parts += [f"# Your task ({t['id']}): {t.get('title', '')}", t["prompt"], ""]
    if t.get("files"):
        parts += ["# Your scope (files/dirs you own)", "\n".join(f"- {f}" for f in t["files"]), ""]
    deps = [run.tasks[d] for d in t["depends_on"]]
    if deps:
        parts.append("# Already completed by teammates (you can build on this)")
        for d in deps:
            r = d.get("report") or {}
            flag = " (PARTIAL: not fully finished, check its notes)" if d["status"] == "partial" else ""
            parts.append(f"- [{d['id']}]{flag} {r.get('summary', '')} Files: {', '.join(r.get('files_changed', []))}"
                         + (f" Notes: {r['notes']}" if r.get("notes") else ""))
    return "\n".join(parts)


def call_claude(account: dict, t: dict, prompt: str, cwd: str, sid: str, resume: bool, timeout: int) -> dict:
    cmd = [CLAUDE_BIN, "-p", "--model", MODELS[t["tier"]], "--output-format", "json",
           "--permission-mode", "bypassPermissions",
           # token savings: no MCP servers, skill listing, or user plugins/hooks
           "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
           "--setting-sources", "project,local",
           "--append-system-prompt", WORKER_RULES,
           "--json-schema", json.dumps(REPORT_SCHEMA)]
    if not t.get("use_skills"):
        cmd.append("--disable-slash-commands")
    if t.get("effort"):
        cmd += ["--effort", t["effort"]]
    cmd += ["--resume", sid] if resume else ["--session-id", sid]
    cmd += ["--disallowedTools", DENIED_TOOLS]  # the rule "never rewrite the shared tree", enforced and not only asked
    budget = t.get("max_budget_usd") or DEFAULT_BUDGET_USD
    if budget:
        cmd += ["--max-budget-usd", str(budget)]
    return run_claude(cmd, prompt, cwd, claude_env(account), timeout)


def claude_env(account: dict) -> dict:
    env = {**os.environ, "ENABLE_CLAUDEAI_MCP_SERVERS": "false", "PYTHONDONTWRITEBYTECODE": "1"}
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(k, None)
    if account.get("implicit_config"):
        env.pop("CLAUDE_CONFIG_DIR", None)  # default account: use the CLI's own defaults, like a plain `claude`
    else:
        env["CLAUDE_CONFIG_DIR"] = account["dir"]
    return env


def run_claude(cmd: list, prompt: str, cwd: str, env: dict, timeout: int) -> dict:
    """Run the CLI once and return its JSON result, or an `is_error` dict when it printed none."""
    # Own session, so a timeout (or Ctrl-C on the engine) can stop the worker and every process it started.
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, cwd=cwd, env=env, start_new_session=True)
    CHILDREN.add(proc)
    try:
        out, err = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_groups([proc])
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return {"is_error": True, "result": f"timeout ({timeout}s)", "_timeout": True}
    finally:
        CHILDREN.discard(proc)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return {"is_error": True, "result": (out + "\n" + err).strip()[-1500:]}


def error_text(data: dict) -> str:
    """The CLI puts an error in `result`, or in `errors` (for example when the budget ran out)."""
    return str(data.get("result") or "; ".join(map(str, data.get("errors") or [])) or data.get("subtype") or "")


def classify(data: dict) -> str:
    """What a worker call ended in: ok, budget (the worker spent its max_budget_usd), limit (this account is out of
    usage), auth (this account is not logged in), transient (the API is overloaded or down, any account would do),
    timeout, or error."""
    if data.get("_timeout"):
        return "timeout"
    if not data.get("is_error"):
        return "ok" if data.get("structured_output") else "error"
    if data.get("subtype") == "error_max_budget_usd" or data.get("terminal_reason") == "budget_exhausted":
        return "budget"
    status, text = data.get("api_error_status"), error_text(data)
    if status in (401, 403) or AUTH_RE.search(text):
        return "auth"
    if status == 429 or LIMIT_RE.search(text):
        return "limit"
    if status in (500, 502, 503, 504, 529) or TRANSIENT_RE.search(text):
        return "transient"
    return "error"


def limit_reset(text: str, now: float | None = None) -> float | None:
    """When a usage-limit message says the limit resets (epoch seconds): `...|1790000000` or `resets 3pm (Zone)`."""
    now = time.time() if now is None else now
    m = re.search(r"\|(\d{10})\b", text)
    if m:
        return float(m.group(1))
    m = re.search(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b(?:\s*\(([^)]+)\))?", text, re.I)
    if not m or not 1 <= int(m.group(1)) <= 12 or int(m.group(2) or 0) > 59:
        return None
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
    try:
        zone = ZoneInfo(m.group(4)) if m.group(4) else None
    except Exception:  # unknown zone name: read the time as local time
        zone = None
    at = datetime.fromtimestamp(now, zone).replace(hour=hour, minute=int(m.group(2) or 0), second=0, microsecond=0)
    if at.timestamp() <= now:
        at += timedelta(days=1)
    return at.timestamp()


def cooldown_until(text: str, now: float | None = None) -> float:
    """Until when a limited account is left alone: its reset time, else the fixed cooldown."""
    now = time.time() if now is None else now
    reset = limit_reset(text, now)
    if reset is not None and now < reset <= now + 8 * 86400:
        return reset + 60  # a minute of margin
    return now + LIMIT_COOLDOWN


def login_hint(account: dict) -> str:
    if account.get("implicit_config"):
        return "run `claude` and log in with /login"
    return f"run `CLAUDE_CONFIG_DIR={account['dir']} claude` and log in with /login"


# ---------------------------------------------------------------- scheduler

class Scheduler:
    def __init__(self, run: Run, accounts: list[dict], parallel: int, timeout: int, wait: bool):
        self.run, self.accounts, self.parallel, self.timeout, self.wait = run, accounts, parallel, timeout, wait
        self.threads: list[threading.Thread] = []

    def pick_account(self, prefer_not: str | None = None) -> dict | None:
        now = time.time()
        free = [a for a in self.accounts if not a.get("disabled") and a["limited_until"] <= now]
        if not free:
            return None
        free.sort(key=lambda a: (a["dir"] == prefer_not, a["running"], a["started"]))
        return free[0]

    def ready_tasks(self) -> list[dict]:
        out = []
        for t in self.run.tasks.values():
            if t["status"] != "pending":
                continue
            dep_status = [self.run.tasks[d]["status"] for d in t["depends_on"]]
            if any(s in ("failed", "skipped") for s in dep_status):
                t["status"] = "skipped"
                t["report"] = {"summary": "A task it depends on failed."}
                self.run.save()
                log(f"⤼ {t['id']} skipped (dependency failed)")
            elif all(s in ("done", "partial") for s in dep_status) and t.get("not_before", 0) <= time.time():
                out.append(t)
        # start opus/critical work first (usually takes longer)
        out.sort(key=lambda t: t["tier"] != "opus")
        return out

    def execute(self, t: dict, account: dict) -> None:
        """Run one task on one account. No exception may escape: a dead worker thread would leave the task
        'running' for good and the scheduler loop would wait for it forever."""
        try:
            self._execute(t, account)
        except Exception as e:
            msg = f"engine error: {type(e).__name__}: {e}"
            with lock:
                t["attempts"].append({"account": account["email"], "seconds": 0, "error": msg[:300]})
                t["status"] = "failed"
                t["report"] = {"status": "failed", "summary": msg[:500], "files_changed": [],
                               "verification": "", "notes": ""}
                self.run.save()
            log(f"✗ {t['id']} crashed: {msg}")
        finally:
            with lock:
                account["running"] -= 1

    def _execute(self, t: dict, account: dict) -> None:
        run = self.run
        sid, resume = t.get("session_id"), False
        if sid:
            src = t.get("account")
            if src and src != account["dir"] and migrate_session(sid, src, account["dir"], run.cwd):
                log(f"⇄ {t['id']} session moved {Path(src).name} → {Path(account['dir']).name}")
            resume = session_file(account["dir"], run.cwd, sid) is not None  # no transcript: start over, same id
        else:
            sid = str(uuid.uuid4())
        with lock:
            t["session_id"], t["account"] = sid, account["dir"]
            run.save()  # on disk before the worker starts, so even a crash or kill -9 leaves a session to resume
        prompt = RESUME_PROMPT if resume else build_prompt(run, t)
        model_label = t["tier"] + (f"/{t['effort']}" if t.get("effort") else "")
        log(f"▶ {t['id']} [{model_label}] @ {account['email']}" + (" (resume)" if resume else ""))
        t0 = time.time()
        data = call_claude(account, t, prompt, run.cwd, sid, resume, self.timeout)
        dt = time.time() - t0
        if SHUTTING_DOWN.is_set():  # the engine is exiting and stopped this worker: leave the task for `resume`
            with lock:
                t["status"] = "pending"
                run.save()
            return
        with lock:
            t["seconds"] += dt
            t["cost"] += data.get("total_cost_usd") or 0.0
            if data.get("session_id"):
                t["session_id"] = data["session_id"]
            kind, text = classify(data), error_text(data)
            t["attempts"].append({"account": account["email"], "seconds": round(dt), "kind": kind,
                                  "error": text[:300] if data.get("is_error") else None})
            save_worker_log(run, t, len(t["attempts"]), account, dt, kind, data)

            def give_up(why: str) -> None:
                t["status"] = "failed"
                t["report"] = {"status": "failed", "summary": why[:500], "files_changed": [],
                               "verification": "", "notes": ""}
                log(f"✗ {t['id']} failed")

            if kind == "budget":  # retrying would only spend the same budget again
                give_up(f"{text}. Raise max_budget_usd and run the task again.")
            elif kind == "limit":
                account["limited_until"] = cooldown_until(text)
                t["status"] = "pending"
                log(f"⛔ {account['email']} hit its limit (back in {(account['limited_until'] - time.time()) / 60:.0f}"
                    f" min) → {t['id']} will continue on another account")
            elif kind == "auth":
                account["disabled"] = True
                t["status"] = "pending"
                log(f"⛔ {account['email']} is not logged in ({text[:80]}). Skipping it for this run; "
                    f"{login_hint(account)}.")
            elif kind == "transient":
                tries = sum(1 for a in t["attempts"] if a.get("kind") == "transient")
                if tries < MAX_TRANSIENT:
                    t["status"], t["not_before"] = "pending", time.time() + RETRY_DELAY * tries
                    log(f"⚠ {t['id']}: the API is overloaded or unavailable, retrying in {RETRY_DELAY * tries}s")
                else:
                    give_up(text)
            elif kind in ("error", "timeout"):
                if re.search(r"no conversation found|already in use", text, re.I):
                    t["session_id"] = None  # this session cannot be used: the next attempt starts a new one
                if sum(1 for a in t["attempts"] if a.get("kind") in ("error", "timeout")) < 2:
                    t["status"] = "pending"
                    log(f"⚠ {t['id']} error, retrying: {text[:150]}")
                else:
                    give_up(text)
            else:
                rep = data["structured_output"]
                t["report"] = rep
                t["status"] = {"failed": "failed", "partial": "partial"}.get(rep.get("status"), "done")
                mark = {"done": "✓", "partial": "◐", "failed": "✗"}[t["status"]]
                log(f"{mark} {t['id']} {rep.get('status')} ({t['seconds']:.0f}s)")
                t["out_of_scope"] = out_of_scope(t, rep.get("files_changed") or [], run.cwd)
                if t["out_of_scope"]:
                    log(f"⚠ {t['id']} changed files outside its scope: {', '.join(t['out_of_scope'][:5])}")
            run.save()

    def loop(self) -> None:
        for t in self.run.tasks.values():        # recover tasks left "running" by a previous process
            if t["status"] == "running":
                t["status"] = "pending"
        self.run.save()
        while True:
            with lock:
                self.threads = [th for th in self.threads if th.is_alive()]
                active = len(self.threads)
                ready = self.ready_tasks()
                pending = [t for t in self.run.tasks.values() if t["status"] in ("pending", "running")]
            if not pending and active == 0:
                return
            started = False
            for t in ready:
                if active >= self.parallel:
                    break
                acc = self.pick_account(prefer_not=t.get("account") if t["attempts"] and
                                        t["attempts"][-1]["error"] else None)
                if not acc:
                    break
                with lock:
                    t["status"] = "running"
                    acc["running"] += 1
                    acc["started"] += 1
                    self.run.save()
                th = threading.Thread(target=self.execute, args=(t, acc), daemon=True)
                th.start()
                self.threads.append(th)
                active += 1
                started = True
            if ready and active == 0 and not started:
                usable = [a for a in self.accounts if not a.get("disabled")]
                if not usable:
                    log("⛔ No account is logged in any more. Fix the logins, then continue with `multiclaude resume`.")
                    return
                # every usable account is limited
                if not self.wait:
                    log("⛔ All accounts are limited. Continue later with `multiclaude resume`.")
                    return
                soonest = min(a["limited_until"] for a in usable) - time.time()
                log(f"⏳ All accounts are limited, retrying in {max(soonest, 0) / 60:.0f} min…")
                time.sleep(max(min(soonest, WAIT_POLL), 30))
                continue
            time.sleep(2)


# ---------------------------------------------------------------- report

def report(run: Run) -> str:
    ts = run.tasks.values()
    total_cost = sum(t["cost"] for t in ts)
    lines = [f"# multiclaude report: {run.state['name']}", f"Run: {run.dir}", "",
             "| task | model | account | status | time | cost* |", "|---|---|---|---|---|---|"]
    for t in ts:
        accs = " → ".join(dict.fromkeys(a["account"] for a in t["attempts"])) or "-"
        lines.append(f"| {t['id']} | {t['tier']}{'/' + t['effort'] if t.get('effort') else ''} | {accs} | "
                     f"{t['status']} | {t['seconds']:.0f}s | ${t['cost']:.2f} |")
    lines += [f"\n*API-equivalent usage, not an actual bill on subscription plans. Total ≈ ${total_cost:.2f}", ""]
    for t in ts:
        r = t.get("report") or {}
        lines.append(f"## {t['id']} — {t.get('title', '')} [{t['status']}]")
        if r.get("summary"):
            lines.append(r["summary"])
        if r.get("files_changed"):
            lines.append("Files: " + ", ".join(r["files_changed"]))
        if r.get("verification"):
            lines.append("Verification: " + r["verification"])
        if r.get("notes"):
            lines.append("Notes: " + r["notes"])
        if t.get("out_of_scope"):
            lines.append("⚠ Outside its scope: " + ", ".join(t["out_of_scope"]))
        lines.append("")
    if run.state.get("git_base"):
        stat = subprocess.run(["git", "diff", "--stat", run.state["git_base"]], cwd=run.cwd,
                              capture_output=True, text=True).stdout.strip()
        untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=run.cwd,
                                   capture_output=True, text=True).stdout.split()
        lines += ["## Git changes", "```", stat or "(no tracked changes)", "```"]
        if untracked:
            lines.append(f"New files ({len(untracked)}): " + ", ".join(untracked[:40]))
    partial = [t["id"] for t in ts if t["status"] == "partial"]
    if partial:
        lines += ["", f"⚠ Partial: {', '.join(partial)}. The work is incomplete, read their notes before relying on it."]
    unfinished = [t["id"] for t in ts if t["status"] in ("pending", "running")]
    if unfinished:
        lines += ["", f"⚠ Unfinished: {', '.join(unfinished)} → `multiclaude resume {run.dir}`"]
    return "\n".join(lines)


# ---------------------------------------------------------------- cli

def probe_account(account: dict, timeout: int = 120) -> tuple:
    """Send one tiny message as this account. Returns (kind, detail) like a worker call: ok, limit, auth, ..."""
    cmd = [CLAUDE_BIN, "-p", "--model", "haiku", "--output-format", "json", "--no-session-persistence",
           "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "project,local",
           "--disable-slash-commands"]
    # One fixed folder (one project entry, not one per probe) that only this user can write: a shared /tmp folder
    # could hold someone else's .claude/settings.json hooks, which `--setting-sources project` would load.
    scratch = Path.home() / ".cache" / "multiclaude" / "probe"
    scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = run_claude(cmd, "Reply with the single word OK.", str(scratch), claude_env(account), timeout)
    return ("ok" if not data.get("is_error") else classify(data)), error_text(data)


def doctor(probe: bool) -> int:
    """Check the setup before a real run. Returns 1 if something that would stop a run is wrong."""
    problems = 0

    def show(ok: bool, label: str, detail: str = "", fatal: bool = True, indent: str = "") -> None:
        nonlocal problems
        problems += (not ok) and fatal
        print(f"{indent}{'✓' if ok else '✗' if fatal else '!'} {label}" + (f": {detail}" if detail else ""))

    py_ok = sys.version_info >= (3, 10)
    show(py_ok, "Python", platform.python_version() + ("" if py_ok else " (3.10 or newer is needed)"))
    cli = shutil.which(CLAUDE_BIN)
    if not cli:
        show(False, "Claude Code CLI", f"'{CLAUDE_BIN}' not found on PATH (set MULTICLAUDE_CLAUDE_BIN)")
    else:
        try:
            v = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=30)
            text = (v.stdout or v.stderr).strip()
            show(v.returncode == 0, "Claude Code CLI", text.splitlines()[0] if text else f"exit status {v.returncode}")
        except (OSError, subprocess.TimeoutExpired) as e:
            show(False, "Claude Code CLI", f"cannot run {cli}: {e}")
    show(bool(shutil.which("git")), "git", "used for the change summary in reports", fatal=False)
    show(os.access(Path.cwd(), os.W_OK), "Working folder is writable", str(Path.cwd()))
    try:
        accounts = discover_accounts()
    except SystemExit as e:
        show(False, "Accounts", str(e))
        accounts = []
    else:
        show(True, "Accounts", f"{len(accounts)} found")
    for a in accounts:
        creds = (Path(a["dir"]) / ".credentials.json").exists()
        show(os.access(a["dir"], os.W_OK), a["email"], a["dir"], indent="  ")
        if not probe:
            note = "no .credentials.json (normal on macOS: the Keychain holds it). `doctor --probe` tests it for real"
            show(creds, "stored login", "found" if creds else note, fatal=False, indent="    ")
            continue
        kind, detail = probe_account(a)
        meaning = {"ok": "logged in and answering",
                   "auth": f"not logged in ({detail[:80]}); {login_hint(a)}",
                   "limit": f"logged in, but its usage limit is reached ({detail[:80]})",
                   "transient": f"the API is overloaded or unavailable right now ({detail[:80]})"}
        show(kind == "ok", "login", meaning.get(kind, f"the test message failed ({detail[:100]})"),
             fatal=kind not in ("limit", "transient"), indent="    ")
    print("\nEverything a run needs is in place." if not problems else f"\n{problems} problem(s) to fix first.")
    return 1 if problems else 0


TERMINAL = ("done", "partial", "failed", "skipped")


def engine_running(run_dir: Path) -> bool:
    """Is a multiclaude process holding this run's lock?"""
    with open(run_dir / ".lock", "w") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def status_lines(run: Run) -> list:
    ts = list(run.tasks.values())

    def count(*states) -> int:
        return sum(t["status"] in states for t in ts)

    head = f"{count('done')}/{len(ts)} done · {count('running')} running · {count('pending')} waiting"
    for state in ("partial", "failed", "skipped"):
        if count(state):
            head += f" · {count(state)} {state}"
    lines = [head + f" · ${sum(t['cost'] for t in ts):.2f}"]
    marks = {"done": "✓", "partial": "◐", "failed": "✗", "skipped": "⤼", "running": "▶", "pending": "·"}
    for t in ts:
        last = t["attempts"][-1] if t["attempts"] else None
        note = f"attempt {len(t['attempts'])}, last: {last.get('kind') or 'error'}" if last else ""
        lines.append(f"  {marks[t['status']]} {t['id']:<22} {t['tier']:<7} {t['status']:<8} {note}".rstrip())
    return lines


def watch(run_dir: Path, interval: float) -> None:
    """Print the state of a run whenever it changes, until it ends or no engine is running it any more."""
    shown = None
    while True:
        run = Run(run_dir)
        lines = status_lines(run)
        if lines != shown:
            print(f"[{datetime.now():%H:%M:%S}] " + "\n".join(lines), flush=True)
            shown = lines
        if all(t["status"] in TERMINAL for t in run.tasks.values()):
            return
        if not engine_running(run_dir):
            print("No multiclaude process is running this run. Continue with `multiclaude resume`.", flush=True)
            return
        time.sleep(interval)


def require_claude_cli() -> None:
    if not shutil.which(CLAUDE_BIN):
        sys.exit(f"Cannot find the Claude Code CLI ('{CLAUDE_BIN}'). Install it, put it on PATH, "
                 "or set MULTICLAUDE_CLAUDE_BIN.")


def load_plan(path: str):
    try:
        return json.loads(Path(path).read_text())
    except OSError as e:
        sys.exit(f"Plan error: cannot read {path}: {e.strerror or e}")
    except ValueError as e:
        sys.exit(f"Plan error: {path} is not valid JSON: {e}")


def latest_run(cwd: Path) -> Path:
    runs = sorted(p for p in (cwd / ".multiclaude").glob("2*") if (p / "state.json").exists())
    if not runs:
        sys.exit("No multiclaude runs in this directory.")
    return runs[-1]


def execute_run(run: Run, args) -> None:
    lf = open(run.dir / ".lock", "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"This run is already in progress: {run.dir}")
    accounts = discover_accounts()
    log(f"{len(run.tasks)} tasks, {len(accounts)} accounts ({', '.join(a['email'] for a in accounts)}), "
        f"parallel={args.parallel} → {run.dir}")
    global DEFAULT_BUDGET_USD
    DEFAULT_BUDGET_USD = args.max_budget_usd  # not stored in state.json, so `resume --max-budget-usd` can change it
    # Workers run in their own session, so the terminal's SIGHUP no longer reaches them: stop them ourselves.
    for sig, code in ((signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGQUIT, 131)):
        signal.signal(sig, lambda *_, code=code: sys.exit(code))  # the exit handler then stops the workers
    try:
        Scheduler(run, accounts, args.parallel, args.timeout, not args.no_wait).loop()
    except KeyboardInterrupt:
        stop_all_workers()
        print("\nInterrupted: workers stopped. Continue later with `multiclaude resume`.", file=sys.stderr)
        sys.exit(130)
    rep = report(run)
    (run.dir / "report.md").write_text(rep + "\n")
    print(rep)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"multiclaude {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "resume"):
        p = sub.add_parser(name)
        p.add_argument("target", nargs="?", help="plan.json (run) or run directory (resume)")
        p.add_argument("--parallel", type=int, default=int(os.environ.get("MULTICLAUDE_PARALLEL", 4)))
        p.add_argument("--timeout", type=int, default=3600, help="seconds per task")
        p.add_argument("--no-wait", action="store_true", help="exit instead of waiting when all accounts are limited")
        p.add_argument("--max-budget-usd", type=float, help="spending limit per worker call, for tasks without "
                       "their own max_budget_usd (env: MULTICLAUDE_MAX_BUDGET_USD)")
    sub.add_parser("status").add_argument("target", nargs="?")
    d = sub.add_parser("doctor", help="check the setup: CLI, accounts, logins")
    d.add_argument("--probe", action="store_true", help="send one tiny haiku message per account to test its login")
    w = sub.add_parser("watch", help="follow a run until it ends")
    w.add_argument("target", nargs="?", help="run directory (default: the latest run)")
    w.add_argument("--interval", type=float, default=2.0, help="seconds between checks")
    sub.add_parser("accounts")
    args = ap.parse_args()
    cwd = Path.cwd()
    if args.cmd in ("run", "resume") and (args.parallel < 1 or args.timeout < 1):
        ap.error("--parallel and --timeout must be at least 1")
    if args.cmd in ("run", "resume"):
        if args.max_budget_usd is None and os.environ.get("MULTICLAUDE_MAX_BUDGET_USD"):
            try:
                args.max_budget_usd = float(os.environ["MULTICLAUDE_MAX_BUDGET_USD"])
            except ValueError:
                ap.error("MULTICLAUDE_MAX_BUDGET_USD must be a number")
        if args.max_budget_usd is not None and args.max_budget_usd <= 0:
            ap.error("--max-budget-usd must be greater than 0")

    if args.cmd == "accounts":
        for a in discover_accounts():
            print(f"{a['dir']}\t{a['email']}")
    elif args.cmd == "run":
        if not args.target:
            ap.error("plan.json required")
        plan = load_plan(args.target)
        require_claude_cli()
        execute_run(Run.create(plan, cwd), args)
    elif args.cmd == "resume":
        require_claude_cli()
        execute_run(Run(Path(args.target) if args.target else latest_run(cwd)), args)
    elif args.cmd == "doctor":
        sys.exit(doctor(args.probe))
    elif args.cmd == "watch":
        if args.interval <= 0:
            ap.error("--interval must be greater than 0")
        try:
            watch(Path(args.target) if args.target else latest_run(cwd), args.interval)
        except KeyboardInterrupt:
            pass
    elif args.cmd == "status":
        print(report(Run(Path(args.target) if args.target else latest_run(cwd))))


if __name__ == "__main__":
    main()
