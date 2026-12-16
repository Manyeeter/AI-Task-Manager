#!/usr/bin/python3
"""Task store and scheduler for the manyeeter.tasks widget.

The widget and the CLI only edit tasks.json. This daemon watches that file,
keeps new tasks in the pending (queued) state when no agent is free, schedules
waiting tasks in strict priority order (Failed High > High > Failed medium >
medium > Failed low > low) without preempting running work, hands work off when
an agent nears its usage limit, and turns split.json written by an agent into
smaller queued tasks.

State lives in $XDG_STATE_HOME/omarchy/tasks (default ~/.local/state/omarchy/tasks):
  tasks.json    the task list, edited by the widget and this daemon
  runtime.json  running processes and last tick time
  jobs/<id>/    prompt.md, progress.md, result.md, split.json, log.txt
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
PRIORITY_RANK = {"low": 0, "medium": 1, "high": 2}
PRIORITY_NAMES = ("low", "medium", "high")
STATUS_ORDER = {"running": 0, "failed": 1, "queued": 2, "done": 3, "split": 3}
COMPLETED_STATUSES = ("done", "split")
SCHEDULE_RANKS = (
    ("failed", "high"),
    ("queued", "high"),
    ("failed", "medium"),
    ("queued", "medium"),
    ("failed", "low"),
    ("queued", "low"),
)

SYNONYMS = {
    "architecture": ["design", "architecture", "system", "migrate", "structure"],
    "frontend": ["ui", "qml", "css", "frontend", "widget", "react", "layout"],
    "backend": ["api", "server", "database", "backend", "python", "endpoint"],
    "refactor": ["refactor", "cleanup", "rewrite", "restructure"],
    "testing": ["test", "bug", "fix", "debug", "verify"],
    "docs": ["doc", "docs", "readme", "documentation", "guide"],
    "research": ["research", "investigate", "explore", "compare", "find"],
    "scripting": ["script", "automate", "cli", "bash", "tool"],
    "reasoning": ["plan", "decide", "analyse", "analyze", "design"],
    "large": ["project", "codebase", "entire", "whole", "migrate", "rewrite"],
    "slow": ["quick", "tiny", "small"],
}

HEAVY_WORDS = (
    "architecture", "refactor", "rewrite", "migrate", "migration", "codebase",
    "system", "platform", "protocol", "compiler", "kernel", "scheduler",
    "concurrency", "concurrent", "distributed", "cryptography", "encryption",
    "security", "oauth", "authentication", "authorization", "deadlock",
)

INTRICATE_PHRASES = (
    "very large", "very demanding", "entire codebase", "multiple modules",
    "full rewrite", "from scratch", "deep refactor", "intricate",
    "careful coding", "race condition", "state machine", "memory leak",
    "breaking change", "multi-file", "end-to-end", "high-risk",
)

COST_TIER_BONUS = {
    "low": {"free": 5.0, "cheap": 2.0, "standard": 0.0, "premium": -4.0},
    "high4": {"free": 0.0, "cheap": 0.5, "standard": 2.0, "premium": 3.5},
    "high5": {"free": -1.5, "cheap": -0.5, "standard": 2.0, "premium": 4.5},
}

LIMIT_ERROR_MARKERS = (
    "free usage limit reached",
    "usage limit reached",
    "rate limit exceeded",
    "quota exceeded",
    "insufficient_quota",
)


def state_dir() -> Path:
    override = os.environ.get("TASKS_STATE_DIR", "").strip()
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
    return base / "omarchy" / "tasks"


def agents_file() -> Path:
    override = os.environ.get("TASKS_AGENTS_FILE", "").strip()
    return Path(override) if override else PLUGIN_DIR / "agents.json"


def usage_dir() -> Path:
    override = os.environ.get("TASKS_USAGE_DIR", "").strip()
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
    return base / "omarchy" / "agents" / "usage"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def tasks_path() -> Path:
    return state_dir() / "tasks.json"


def runtime_path() -> Path:
    return state_dir() / "runtime.json"


def jobs_dir() -> Path:
    return state_dir() / "jobs"


def read_boot_id() -> str:
    override = os.environ.get("TASKS_BOOT_ID")
    if override is not None:
        return override.strip()
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextmanager
def locked():
    state_dir().mkdir(parents=True, exist_ok=True)
    lock_file = open(state_dir() / "tasks.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()


def load_store() -> dict:
    path = tasks_path()
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and isinstance(data.get("tasks"), list):
            data.setdefault("seq", 0)
            data.setdefault("schemaVersion", 1)
            return data
    except (OSError, ValueError):
        pass
    return {"schemaVersion": 1, "seq": 0, "tasks": []}


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def save_store(store: dict) -> None:
    write_json_atomic(tasks_path(), store)


def load_runtime() -> dict:
    try:
        data = json.loads(runtime_path().read_text())
        if isinstance(data, dict) and isinstance(data.get("running"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"pid": 0, "running": {}, "lastTick": 0}


def save_runtime(rt: dict) -> None:
    write_json_atomic(runtime_path(), rt)


def load_agents() -> dict:
    defaults = {"limitThreshold": 0.85, "pollSeconds": 1.5, "maxAttempts": 4,
                "defaultTimeoutSec": 1800, "limitCooldownSec": 900,
                "retryFailedCooldownSec": 120, "agents": []}
    try:
        data = json.loads(agents_file().read_text())
        if isinstance(data, dict):
            defaults.update(data)
    except (OSError, ValueError):
        pass
    if not isinstance(defaults.get("agents"), list):
        defaults["agents"] = []
    return defaults


def load_usage() -> dict:
    usage = {}
    base = usage_dir()
    if not base.is_dir():
        return usage
    for path in base.glob("*.json"):
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("id"):
            usage[str(rec["id"])] = rec
    return usage


def pi_configured(usage: dict) -> bool:
    rec = usage.get("pi") or {}
    if "ready" in rec:
        return bool(rec["ready"])
    local_rec = usage.get("local") or {}
    if local_rec.get("ready"):
        return True
    pi_dir = Path(os.environ.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent"))
    try:
        auth = json.loads((pi_dir / "auth.json").read_text())
        if isinstance(auth, dict) and len(auth) > 0:
            return True
    except (OSError, ValueError):
        pass
    try:
        models = json.loads((pi_dir / "models.json").read_text())
        if isinstance(models, dict) and bool(models.get("providers")):
            return True
    except (OSError, ValueError):
        pass
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY"):
        if os.environ.get(var, "").strip():
            return True
    return False


def freebuff_configured(usage: dict) -> bool:
    if shutil.which("tmux") is None:
        return False
    rec = usage.get("freebuff") or {}
    if "ready" in rec:
        return bool(rec["ready"])
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".config"
    creds = base / "manicode" / "credentials.json"
    try:
        data = json.loads(creds.read_text())
        return isinstance(data, dict) and bool(data)
    except (OSError, ValueError):
        return False


def max_usage_percent(rec: dict) -> float:
    peak = 0.0
    for lim in rec.get("limits") or []:
        try:
            peak = max(peak, float(lim.get("percent", 0)))
        except (TypeError, ValueError):
            continue
    return peak


def agent_status(profile: dict, usage: dict, threshold: float) -> dict:
    cmd = profile.get("command") or []
    binary = str(profile.get("binary") or (cmd[0] if cmd else "")).strip()
    installed = bool(binary) and shutil.which(binary) is not None
    enabled = bool(profile.get("enabled", True))
    headless = bool(profile.get("headless", True))
    aid = profile.get("id", "")
    rec = usage.get(aid) or {}
    if aid == "pi":
        ready = pi_configured(usage)
    elif aid == "freebuff":
        ready = freebuff_configured(usage)
    else:
        ready = bool(rec.get("ready", True))
    near = max_usage_percent(rec) >= threshold
    return {
        "installed": installed,
        "enabled": enabled,
        "headless": headless,
        "ready": ready and enabled and headless,
        "nearLimit": near,
    }


def _has_term(hay: str, term: str) -> bool:
    if " " in term or "-" in term:
        return term in hay
    return bool(re.search(rf"\b{re.escape(term)}\b", hay))


def complexity_of(title: str, notes: str) -> int:
    hay = f"{title} {notes}".lower()
    words = len(hay.split())
    c = 1
    if words > 15:
        c += 1
    if words > 35:
        c += 1
    heavy = sum(1 for w in HEAVY_WORDS if _has_term(hay, w))
    c += min(3, heavy)
    intricate = sum(1 for p in INTRICATE_PHRASES if _has_term(hay, p))
    c += min(2, intricate)
    return max(1, min(5, c))


def find_task(store: dict, task_id: str):
    for t in store.get("tasks", []):
        if t.get("id") == task_id:
            return t
    return None


def clear_completed_tasks(store: dict) -> list[str]:
    """Remove completed (done/split) tasks from store and return their IDs."""
    removed = [
        str(t.get("id", ""))
        for t in store.get("tasks", [])
        if t.get("status") in COMPLETED_STATUSES
    ]
    if removed:
        store["tasks"] = [
            t for t in store.get("tasks", [])
            if t.get("status") not in COMPLETED_STATUSES
        ]
    return removed


def sync_boot_id(store: dict) -> bool:
    """Record current boot_id; clear completed tasks if a system restart occurred."""
    boot_id = read_boot_id()
    if not boot_id:
        return False
    prev_boot = str(store.get("bootId") or "")
    if prev_boot == boot_id:
        return False
    store["bootId"] = boot_id
    if prev_boot:
        clear_completed_tasks(store)
    return True


def ensure_boot_id_recorded() -> bool:
    """Stamp bootId in tasks.json if missing so the next reboot is detected."""
    boot_id = read_boot_id()
    if not boot_id:
        return False
    with locked():
        store = load_store()
        if store.get("bootId"):
            return False
        store["bootId"] = boot_id
        save_store(store)
    return True


def new_task(store: dict, title: str, notes: str = "", priority: str = "medium",
             workdir: str = "", parent_id: str = "", order: float | None = None) -> dict:
    if priority not in PRIORITY_RANK:
        priority = "medium"
    while True:
        store["seq"] = int(store.get("seq", 0)) + 1
        task_id = f"t{store['seq']}"
        if not any(t.get("id") == task_id for t in store["tasks"]) and not (jobs_dir() / task_id).exists():
            break
    if order is None:
        band = [float(t.get("order", 0)) for t in store["tasks"] if t.get("priority") == priority]
        order = (max(band) + 1) if band else 1
    stamp = now_iso()
    task = {
        "id": task_id,
        "title": title.strip(),
        "notes": notes.strip(),
        "priority": priority,
        "status": "queued",
        "order": order,
        "assignee": "",
        "parentId": parent_id,
        "workdir": workdir.strip(),
        "complexity": complexity_of(title, notes),
        "attempts": 0,
        "createdAt": stamp,
        "updatedAt": stamp,
        "history": [{"at": stamp, "event": "added"}],
    }
    store["tasks"].append(task)
    return task


def add_history(task: dict, event: str, **extra) -> None:
    task.setdefault("history", []).append({"at": now_iso(), "event": event, **extra})
    if len(task["history"]) > 50:
        del task["history"][:-50]
    task["updatedAt"] = now_iso()


def top_order(store: dict, priority: str, exclude_id: str = "") -> float:
    band = [float(t.get("order", 0)) for t in store["tasks"]
            if t.get("priority") == priority and t.get("status") == "queued"
            and t.get("id") != exclude_id]
    return min(band) if band else 1.0


def task_keywords(task: dict) -> str:
    return f"{task.get('title', '')} {task.get('notes', '')} {task.get('workdir', '')}".lower()


def tag_matches(tag: str, hay: str) -> bool:
    tag = str(tag).lower()
    keys = SYNONYMS.get(tag, [tag])
    return any(k in hay for k in keys)


def cost_tier_bonus(cost_tier: str, complexity: int) -> float:
    tier = str(cost_tier or "standard").lower()
    if complexity >= 5:
        bucket = "high5"
    elif complexity >= 4:
        bucket = "high4"
    else:
        bucket = "low"
    return COST_TIER_BONUS[bucket].get(tier, 0.0)


def score_agent(profile: dict, task: dict, busy: bool, usage: dict | None = None) -> float:
    score = float(profile.get("weight", 1.0))
    c = int(task.get("complexity", 1))
    max_c = int(profile.get("maxComplexity", 5))
    min_c = int(profile.get("minComplexity", 1))
    if c > max_c:
        score -= 1.5 * (c - max_c)
    if c < min_c:
        score -= 1.0 * (min_c - c)
    score += cost_tier_bonus(profile.get("costTier", "standard"), c)
    hay = task_keywords(task)
    strength_bonus = 0.0
    for tag in profile.get("strengths", []):
        if tag_matches(tag, hay):
            strength_bonus += 1.5
    score += min(3.0, strength_bonus)
    weakness_penalty = 0.0
    for tag in profile.get("weaknesses", []):
        if tag_matches(tag, hay):
            weakness_penalty += 1.5
    score -= min(3.0, weakness_penalty)
    if usage:
        rec = usage.get(profile.get("id", "")) or {}
        score -= 2.0 * max_usage_percent(rec)
    if task.get("lastAgent") == profile.get("id"):
        score -= 1.5
    if busy:
        score -= 0.25
    return round(score, 3)


def ordered_tasks(store: dict) -> list:
    return sorted(
        store.get("tasks", []),
        key=lambda t: (-PRIORITY_RANK.get(t.get("priority", "medium"), 1),
                       STATUS_ORDER.get(t.get("status", "queued"), 4),
                       float(t.get("order", 0)), t.get("id", "")),
    )


def running_by_agent(rt: dict) -> dict:
    return {info["agent"]: tid for tid, info in rt.get("running", {}).items()
            if info.get("agent")}


def task_priority(task: dict) -> str:
    p = task.get("priority", "medium")
    return p if p in PRIORITY_RANK else "medium"


def choose_agent(store: dict, task: dict, cfg: dict, usage: dict, rt: dict,
                 allow_busy: bool, allow_below_min: bool = False,
                 exclude_agents: set[str] | None = None) -> str | None:
    threshold = float(cfg.get("limitThreshold", 0.85))
    occupied = running_by_agent(rt)
    cooldowns = rt.get("cooldowns") or {}
    now = time.time()
    tasks = {t["id"]: t for t in store.get("tasks", [])}
    best = None
    for profile in cfg.get("agents", []):
        if not profile.get("enabled", True) or not profile.get("id"):
            continue
        aid = profile["id"]
        if exclude_agents and aid in exclude_agents:
            continue
        try:
            if float(cooldowns.get(aid, 0) or 0) > now:
                continue
        except (TypeError, ValueError):
            pass
        c = int(task.get("complexity", 1))
        min_c = int(profile.get("minComplexity", 1))
        if not allow_below_min and profile.get("strictMinComplexity") and c < min_c:
            continue
        status = agent_status(profile, usage, threshold)
        if not (status["installed"] and status["ready"]) or status["nearLimit"]:
            continue
        busy = aid in occupied
        if busy:
            if not allow_busy:
                continue
            current = tasks.get(occupied[aid])
            if not current:
                continue
            # Only take over an agent from work of a lower priority.
            if PRIORITY_RANK.get(current.get("priority", "medium"), 1) >= PRIORITY_RANK.get(task.get("priority", "medium"), 1):
                continue
        score = score_agent(profile, task, busy, usage)
        if best is None or score > best[0] or (score == best[0] and aid < best[1]):
            best = (score, aid)
    return best[1] if best else None


def build_prompt(task: dict, job: Path, handlers: list) -> str:
    notes = task.get("notes", "").strip() or "(none)"
    may_split = not task.get("parentId")
    handoff = ""
    if handlers:
        handoff = (
            "This task was handed over by: " + ", ".join(handlers) + ".\n"
            f"Read {job / 'progress.md'} first if it exists and continue from there.\n"
        )
    split_example = '{"subtasks": [{"title": "...", "notes": "...", "priority": "low|medium|high"}]}'
    return (
        "You are completing one task from an AI task queue on this machine.\n"
        f"Task id: {task['id']}\n"
        f"Title: {task['title']}\n"
        f"Priority: {task['priority']}\n"
        f"Notes: {notes}\n"
        f"Work folder: {task.get('workdir') or str(Path.home())}\n"
        f"Job folder: {job}\n"
        f"{handoff}\n"
        "Rules:\n"
        f"1. After each significant step, append a short note to {job / 'progress.md'}\n"
        "   so another agent can continue if you stop.\n"
        + (
            f"2. If this task is too large for one agent, do not start it. Instead write\n"
            f"   {job / 'split.json'} with {split_example} and stop.\n"
            "   Smaller tasks are then queued for other agents.\n"
            if may_split else
            "2. This task is already a part of a larger task. Complete it yourself and do not split it.\n"
        ) +
        f"3. When the task is done, write a short summary to {job / 'result.md'} and exit 0.\n"
        "4. Do not ask questions. Make reasonable choices and record them in progress.md.\n"
    )


def signal_group(proc, info: dict, sig: int) -> None:
    try:
        pgid = int((info or {}).get("pgid") or 0)
    except (TypeError, ValueError):
        pgid = 0
    if pgid > 0:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        return
    pid = int((info or {}).get("pid") or 0)
    if pid > 0:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def terminate_proc(proc, info: dict, grace: float = 1.5) -> None:
    if proc is not None:
        try:
            if proc.poll() is not None:
                return
        except Exception:
            pass
    signal_group(proc, info, signal.SIGTERM)
    deadline = time.time() + grace
    while time.time() < deadline:
        if proc is not None:
            try:
                if proc.poll() is not None:
                    return
            except Exception:
                return
        else:
            pgid = int((info or {}).get("pgid") or (info or {}).get("pid") or 0)
            if not pid_alive(pgid):
                return
        time.sleep(0.05)
    signal_group(proc, info, signal.SIGKILL)


RUNNER_SOURCE = (
    "import subprocess, sys\n"
    "rc = subprocess.call(sys.argv[2:])\n"
    "try:\n"
    "  open(sys.argv[1], 'w').write(str(rc))\n"
    "except OSError:\n"
    "  pass\n"
    "sys.exit(rc)\n"
)


def runner_path() -> Path:
    path = state_dir() / "runner.py"
    if not path.exists():
        path.write_text(RUNNER_SOURCE)
    return path


def exit_file(task_id: str) -> Path:
    return jobs_dir() / task_id / "exit_code"


def start_task(store: dict, task: dict, agent_id: str, cfg: dict, rt: dict, procs: dict) -> None:
    profile = next((p for p in cfg.get("agents", []) if p.get("id") == agent_id), None)
    if not profile:
        return
    job = jobs_dir() / task["id"]
    never_started = not any(e.get("event") == "started" for e in task.get("history", []))
    if int(task.get("attempts", 0)) == 0 and never_started and job.exists():
        # A new task must never inherit files from an older task with the same id.
        shutil.rmtree(job, ignore_errors=True)
    job.mkdir(parents=True, exist_ok=True)
    for stale in ("split.json", "split.done", "split.ignored", "result.md"):
        try:
            (job / stale).unlink()
        except OSError:
            pass
    handlers = [e.get("agent") for e in task.get("history", [])
                if str(e.get("event", "")).startswith("handoff") and e.get("agent")]
    prompt = build_prompt(task, job, handlers)
    (job / "prompt.md").write_text(prompt)
    cmd = [
        str(part).replace("{prompt}", prompt).replace("{plugin_dir}", str(PLUGIN_DIR))
        for part in profile.get("command", [])
    ]
    if not cmd:
        return
    workdir = task.get("workdir") or str(Path.home())
    if not Path(workdir).is_dir():
        workdir = str(Path.home())
    env = dict(os.environ)
    env["TASKS_TASK_ID"] = task["id"]
    env["TASKS_JOB_DIR"] = str(job)
    env["TASKS_STATE_DIR"] = str(state_dir())
    exit_path = exit_file(task["id"])
    try:
        exit_path.unlink()
    except OSError:
        pass
    full_cmd = [sys.executable, str(runner_path()), str(exit_path)] + cmd
    log_path = job / "log.txt"
    log_offset = log_path.stat().st_size if log_path.exists() else 0
    log = open(log_path, "ab")
    try:
        proc = subprocess.Popen(
            full_cmd, cwd=workdir, env=env, stdin=subprocess.DEVNULL, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
    finally:
        log.close()
    task["status"] = "running"
    task["assignee"] = agent_id
    task["attempts"] = int(task.get("attempts", 0)) + 1
    task.pop("failedAt", None)
    add_history(task, "started", agent=agent_id)
    rt["running"][task["id"]] = {
        "agent": agent_id, "pid": proc.pid, "pgid": proc.pid,
        "startedAt": time.time(), "logOffset": log_offset,
    }
    procs[task["id"]] = proc


def read_split(job: Path):
    path = job / "split.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        try:
            path.rename(job / "split.invalid")
        except OSError:
            pass
        return None
    subs = data.get("subtasks") if isinstance(data, dict) else data
    if not isinstance(subs, list):
        return None
    clean = []
    for sub in subs[:20]:
        if not isinstance(sub, dict):
            continue
        title = str(sub.get("title", "")).strip()[:200]
        if not title:
            continue
        priority = str(sub.get("priority", "")).lower()
        clean.append({"title": title, "notes": str(sub.get("notes", ""))[:2000],
                      "priority": priority if priority in PRIORITY_RANK else ""})
    return clean or None


def apply_split(store: dict, task: dict, job: Path, subs: list) -> None:
    base = float(task.get("order", 1))
    created = []
    for i, sub in enumerate(subs):
        child = new_task(
            store, sub["title"], sub.get("notes", ""),
            sub["priority"] or task.get("priority", "medium"),
            task.get("workdir", ""), parent_id=task["id"], order=base + 0.001 * (i + 1),
        )
        created.append(child["id"])
    task["status"] = "split"
    task["assignee"] = ""
    add_history(task, "split", subtasks=created)
    try:
        (job / "split.json").rename(job / "split.done")
    except OSError:
        pass


def requeue(store: dict, task: dict, agent: str, event: str, rt: dict, procs: dict) -> None:
    info = rt["running"].pop(task["id"], None)
    proc = procs.pop(task["id"], None)
    terminate_proc(proc, info or {})
    task["status"] = "queued"
    task["assignee"] = ""
    task["lastAgent"] = agent
    task["order"] = top_order(store, task.get("priority", "medium"), task["id"]) - 1
    add_history(task, event, agent=agent)


def limit_error_in_log(log_path: Path, offset: int) -> bool:
    try:
        with open(log_path, "rb") as fh:
            if offset > 0:
                fh.seek(offset)
            chunk = fh.read(65536).decode("utf-8", errors="replace").lower()
    except OSError:
        return False
    return any(marker in chunk for marker in LIMIT_ERROR_MARKERS)


def tick(procs: dict, daemon_pid: int = 0) -> bool:
    """One scheduler pass. Returns True if tasks.json changed."""
    cfg = load_agents()
    threshold = float(cfg.get("limitThreshold", 0.85))
    max_attempts = int(cfg.get("maxAttempts", 4))
    default_timeout = float(cfg.get("defaultTimeoutSec", 1800))
    limit_cooldown = float(cfg.get("limitCooldownSec", 900))
    retry_failed_cooldown = float(cfg.get("retryFailedCooldownSec", 120))
    profiles = {p["id"]: p for p in cfg.get("agents", []) if p.get("id")}
    usage = load_usage()
    changed = False
    with locked():
        store = load_store()
        rt = load_runtime()
        if daemon_pid:
            rt["pid"] = daemon_pid
        now = time.time()
        rt["lastTick"] = now
        rt["cooldowns"] = {
            aid: float(until)
            for aid, until in (rt.get("cooldowns") or {}).items()
            if isinstance(until, (int, float)) and float(until) > now
        }
        if sync_boot_id(store):
            changed = True
        tasks_by_id = {t["id"]: t for t in store.get("tasks", [])}

        # Tasks marked running with no tracked process (for example after a
        # daemon restart) are put back in the queue.
        for task in store.get("tasks", []):
            if task.get("status") == "running" and task["id"] not in rt["running"]:
                task["status"] = "queued"
                task["assignee"] = ""
                add_history(task, "requeued")
                changed = True

        # 1. Watch running tasks.
        for tid, info in list(rt["running"].items()):
            task = tasks_by_id.get(tid)
            if not task or task.get("status") != "running":
                terminate_proc(procs.pop(tid, None), info)
                rt["running"].pop(tid, None)
                continue
            agent_id = info.get("agent", "")
            profile = profiles.get(agent_id, {})
            job = jobs_dir() / tid
            proc = procs.get(tid)
            rc = None
            if proc is not None:
                rc = proc.poll()
                alive = rc is None
            else:
                alive = pid_alive(int(info.get("pid", 0)))
                if not alive:
                    try:
                        rc = int(exit_file(tid).read_text().strip())
                    except (OSError, ValueError):
                        rc = 1  # died without a recorded exit code

            # The agent asked for the task to be split.
            subs = read_split(job) if not task.get("parentId") else None
            if task.get("parentId") and (job / "split.json").exists():
                try:
                    (job / "split.json").rename(job / "split.ignored")
                except OSError:
                    pass
            if subs:
                terminate_proc(procs.pop(tid, None), info)
                rt["running"].pop(tid, None)
                apply_split(store, task, job, subs)
                changed = True
                continue

            if alive:
                # Near its usage limit, or over time: hand the work to another agent.
                status = agent_status(profile, usage, threshold) if profile else {"nearLimit": False}
                elapsed = time.time() - float(info.get("startedAt", time.time()))
                timeout = float(profile.get("timeoutSec", default_timeout)) if profile else default_timeout
                if status.get("nearLimit"):
                    requeue(store, task, agent_id, "handoff-near-limit", rt, procs)
                    changed = True
                elif elapsed > timeout:
                    requeue(store, task, agent_id, "handoff-timeout", rt, procs)
                    changed = True
                continue

            # Process ended.
            info_done = rt["running"].pop(tid, None) or {}
            procs.pop(tid, None)
            task["assignee"] = ""
            if rc == 0:
                task["status"] = "done"
                task.pop("failedAt", None)
                add_history(task, "done", agent=agent_id)
            else:
                if limit_error_in_log(job / "log.txt", int(info_done.get("logOffset", 0))):
                    rt["cooldowns"][agent_id] = time.time() + limit_cooldown
                if int(task.get("attempts", 0)) < max_attempts:
                    task["status"] = "queued"
                    task["lastAgent"] = agent_id
                    add_history(task, "retry", agent=agent_id, exitCode=rc)
                else:
                    task["status"] = "failed"
                    task["lastAgent"] = agent_id
                    task["failedAt"] = time.time()
                    add_history(task, "failed", agent=agent_id, exitCode=rc)
            changed = True

        # 2. Start waiting tasks on free agents only (no preemption), in strict
        # priority order: Failed High > High > Failed medium > medium > Failed low > low.
        # Within each rank, prefer complexity-matched agents first before
        # falling back to idle agents below strictMinComplexity. Never start a
        # lower-ranked task if a higher-ranked waiting task is still present.
        for target_status, prio in SCHEDULE_RANKS:
            for allow_below_min in (False, True):
                for task in ordered_tasks(store):
                    if task.get("status") != target_status or task_priority(task) != prio:
                        continue
                    exclude = None
                    if target_status == "failed" and task.get("lastAgent"):
                        failed_at = float(task.get("failedAt", 0) or 0)
                        if (time.time() - failed_at) < retry_failed_cooldown:
                            exclude = {str(task["lastAgent"])}
                    agent_id = choose_agent(
                        store, task, cfg, usage, rt,
                        allow_busy=False, allow_below_min=allow_below_min,
                        exclude_agents=exclude,
                    )
                    if not agent_id:
                        continue
                    if target_status == "failed":
                        task["attempts"] = 0
                        task["status"] = "queued"
                        task["assignee"] = ""
                        add_history(task, "retry-idle")
                    start_task(store, task, agent_id, cfg, rt, procs)
                    changed = True
            if any(
                t.get("status") == target_status and task_priority(t) == prio
                for t in store.get("tasks", [])
            ):
                break

        if changed:
            save_store(store)
        save_runtime(rt)
    return changed


def daemon_loop() -> int:
    state_dir().mkdir(parents=True, exist_ok=True)
    lock_file = open(state_dir() / "daemon.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # already running
    (state_dir() / "daemon.pid").write_text(str(os.getpid()))
    stop = {"flag": False}
    procs = {}

    def on_stop(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    while not stop["flag"]:
        try:
            tick(procs, os.getpid())
        except Exception as exc:  # keep the queue alive on bad input
            try:
                with open(state_dir() / "daemon.log", "a") as log:
                    log.write(f"{now_iso()} tick error: {exc!r}\n")
            except OSError:
                pass
        poll = float(load_agents().get("pollSeconds", 1.5))
        end = time.time() + poll
        while time.time() < end and not stop["flag"]:
            time.sleep(0.1)
    try:
        (state_dir() / "daemon.pid").unlink()
    except OSError:
        pass
    return 0


def ensure_daemon() -> bool:
    ensure_boot_id_recorded()
    pid_file = state_dir() / "daemon.pid"
    try:
        pid = int(pid_file.read_text().strip())
        if pid_alive(pid):
            return False
    except (OSError, ValueError):
        pass
    state_dir().mkdir(parents=True, exist_ok=True)
    log = open(state_dir() / "daemon.log", "ab")
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "daemon"],
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True)
    log.close()
    return True


def stop_daemon() -> bool:
    try:
        pid = int((state_dir() / "daemon.pid").read_text().strip())
    except (OSError, ValueError):
        return False
    if pid_alive(pid):
        os.kill(pid, signal.SIGTERM)
        return True
    return False


def cmd_list(_args) -> int:
    store = load_store()
    rt = load_runtime()
    print(json.dumps({"tasks": ordered_tasks(store), "running": rt.get("running", {})}, indent=2))
    return 0


def cmd_add(args) -> int:
    with locked():
        store = load_store()
        task = new_task(store, args.title, args.notes or "", args.priority or "medium",
                        args.workdir or "")
        save_store(store)
    print(json.dumps(task))
    return 0


def cmd_edit(args) -> int:
    with locked():
        store = load_store()
        task = find_task(store, args.id)
        if not task:
            print(f"Task not found: {args.id}", file=sys.stderr)
            return 1
        if getattr(args, "title", None) is not None:
            if not args.title.strip():
                print("Task title must not be empty", file=sys.stderr)
                return 1
            task["title"] = args.title.strip()
        if getattr(args, "notes", None) is not None:
            task["notes"] = args.notes.strip()
        if getattr(args, "workdir", None) is not None:
            task["workdir"] = args.workdir.strip()
        if getattr(args, "priority", None) is not None:
            task["priority"] = args.priority
        if getattr(args, "status", None) is not None:
            task["status"] = args.status
            task["assignee"] = ""
            if args.status != "failed":
                task.pop("failedAt", None)
            if args.status != "running":
                rt = load_runtime()
                info = rt.get("running", {}).pop(task["id"], None)
                if info:
                    terminate_proc(None, info)
                    save_runtime(rt)
        task["complexity"] = complexity_of(task.get("title", ""), task.get("notes", ""))
        add_history(task, "edited")
        save_store(store)
    print(json.dumps(task))
    return 0


def cmd_delete(args) -> int:
    with locked():
        store = load_store()
        task = find_task(store, args.id)
        if not task:
            print(f"Task not found: {args.id}", file=sys.stderr)
            return 1
        rt = load_runtime()
        info = rt.get("running", {}).pop(task["id"], None)
        if info:
            terminate_proc(None, info)
            save_runtime(rt)
        store["tasks"] = [t for t in store["tasks"] if t.get("id") != task["id"]]
        save_store(store)
    print(json.dumps({"deleted": task["id"]}))
    return 0


def cmd_clear_completed(_args) -> int:
    with locked():
        store = load_store()
        removed = clear_completed_tasks(store)
        if removed:
            save_store(store)
    print(json.dumps({"cleared": removed, "count": len(removed)}))
    return 0


def cmd_agents(_args) -> int:
    cfg = load_agents()
    usage = load_usage()
    threshold = float(cfg.get("limitThreshold", 0.85))
    rt = load_runtime()
    occupied = running_by_agent(rt)
    out = []
    for p in cfg.get("agents", []):
        if not p.get("id"):
            continue
        entry = {
            "id": p["id"], "name": p.get("name", p["id"]),
            "costTier": p.get("costTier", "standard"),
            "strengths": p.get("strengths", []),
            "weaknesses": p.get("weaknesses", []),
            "minComplexity": p.get("minComplexity", 1),
            "maxComplexity": p.get("maxComplexity", 5),
            "strictMinComplexity": bool(p.get("strictMinComplexity", False)),
            "busyWith": occupied.get(p["id"], ""),
            "onCooldown": float((rt.get("cooldowns") or {}).get(p["id"], 0) or 0) > time.time(),
            **agent_status(p, usage, threshold),
        }
        if p.get("note"):
            entry["note"] = p["note"]
        out.append(entry)
    print(json.dumps(out, indent=2))
    return 0


def cmd_tick(_args) -> int:
    changed = tick({})
    print(json.dumps({"changed": changed}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="tasksd", description="AI agent task queue")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list").set_defaults(func=cmd_list)
    sub.add_parser("agents").set_defaults(func=cmd_agents)
    sub.add_parser("tick").set_defaults(func=cmd_tick)

    p_add = sub.add_parser("add")
    p_add.add_argument("title")
    p_add.add_argument("--notes", default="")
    p_add.add_argument("--priority", choices=PRIORITY_NAMES, default="medium")
    p_add.add_argument("--workdir", default="")
    p_add.set_defaults(func=cmd_add)

    p_edit = sub.add_parser("edit")
    p_edit.add_argument("id")
    p_edit.add_argument("--title")
    p_edit.add_argument("--notes")
    p_edit.add_argument("--priority", choices=PRIORITY_NAMES)
    p_edit.add_argument("--workdir")
    p_edit.add_argument("--status", choices=("queued", "done", "failed", "split"))
    p_edit.set_defaults(func=cmd_edit)

    p_del = sub.add_parser("delete")
    p_del.add_argument("id")
    p_del.set_defaults(func=cmd_delete)

    sub.add_parser("clear-completed").set_defaults(func=cmd_clear_completed)

    p_prio = sub.add_parser("priority")
    p_prio.add_argument("id")
    p_prio.add_argument("priority", choices=PRIORITY_NAMES)
    p_prio.set_defaults(func=cmd_edit, title=None, notes=None, workdir=None, status=None)

    p_once = sub.add_parser("daemon")
    p_once.set_defaults(func=lambda _a: daemon_loop())

    p_ensure = sub.add_parser("ensure-daemon")
    p_ensure.set_defaults(func=lambda _a: ensure_daemon() and 0 or 0)

    p_stop = sub.add_parser("stop")
    p_stop.set_defaults(func=lambda _a: 0 if stop_daemon() else 0)

    args = parser.parse_args()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
