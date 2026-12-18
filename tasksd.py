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
import hashlib
import json
import os
import re
import select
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
STATUS_ORDER = {"running": 0, "failed": 1, "queued": 2, "paused": 3, "stopped": 4, "done": 5, "split": 5}
COMPLETED_STATUSES = ("done", "split")
DEFAULT_APPROVAL_AGENTS = ("agy",)
DEFAULT_APPROVAL_FALLBACK_AGENTS = ("opencode", "freebuff")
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
    "daily limit reached",
    "daily usage limit",
    "weekly limit reached",
    "monthly limit reached",
    "session limit reached",
    "rate limit exceeded",
    "rate limit reached",
    "rate_limit_error",
    "quota exceeded",
    "quota_exceeded",
    "exceeded your current quota",
    "insufficient_quota",
    "insufficient credits",
    "credit balance is too low",
    "out of credits",
    "429 too many requests",
    "too many requests",
    "http 429",
    "resource_exhausted",
    "resource exhausted",
    "stopped due to limit/session state",
)

AUTH_ERROR_MARKERS = (
    "unauthorized",
    "authentication failed",
    "invalid api key",
    "invalid_api_key",
    "api key missing",
    "api key not found",
    "not logged in",
    "please login",
    "please log in",
    "login required",
    "auth required",
    "401 unauthorized",
    "403 forbidden",
    "expired token",
    "invalid credentials",
)

MISSING_BINARY_MARKERS = (
    "command not found",
    "executable file not found",
    "no such file or directory",
    "filenotfounderror",
    ": not found",
    "[agentbus] failed to start",
)

TIMEOUT_ERROR_MARKERS = (
    "timed out",
    "timeout expired",
    "timeoutexpired",
    "deadline exceeded",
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


def user_agents_file() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".config"
    return base / "omarchy" / "tasks" / "agents.json"


def _merge_agent_profile(base: dict, override: dict) -> dict:
    merged = dict(base)
    for k, v in override.items():
        if k == "readyCheck" and isinstance(merged.get(k), dict) and isinstance(v, dict):
            rc = dict(merged[k])
            rc.update(v)
            merged[k] = rc
        else:
            merged[k] = v
    return merged


def merge_agent_configs(base: dict, override: dict) -> dict:
    merged = dict(base)
    for k, v in override.items():
        if k != "agents":
            merged[k] = v
    base_agents = base.get("agents") if isinstance(base.get("agents"), list) else []
    over_agents = override.get("agents") if isinstance(override.get("agents"), list) else []
    if not over_agents:
        merged["agents"] = [dict(p) for p in base_agents if isinstance(p, dict)]
        return merged
    by_id: dict[str, int] = {}
    out: list[dict] = []
    for p in base_agents:
        if not isinstance(p, dict):
            continue
        pid = p.get("id")
        if pid:
            by_id[str(pid)] = len(out)
        out.append(dict(p))
    for p in over_agents:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "")
        if pid and pid in by_id:
            idx = by_id[pid]
            out[idx] = _merge_agent_profile(out[idx], p)
        else:
            if pid:
                by_id[pid] = len(out)
            out.append(dict(p))
    merged["agents"] = out
    return merged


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


def metrics_path() -> Path:
    return state_dir() / "metrics.jsonl"


def _run_log_bytes(job: Path, offset: int = 0) -> int | None:
    try:
        size = (job / "log.txt").stat().st_size
        return max(0, size - max(0, int(offset or 0)))
    except OSError:
        return None


def record_metric(
    event: str,
    task: dict,
    *,
    agent: str = "",
    model: str = "",
    duration_s: float | None = None,
    exit_code: int | None = None,
    bytes_log: int | None = None,
    error_class: str = "",
    reason: str = "",
) -> None:
    rec: dict = {
        "ts": now_iso(),
        "epoch": round(time.time(), 3),
        "event": event,
        "taskId": str(task.get("id") or ""),
        "agent": str(agent or ""),
        "model": str(model or ""),
        "complexity": int(task.get("complexity", 1) or 1),
        "attempts": int(task.get("attempts", 0) or 0),
        "handoffs": int(task.get("handoffs", 0) or 0),
    }
    if duration_s is not None:
        rec["duration_s"] = round(max(0.0, float(duration_s)), 3)
    if exit_code is not None:
        rec["exitCode"] = int(exit_code)
    if bytes_log is not None:
        rec["bytes_log"] = int(bytes_log)
    if error_class:
        rec["errorClass"] = str(error_class)
    if reason:
        rec["reason"] = str(reason)
    try:
        path = metrics_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def read_boot_id() -> str:
    override = os.environ.get("TASKS_BOOT_ID")
    if override is not None:
        return override.strip()
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["sysctl", "-n", "kern.boottime"],
                capture_output=True, text=True, timeout=2, check=False,
            )
            out = res.stdout.strip()
            if res.returncode == 0 and out:
                return hashlib.sha256(out.encode()).hexdigest()[:16]
        except (OSError, subprocess.SubprocessError):
            pass
    for cmd in (["uptime", "-s"], ["who", "-b"]):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=2, check=False)
            out = res.stdout.strip()
            if res.returncode == 0 and out:
                return hashlib.sha256(out.encode()).hexdigest()[:16]
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def proc_start_time(pid: int) -> str:
    """Return an OS-specific process start-time token for PID reuse protection."""
    if not pid or pid <= 0:
        return ""
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text()
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2:].split()
            # Field 22 in /proc/<pid>/stat is starttime; fields[0] is field 3 (state).
            if len(fields) > 19:
                return fields[19]
    except OSError:
        pass
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def pid_alive(pid: int, expected_start_time: str = "") -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if expected_start_time:
        actual = proc_start_time(pid)
        if actual and actual != expected_start_time:
            return False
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


_AGENTS_CACHE: dict = {"sig": None, "cfg": None}


def _file_sig(path: Path) -> tuple:
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), None, None)


def load_agents() -> dict:
    defaults = {"limitThreshold": 0.85, "hardLimitThreshold": 1.0,
                "pollSeconds": 1.5, "idlePollSeconds": 5.0,
                "maxAttempts": 4, "defaultTimeoutSec": 1800, "limitCooldownSec": 900,
                "limitCooldownMaxSec": 14400, "authCooldownSec": 3600,
                "retryFailedCooldownSec": 120,
                "retryBackoffBaseSec": 10, "retryBackoffMaxSec": 300,
                "requireResultFile": True, "autoSummarizeResult": False,
                "promptMode": "auto", "includeBusInstructions": "first-run",
                "allowConcurrentWorkdir": False, "clearOnReboot": True,
                "retainCompletedHours": 0, "maxCompleted": 0,
                "requireApprovalAgents": list(DEFAULT_APPROVAL_AGENTS),
                "approvalFallbackAgents": list(DEFAULT_APPROVAL_FALLBACK_AGENTS),
                "notifications": False, "agents": []}
    override_env = os.environ.get("TASKS_AGENTS_FILE", "").strip()
    paths = [Path(override_env)] if override_env else [PLUGIN_DIR / "agents.json", user_agents_file()]
    sig = tuple(_file_sig(p) for p in paths)
    if _AGENTS_CACHE["sig"] == sig and _AGENTS_CACHE["cfg"] is not None:
        return _AGENTS_CACHE["cfg"]
    for cfg_path in paths:
        try:
            data = json.loads(cfg_path.read_text())
            if isinstance(data, dict):
                defaults = merge_agent_configs(defaults, data)
        except (OSError, ValueError):
            pass
    if not isinstance(defaults.get("agents"), list):
        defaults["agents"] = []
    _AGENTS_CACHE["sig"] = sig
    _AGENTS_CACHE["cfg"] = defaults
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


def _expand_config_path(raw: str) -> Path:
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip() or str(Path.home() / ".local" / "state")
    pi_dir = os.environ.get("PI_CODING_AGENT_DIR", "").strip() or str(Path.home() / ".pi" / "agent")
    expanded = (
        str(raw)
        .replace("$XDG_CONFIG_HOME", xdg_cfg)
        .replace("${XDG_CONFIG_HOME}", xdg_cfg)
        .replace("$XDG_STATE_HOME", xdg_state)
        .replace("${XDG_STATE_HOME}", xdg_state)
        .replace("$PI_CODING_AGENT_DIR", pi_dir)
        .replace("${PI_CODING_AGENT_DIR}", pi_dir)
    )
    return Path(os.path.expanduser(os.path.expandvars(expanded)))


def _ready_file_present(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                return len(data) > 0
            if isinstance(data, list):
                return len(data) > 0
            return bool(data)
        except (OSError, ValueError):
            return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def evaluate_ready_check(profile: dict, usage: dict) -> bool:
    aid = str(profile.get("id") or "")
    rc = profile.get("readyCheck")
    rc = rc if isinstance(rc, dict) else {}

    for cmd_name in rc.get("commandsAll") or []:
        if shutil.which(str(cmd_name)) is None:
            return False

    primary_uid = str(rc.get("usageId") or aid)
    rec = usage.get(primary_uid) or {}
    if "ready" in rec:
        return bool(rec["ready"])

    for uid in rc.get("usageIds") or []:
        alt = usage.get(str(uid)) or {}
        if alt.get("ready"):
            return True

    if not rc:
        return bool(rec.get("ready", True))

    has_signal = False
    for var in rc.get("envAny") or []:
        has_signal = True
        if os.environ.get(str(var), "").strip():
            return True
    for raw_path in rc.get("filesAny") or []:
        has_signal = True
        if _ready_file_present(_expand_config_path(str(raw_path))):
            return True
    probe_cmd = rc.get("cmd")
    if isinstance(probe_cmd, list) and probe_cmd:
        has_signal = True
        try:
            res = subprocess.run(
                [str(x) for x in probe_cmd],
                capture_output=True, timeout=3, check=False,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass

    return not has_signal


def max_usage_percent(rec: dict) -> float:
    peak = 0.0
    for lim in rec.get("limits") or []:
        try:
            val = float(lim.get("percent", 0))
        except (TypeError, ValueError):
            continue
        if val > 1.0:
            val /= 100.0
        val = max(0.0, min(1.0, val))
        peak = max(peak, val)
    return peak


def agent_status(profile: dict, usage: dict, threshold: float,
                 rt: dict | None = None, now: float | None = None,
                 hard_threshold: float = 1.0) -> dict:
    cmd = profile.get("command") or []
    binary = str(profile.get("binary") or (cmd[0] if cmd else "")).strip()
    installed = bool(binary) and shutil.which(binary) is not None
    enabled = bool(profile.get("enabled", True))
    headless = bool(profile.get("headless", True))
    aid = profile.get("id", "")
    rc = profile.get("readyCheck")
    uid = str(rc.get("usageId") or aid) if isinstance(rc, dict) else aid
    rec = usage.get(uid) or usage.get(aid) or {}
    ready = evaluate_ready_check(profile, usage)
    usage_pct = max_usage_percent(rec)
    near = usage_pct >= threshold
    at_limit = usage_pct >= hard_threshold
    if rt is not None:
        now_ts = time.time() if now is None else now
        try:
            if float((rt.get("nearLimitCache") or {}).get(aid, 0) or 0) > now_ts:
                near = True
                at_limit = True
        except (TypeError, ValueError):
            pass
        unhealthy = (rt.get("unhealthyAgents") or {}).get(aid)
        if isinstance(unhealthy, dict):
            try:
                if float(unhealthy.get("until", 0) or 0) > now_ts:
                    if unhealthy.get("reason") == "auth" or (unhealthy.get("reason") == "missing_binary" and not installed):
                        ready = False
            except (TypeError, ValueError):
                pass
    return {
        "installed": installed,
        "enabled": enabled,
        "headless": headless,
        "ready": ready and enabled and headless,
        "nearLimit": near,
        "atLimit": at_limit,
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


def cleanup_job_dir(task_id: str) -> None:
    tid = str(task_id or "").strip()
    if not tid or "/" in tid or "\\" in tid or tid in (".", ".."):
        return
    job = jobs_dir() / tid
    if job.exists():
        shutil.rmtree(job, ignore_errors=True)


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
        for tid in removed:
            cleanup_job_dir(tid)
    return removed


def _parse_iso_ts(raw: str) -> float:
    try:
        return datetime.fromisoformat(str(raw)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def prune_completed_tasks(store: dict, cfg: dict, now: float | None = None) -> list[str]:
    """Prune completed tasks based on retainCompletedHours and maxCompleted."""
    now = time.time() if now is None else now
    retain_hours = float(cfg.get("retainCompletedHours", 0) or 0)
    max_completed = int(cfg.get("maxCompleted", 0) or 0)
    if retain_hours <= 0 and max_completed <= 0:
        return []
    completed = [t for t in store.get("tasks", []) if t.get("status") in COMPLETED_STATUSES]
    if not completed:
        return []
    to_remove: set[str] = set()
    if retain_hours > 0:
        cutoff = now - retain_hours * 3600.0
        for t in completed:
            ts = _parse_iso_ts(t.get("updatedAt") or t.get("createdAt") or "")
            if ts > 0 and ts < cutoff:
                to_remove.add(str(t.get("id", "")))
    remaining = [t for t in completed if str(t.get("id", "")) not in to_remove]
    if max_completed > 0 and len(remaining) > max_completed:
        remaining.sort(key=lambda t: _parse_iso_ts(t.get("updatedAt") or t.get("createdAt") or ""))
        excess = len(remaining) - max_completed
        for t in remaining[:excess]:
            to_remove.add(str(t.get("id", "")))
    if to_remove:
        store["tasks"] = [t for t in store.get("tasks", []) if str(t.get("id", "")) not in to_remove]
        for tid in to_remove:
            cleanup_job_dir(tid)
    return sorted(to_remove)


def sync_boot_id(store: dict, clear_on_reboot: bool = True) -> bool:
    """Record current boot_id; optionally clear completed tasks on system restart."""
    boot_id = read_boot_id()
    if not boot_id:
        return False
    prev_boot = str(store.get("bootId") or "")
    if prev_boot == boot_id:
        return False
    store["bootId"] = boot_id
    if prev_boot and clear_on_reboot:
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
             workdir: str = "", parent_id: str = "", order: float | None = None,
             status: str = "queued", pinned_agent: str = "", model: str = "",
             allow_bus: bool = False) -> dict:
    if priority not in PRIORITY_RANK:
        priority = "medium"
    if status not in ("queued", "paused"):
        status = "queued"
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
        "status": status,
        "order": order,
        "assignee": "",
        "parentId": parent_id,
        "workdir": workdir.strip(),
        "complexity": complexity_of(title, notes),
        "attempts": 0,
        "handoffs": 0,
        "createdAt": stamp,
        "updatedAt": stamp,
        "history": [{"at": stamp, "event": "added"}],
    }
    if pinned_agent.strip():
        task["pinnedAgent"] = pinned_agent.strip()
    if model.strip():
        task["model"] = model.strip()
    if allow_bus:
        task["allowBus"] = True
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
    return any(_has_term(hay, k) for k in keys)


def cost_tier_bonus(cost_tier: str, complexity: int) -> float:
    tier = str(cost_tier or "standard").lower()
    if complexity >= 5:
        bucket = "high5"
    elif complexity >= 4:
        bucket = "high4"
    else:
        bucket = "low"
    return COST_TIER_BONUS[bucket].get(tier, 0.0)


def score_agent(profile: dict, task: dict, usage: dict | None = None) -> float:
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


def resolved_workdir(task: dict, cfg: dict | None = None) -> Path:
    default_raw = str((cfg or {}).get("defaultWorkdir") or "").strip()
    fallback = Path(os.path.expanduser(default_raw)) if default_raw else Path.home()
    if not fallback.is_dir():
        fallback = Path.home()
    raw = str(task.get("workdir") or "").strip()
    if raw:
        candidate = Path(os.path.expanduser(raw))
        if candidate.is_dir():
            return candidate.resolve()
        # Even if not yet created, keep its resolved path for collision checks if parent exists.
        try:
            return candidate.resolve()
        except OSError:
            pass
    return fallback.resolve()


def workdirs_overlap(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def explicit_workdir(task: dict | None, cfg: dict | None = None) -> Path | None:
    """Return the resolved workdir only when the task names one explicitly."""
    if not task:
        return None
    raw = str(task.get("workdir") or "").strip()
    if not raw:
        raw = str((cfg or {}).get("defaultWorkdir") or "").strip()
    if not raw:
        return None
    candidate = Path(os.path.expanduser(raw))
    try:
        return candidate.resolve()
    except OSError:
        return candidate


def has_workdir_conflict(task: dict, rt: dict, tasks_by_id: dict, cfg: dict) -> bool:
    if cfg.get("allowConcurrentWorkdir", False) or task.get("allowConcurrentWorkdir", False):
        return False
    # Tasks with no project folder are general machine-level jobs and may run
    # side by side with other agents. Only explicit project folders collide.
    cand_wd = explicit_workdir(task, cfg)
    if cand_wd is None:
        return False
    for tid, info in (rt.get("running") or {}).items():
        if tid == task.get("id"):
            continue
        run_wd = explicit_workdir(tasks_by_id.get(tid), cfg)
        if run_wd is None:
            raw_run_wd = str(info.get("workdir") or "").strip()
            if not raw_run_wd:
                continue
            run_wd = Path(raw_run_wd).resolve()
        if workdirs_overlap(cand_wd, run_wd):
            return True
    return False


def _task_in_backoff(task: dict, now: float) -> bool:
    try:
        return float(task.get("nextEligibleAt") or 0) > now
    except (TypeError, ValueError):
        return False


def approval_required_agents(cfg: dict) -> set[str]:
    raw = cfg.get("requireApprovalAgents", list(DEFAULT_APPROVAL_AGENTS))
    if isinstance(raw, str):
        raw = [raw]
    return {str(a).strip().lower() for a in (raw or []) if str(a).strip()}


def approval_fallback_agents(cfg: dict) -> list[str]:
    raw = cfg.get("approvalFallbackAgents", list(DEFAULT_APPROVAL_FALLBACK_AGENTS))
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    for item in raw or []:
        name = str(item).strip().lower()
        if name and name not in out:
            out.append(name)
    return out


def agent_requires_approval(profile: dict, cfg: dict) -> bool:
    """Return True if starting this agent needs an explicit user allow."""
    required = approval_required_agents(cfg)
    if not required:
        return False
    aid = str(profile.get("id") or "").strip().lower()
    name = str(profile.get("name") or "").strip().lower()
    if aid in required or any(req in name for req in required):
        return True
    return "antigravity" in aid or "antigravity" in name


def task_agent_pool_excludes(task: dict) -> tuple[set[str], set[str]]:
    rejected = {str(a).strip().lower() for a in (task.get("rejectedAgents") or []) if str(a).strip()}
    allowed = {str(a).strip().lower() for a in (task.get("allowedAgents") or []) if str(a).strip()}
    return rejected, allowed


def task_has_eligible_agent_now(
    task: dict,
    cfg: dict,
    usage: dict,
    rt: dict,
    *,
    exclude_agents: set[str] | None = None,
    statuses: dict | None = None,
    now: float | None = None,
) -> bool:
    """Return True if at least one agent is eligible for this task right now (ignoring busy/workdir locks)."""
    if task.get("approval"):
        return False
    now = time.time() if now is None else now
    threshold = float(cfg.get("limitThreshold", 0.85))
    hard_threshold = float(cfg.get("hardLimitThreshold", 1.0))
    cooldowns = rt.get("cooldowns") or {}
    pinned = str(task.get("pinnedAgent") or "").strip()
    rejected_agents, allowed_agents = task_agent_pool_excludes(task)
    for profile in cfg.get("agents", []):
        if not profile.get("enabled", True) or not profile.get("id"):
            continue
        aid = str(profile["id"])
        aid_l = aid.lower()
        if aid_l in rejected_agents:
            continue
        if allowed_agents and aid_l not in allowed_agents:
            continue
        if pinned and aid != pinned:
            continue
        if exclude_agents and aid in exclude_agents:
            continue
        try:
            if float(cooldowns.get(aid, 0) or 0) > now:
                continue
        except (TypeError, ValueError):
            pass
        status = statuses[aid] if (statuses and aid in statuses) else agent_status(
            profile, usage, threshold, rt=rt, now=now, hard_threshold=hard_threshold,
        )
        if not (status["installed"] and status["ready"]) or status.get("atLimit"):
            continue
        return True
    return False


def choose_agent(store: dict, task: dict, cfg: dict, usage: dict, rt: dict,
                 allow_below_min: bool = False,
                 allow_near_limit: bool = False,
                 exclude_agents: set[str] | None = None,
                 tasks_by_id: dict | None = None,
                 statuses: dict | None = None) -> str | None:
    tasks_map = tasks_by_id if tasks_by_id is not None else {t["id"]: t for t in store.get("tasks", [])}
    if has_workdir_conflict(task, rt, tasks_map, cfg):
        return None
    threshold = float(cfg.get("limitThreshold", 0.85))
    hard_threshold = float(cfg.get("hardLimitThreshold", 1.0))
    occupied = running_by_agent(rt)
    cooldowns = rt.get("cooldowns") or {}
    now = time.time()
    pinned = str(task.get("pinnedAgent") or "").strip()
    rejected_agents, allowed_agents = task_agent_pool_excludes(task)
    best = None
    for profile in cfg.get("agents", []):
        if not profile.get("enabled", True) or not profile.get("id"):
            continue
        aid = str(profile["id"])
        aid_l = aid.lower()
        if aid_l in rejected_agents:
            continue
        if allowed_agents and aid_l not in allowed_agents:
            continue
        if pinned and aid != pinned:
            continue
        if aid in occupied:
            continue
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
        status = statuses[aid] if (statuses and aid in statuses) else agent_status(
            profile, usage, threshold, rt=rt, now=now, hard_threshold=hard_threshold,
        )
        if not (status["installed"] and status["ready"]) or status.get("atLimit"):
            continue
        if not allow_near_limit and status.get("nearLimit"):
            continue
        score = score_agent(profile, task, usage)
        if best is None or score > best[0] or (score == best[0] and aid < best[1]):
            best = (score, aid)
    return best[1] if best else None


def _has_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and bool(path.read_text(errors="replace").strip())
    except OSError:
        return False


def build_prompt(task: dict, job: Path, handlers: list, agent_id: str = "",
                 cfg: dict | None = None) -> str:
    notes = task.get("notes", "").strip() or "(none)"
    may_split = not task.get("parentId")
    has_progress = _has_nonempty_file(job / "progress.md")
    is_resume = (
        has_progress
        or int(task.get("attempts", 0)) >= 1
        or int(task.get("handoffs", 0)) > 0
        or bool(handlers)
    )
    prompt_mode = str((cfg or {}).get("promptMode") or "auto").strip().lower()
    if prompt_mode not in ("auto", "full", "lean"):
        prompt_mode = "auto"
    use_lean = (prompt_mode == "lean") or (prompt_mode == "auto" and is_resume)

    bus_policy = str((cfg or {}).get("includeBusInstructions") or "first-run").strip().lower()
    if bus_policy not in ("always", "first-run", "never"):
        bus_policy = "first-run"
    include_bus = (
        bool(task.get("allowBus"))
        or bus_policy == "always"
        or (bus_policy == "first-run" and not is_resume)
    )

    empty_result_warning = ""
    if task.get("lastErrorClass") == "empty_result":
        empty_result_warning = (
            f"IMPORTANT: A previous attempt exited 0 without writing {job / 'result.md'}. "
            f"You MUST write a non-empty summary to {job / 'result.md'} before exiting.\n"
        )

    split_example = '{"subtasks": [{"title": "...", "notes": "...", "priority": "low|medium|high"}]}'
    bus = str(PLUGIN_DIR / "agentbus.py")
    me = agent_id or "<agent-id>"
    teamwork = ""
    if include_bus:
        teamwork = (
            "Teamwork (optional, use when it makes the task faster or more accurate):\n"
            f"- Ask another agent a question and read its reply: python3 {bus} ask --agent opencode --model opencode/big-pickle --max-output-chars 8000 --prompt \"...\"\n"
            f"- Run several agents or models in parallel (capped by maxConcurrentSessions): python3 {bus} session start --agent agy --model gemini-4-hydrogen-high --prompt \"...\"\n"
            f"  Then: python3 {bus} session list | session wait <id> | session output <id> | session kill <id> | session clean\n"
            f"- Send a message to another agent: python3 {bus} send {me} <agent-id> \"text\" (use * to broadcast)\n"
            f"- Read your messages: python3 {bus} inbox {me}\n"
            f"- List agents and their models: python3 {bus} agents\n"
            "  Freebuff picks its own model; agy and opencode accept --model. Parallel sessions may work in the same folder, so give each session its own files or tell it not to edit shared files.\n"
        )

    if use_lean:
        handoff_line = f"Handed over by: {', '.join(handlers)}.\n" if handlers else ""
        split_rule = (
            f"2. If too large, write {job / 'split.json'} with {split_example} and stop.\n"
            if may_split else
            "2. Subtask of a larger task: complete it yourself; do not split.\n"
        )
        return (
            "Resume this task from the AI task queue.\n"
            f"Task id: {task['id']} | Priority: {task['priority']}\n"
            f"Title: {task['title']}\n"
            f"Notes: {notes}\n"
            f"Work folder: {task.get('workdir') or str(Path.home())}\n"
            f"Job folder: {job}\n"
            f"{handoff_line}"
            f"{empty_result_warning}"
            f"Read {job / 'progress.md'} (and {job / 'result.md'} if present) first and continue from there.\n"
            "Rules:\n"
            f"1. Append concise progress notes to {job / 'progress.md'}.\n"
            + split_rule
            + f"3. Write final summary to {job / 'result.md'} and exit 0.\n"
            + "4. Do not ask questions; record choices in progress.md.\n"
            + teamwork
        )

    handoff = ""
    if handlers:
        handoff = (
            "This task was handed over by: " + ", ".join(handlers) + ".\n"
            f"Read {job / 'progress.md'} first if it exists and continue from there.\n"
        )
    return (
        "You are completing one task from an AI task queue on this machine.\n"
        f"Task id: {task['id']}\n"
        f"Title: {task['title']}\n"
        f"Priority: {task['priority']}\n"
        f"Notes: {notes}\n"
        f"Work folder: {task.get('workdir') or str(Path.home())}\n"
        f"Job folder: {job}\n"
        f"{handoff}"
        f"{empty_result_warning}\n"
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
        + teamwork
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
    else:
        pid = int((info or {}).get("pid") or 0)
        expected_start = str((info or {}).get("startTime") or "")
        if not pid_alive(pid, expected_start):
            return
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
            pid = int((info or {}).get("pid") or 0)
            expected_start = str((info or {}).get("startTime") or "")
            if not pid_alive(pid, expected_start):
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


def _parse_complexity_range(key: str) -> tuple[int, int] | None:
    raw = str(key or "").strip()
    if "-" in raw:
        parts = raw.split("-", 1)
        try:
            lo, hi = int(parts[0].strip()), int(parts[1].strip())
            return (min(lo, hi), max(lo, hi))
        except ValueError:
            return None
    try:
        val = int(raw)
        return (val, val)
    except ValueError:
        return None


def resolve_model(profile: dict, complexity: int | None = None, explicit_model: str = "") -> str:
    """Choose the effective model for an agent given explicit override and task complexity."""
    explicit = str(explicit_model or "").strip()
    if explicit:
        return explicit
    rules = profile.get("modelsByComplexity")
    if complexity is not None and rules:
        c = int(complexity)
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                m = str(rule.get("model") or "").strip()
                if not m:
                    continue
                try:
                    c_min = int(rule.get("min", 1) if rule.get("min") is not None else 1)
                    c_max = int(rule.get("max", 5) if rule.get("max") is not None else 5)
                except (TypeError, ValueError):
                    continue
                if c_min <= c <= c_max:
                    return m
        elif isinstance(rules, dict):
            parsed: list[tuple[int, int, int, str]] = []
            for k, v in rules.items():
                m = str(v or "").strip()
                rng = _parse_complexity_range(str(k))
                if m and rng is not None:
                    lo, hi = rng
                    parsed.append((hi - lo, lo, hi, m))
            parsed.sort(key=lambda item: (item[0], item[1]))
            for _span, lo, hi, m in parsed:
                if lo <= c <= hi:
                    return m
    return str(profile.get("defaultModel") or "").strip()


def build_command(profile: dict, *, prompt: str, prompt_file: Path, job_dir: Path,
                  model: str = "") -> list[str]:
    """Expand an agent's command template with modelArgs and single-pass placeholders."""
    subs_map = {
        "prompt": prompt,
        "prompt_file": str(prompt_file),
        "job_dir": str(job_dir),
        "plugin_dir": str(PLUGIN_DIR),
        "model": model,
    }
    placeholder_re = re.compile(r"\{(prompt|prompt_file|job_dir|plugin_dir|model)\}")
    parts = [str(part) for part in (profile.get("command") or [])]
    if not parts:
        return []
    model_args = [str(part) for part in (profile.get("modelArgs") or [])]
    if model and model_args:
        idx = next((i for i, tok in enumerate(parts) if "{prompt}" in tok), len(parts))
        if parts and idx < len(parts) and parts[idx] == "{prompt}" and idx > 0 and parts[idx - 1].startswith("-"):
            idx -= 1
        parts[idx:idx] = model_args
    return [placeholder_re.sub(lambda m: subs_map[m.group(1)], part) for part in parts]


def start_task(store: dict, task: dict, agent_id: str, cfg: dict, rt: dict, procs: dict,
               started_near_limit: bool = False) -> None:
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
    prompt = build_prompt(task, job, handlers, agent_id=agent_id, cfg=cfg)
    task.pop("lastErrorClass", None)
    task.pop("nextEligibleAt", None)
    task.pop("approval", None)
    task.pop("approvedAgent", None)
    prompt_file = job / "prompt.md"
    prompt_file.write_text(prompt)
    model = resolve_model(
        profile,
        complexity=int(task.get("complexity", 1)),
        explicit_model=str(task.get("model") or ""),
    )
    cmd = build_command(
        profile, prompt=prompt, prompt_file=prompt_file, job_dir=job, model=model,
    )
    if not cmd:
        return
    workdir_path = resolved_workdir(task, cfg)
    if not workdir_path.is_dir():
        workdir_path = Path.home().resolve()
    workdir = str(workdir_path)
    env = dict(os.environ)
    env["TASKS_TASK_ID"] = task["id"]
    env["TASKS_JOB_DIR"] = str(job)
    env["TASKS_STATE_DIR"] = str(state_dir())
    if model:
        env["TASKS_AGENT_MODEL"] = model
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
    started_extra = {"agent": agent_id}
    if model:
        started_extra["model"] = model
    add_history(task, "started", **started_extra)
    rt["running"][task["id"]] = {
        "agent": agent_id, "model": model, "pid": proc.pid, "pgid": proc.pid,
        "startTime": proc_start_time(proc.pid),
        "workdir": workdir,
        "startedNearLimit": bool(started_near_limit),
        "startedAt": time.time(), "logOffset": log_offset,
    }
    procs[task["id"]] = proc
    record_metric("task_started", task, agent=agent_id, model=model)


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
        try:
            path.rename(job / "split.invalid")
        except OSError:
            pass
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
    if not clean:
        try:
            path.rename(job / "split.invalid")
        except OSError:
            pass
        return None
    return clean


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
    if event.startswith("handoff"):
        # Handoffs are quota/timeout transfers, not execution failures.
        task["attempts"] = max(0, int(task.get("attempts", 0)) - 1)
        task["handoffs"] = int(task.get("handoffs", 0)) + 1
        started_at = float((info or {}).get("startedAt") or time.time())
        dur = max(0.0, time.time() - started_at)
        b_log = _run_log_bytes(jobs_dir() / task["id"], int((info or {}).get("logOffset", 0) or 0))
        record_metric(
            "task_handoff", task,
            agent=agent,
            model=str((info or {}).get("model") or ""),
            duration_s=dur,
            bytes_log=b_log,
            reason=event,
        )
    task["order"] = top_order(store, task.get("priority", "medium"), task["id"]) - 1
    add_history(task, event, agent=agent)


def read_log_tail(log_path: Path, offset: int, max_bytes: int = 65536) -> str:
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(max(0, offset), size - max_bytes)
            fh.seek(start)
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def limit_error_in_log(log_path: Path, offset: int) -> bool:
    chunk = read_log_tail(log_path, offset).lower()
    return any(marker in chunk for marker in LIMIT_ERROR_MARKERS)


def classify_failure(rc: int | None, log_tail: str, empty_result: bool = False) -> str:
    if rc == 0 and empty_result:
        return "empty_result"
    lower = (log_tail or "").lower()
    if any(marker in lower for marker in LIMIT_ERROR_MARKERS):
        return "quota_limit"
    if any(marker in lower for marker in AUTH_ERROR_MARKERS):
        return "auth"
    if rc == 127 or any(marker in lower for marker in MISSING_BINARY_MARKERS):
        return "missing_binary"
    if rc == 124 or any(marker in lower for marker in TIMEOUT_ERROR_MARKERS):
        return "timeout"
    return "unknown"


def try_auto_summarize_result(job: Path, max_lines: int = 40) -> bool:
    prog_path = job / "progress.md"
    try:
        raw = prog_path.read_text(errors="replace").strip()
    except OSError:
        return False
    if not raw:
        return False
    tail_lines = raw.splitlines()[-max_lines:]
    summary = (
        "# Result (auto-summarized)\n\n"
        "Auto-generated from `progress.md` after the agent exited 0 without writing `result.md`.\n\n"
        + "\n".join(tail_lines)
        + "\n"
    )
    try:
        (job / "result.md").write_text(summary)
        return True
    except OSError:
        return False


def send_notification(cfg: dict, title: str, body: str) -> None:
    if not cfg.get("notifications", False) or os.environ.get("TASKS_NO_NOTIFY", "").strip():
        return
    for cmd_name in ("omarchy-notification-send", "notify-send"):
        bin_path = shutil.which(cmd_name)
        if bin_path:
            try:
                subprocess.Popen(
                    [bin_path, title, body],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True,
                )
            except OSError:
                pass
            return


def rotate_daemon_log(max_bytes: int = 2 * 1024 * 1024) -> None:
    log_path = state_dir() / "daemon.log"
    try:
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            os.replace(log_path, state_dir() / "daemon.log.1")
    except OSError:
        pass


def _clear_task_failure_state(task: dict) -> None:
    for key in ("failedAt", "nextEligibleAt", "lastErrorClass", "unknownFailures"):
        task.pop(key, None)


def _tick_impl(procs: dict, daemon_pid: int = 0) -> tuple[bool, bool]:
    """One scheduler pass. Returns (tasks_changed, has_active_work)."""
    cfg = load_agents()
    threshold = float(cfg.get("limitThreshold", 0.85))
    hard_threshold = float(cfg.get("hardLimitThreshold", 1.0))
    max_attempts = int(cfg.get("maxAttempts", 4))
    default_timeout = float(cfg.get("defaultTimeoutSec", 1800))
    limit_cooldown = float(cfg.get("limitCooldownSec", 900))
    limit_cooldown_max = float(cfg.get("limitCooldownMaxSec", max(limit_cooldown, 14400)))
    auth_cooldown = float(cfg.get("authCooldownSec", 3600))
    retry_failed_cooldown = float(cfg.get("retryFailedCooldownSec", 120))
    backoff_base = float(cfg.get("retryBackoffBaseSec", 10))
    backoff_max = float(cfg.get("retryBackoffMaxSec", 300))
    clear_on_reboot = bool(cfg.get("clearOnReboot", True))
    profiles = {p["id"]: p for p in cfg.get("agents", []) if p.get("id")}
    changed = False
    has_active = False
    with locked():
        store = load_store()
        rt_existed = runtime_path().exists()
        rt = load_runtime()
        rt_before = json.dumps(rt, sort_keys=True)
        if daemon_pid and rt.get("pid") != daemon_pid:
            rt["pid"] = daemon_pid
        now = time.time()
        rt["cooldowns"] = {
            aid: float(until)
            for aid, until in (rt.get("cooldowns") or {}).items()
            if isinstance(until, (int, float)) and float(until) > now
        }
        if rt.get("nearLimitCache"):
            cleaned_nl = {
                aid: float(until)
                for aid, until in (rt.get("nearLimitCache") or {}).items()
                if isinstance(until, (int, float)) and float(until) > now
            }
            if cleaned_nl:
                rt["nearLimitCache"] = cleaned_nl
            else:
                rt.pop("nearLimitCache", None)
        if rt.get("unhealthyAgents"):
            cleaned_uh = {
                aid: rec
                for aid, rec in (rt.get("unhealthyAgents") or {}).items()
                if isinstance(rec, dict) and float(rec.get("until", 0) or 0) > now
            }
            if cleaned_uh:
                rt["unhealthyAgents"] = cleaned_uh
            else:
                rt.pop("unhealthyAgents", None)
        current_boot = read_boot_id()
        prev_rt_boot = str(rt.get("bootId") or "")
        if current_boot and prev_rt_boot and prev_rt_boot != current_boot:
            # Never signal PIDs from a prior boot; OS PIDs may have been reused.
            rt["running"] = {}
            procs.clear()
            for task in store.get("tasks", []):
                if task.get("status") == "running":
                    task["status"] = "queued"
                    task["assignee"] = ""
                    add_history(task, "requeued", reason="reboot")
                    changed = True
        if current_boot and rt.get("bootId") != current_boot:
            rt["bootId"] = current_boot
        if sync_boot_id(store, clear_on_reboot=clear_on_reboot):
            changed = True
        if prune_completed_tasks(store, cfg, now):
            changed = True

        tasks_list = store.get("tasks", [])
        tasks_by_id = {t["id"]: t for t in tasks_list}

        # Tasks marked running with no tracked process (for example after a
        # daemon restart) are put back in the queue.
        for task in tasks_list:
            if task.get("status") == "running" and task["id"] not in rt["running"]:
                task["status"] = "queued"
                task["assignee"] = ""
                add_history(task, "requeued")
                changed = True

        has_waiting = any(t.get("status") in ("queued", "failed") for t in tasks_list)
        if not rt["running"] and not has_waiting:
            if changed:
                save_store(store)
            if not rt_existed or json.dumps(rt, sort_keys=True) != rt_before:
                save_runtime(rt)
            return changed, False

        usage = load_usage()
        statuses = {
            aid: agent_status(profile, usage, threshold, rt=rt, now=now, hard_threshold=hard_threshold)
            for aid, profile in profiles.items()
        }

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
                alive = pid_alive(int(info.get("pid", 0)), str(info.get("startTime") or ""))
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
                dur_split = max(0.0, time.time() - float(info.get("startedAt", time.time())))
                record_metric(
                    "task_split", task,
                    agent=agent_id,
                    model=str(info.get("model") or ""),
                    duration_s=dur_split,
                    bytes_log=_run_log_bytes(job, int(info.get("logOffset", 0) or 0)),
                )
                send_notification(cfg, "Task Split", f"{task['title']} -> {len(subs)} subtasks")
                changed = True
                continue

            if alive:
                # At hard limit, or near limit when a below-threshold agent is free, or over time: hand off.
                status = statuses.get(agent_id) or {"nearLimit": False, "atLimit": False}
                elapsed = time.time() - float(info.get("startedAt", time.time()))
                timeout = float(profile.get("timeoutSec", default_timeout)) if profile else default_timeout
                if status.get("atLimit"):
                    requeue(store, task, agent_id, "handoff-near-limit", rt, procs)
                    changed = True
                elif (
                    status.get("nearLimit")
                    and not info.get("startedNearLimit")
                    and choose_agent(
                        store, task, cfg, usage, rt,
                        allow_below_min=True,
                        allow_near_limit=False,
                        exclude_agents={agent_id},
                        tasks_by_id=tasks_by_id,
                        statuses=statuses,
                    )
                ):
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
            now_end = time.time()
            dur_s = max(0.0, now_end - float(info_done.get("startedAt", now_end)))
            run_model = str(info_done.get("model") or "")
            bytes_log = _run_log_bytes(job, int(info_done.get("logOffset", 0) or 0))
            require_result = bool(profile.get("requireResultFile", cfg.get("requireResultFile", True)))
            auto_summarize = bool(profile.get("autoSummarizeResult", cfg.get("autoSummarizeResult", False)))
            result_ok = True
            auto_summarized = False
            if rc == 0 and require_result:
                res_path = job / "result.md"
                try:
                    result_ok = res_path.is_file() and bool(res_path.read_text(errors="replace").strip())
                except OSError:
                    result_ok = False
                if not result_ok and auto_summarize:
                    auto_summarized = try_auto_summarize_result(job)
                    result_ok = auto_summarized
            if rc == 0 and result_ok:
                if isinstance(rt.get("quotaHits"), dict):
                    rt["quotaHits"].pop(agent_id, None)
                    if not rt["quotaHits"]:
                        rt.pop("quotaHits", None)
                task["status"] = "done"
                _clear_task_failure_state(task)
                done_extra = {"agent": agent_id}
                if run_model:
                    done_extra["model"] = run_model
                if auto_summarized:
                    done_extra["autoSummarized"] = True
                add_history(task, "done", **done_extra)
                record_metric(
                    "task_completed", task,
                    agent=agent_id, model=run_model,
                    duration_s=dur_s, exit_code=0, bytes_log=bytes_log,
                )
                send_notification(cfg, "Task Done", f"{task['title']} ({agent_id})")
            else:
                log_tail = read_log_tail(job / "log.txt", int(info_done.get("logOffset", 0)))
                error_class = classify_failure(rc, log_tail, empty_result=(rc == 0 and not result_ok))
                if error_class == "quota_limit":
                    hits = int((rt.get("quotaHits") or {}).get(agent_id, 0) or 0) + 1
                    rt.setdefault("quotaHits", {})[agent_id] = hits
                    cd = min(limit_cooldown_max, limit_cooldown * (2 ** (hits - 1)))
                    rt["cooldowns"][agent_id] = now_end + cd
                    rt.setdefault("nearLimitCache", {})[agent_id] = now_end + cd
                    if agent_id in statuses:
                        statuses[agent_id]["nearLimit"] = True
                        statuses[agent_id]["atLimit"] = True
                    # Quota/rate limits belong to the agent, not the task: hand off without burning attempts.
                    task["attempts"] = max(0, int(task.get("attempts", 0)) - 1)
                    task["handoffs"] = int(task.get("handoffs", 0)) + 1
                    task["status"] = "queued"
                    task["lastAgent"] = agent_id
                    task["lastErrorClass"] = error_class
                    task.pop("unknownFailures", None)
                    task.pop("nextEligibleAt", None)
                    task["order"] = top_order(store, task.get("priority", "medium"), task["id"]) - 1
                    add_history(task, "handoff-quota-limit", agent=agent_id, exitCode=rc, errorClass=error_class)
                    record_metric(
                        "task_handoff", task,
                        agent=agent_id, model=run_model,
                        duration_s=dur_s, bytes_log=bytes_log,
                        reason="handoff-quota-limit",
                    )
                else:
                    if error_class in ("auth", "missing_binary"):
                        rt["cooldowns"][agent_id] = now_end + auth_cooldown
                        rt.setdefault("unhealthyAgents", {})[agent_id] = {
                            "reason": error_class,
                            "at": now_end,
                            "until": now_end + auth_cooldown,
                        }
                        if agent_id in statuses:
                            statuses[agent_id]["ready"] = False
                    event_name = "failed-empty-result" if rc == 0 else ("retry" if int(task.get("attempts", 0)) < max_attempts else "failed")
                    task["lastErrorClass"] = error_class
                    if error_class == "unknown":
                        task["unknownFailures"] = int(task.get("unknownFailures", 0)) + 1
                    else:
                        task.pop("unknownFailures", None)
                    if int(task.get("attempts", 0)) < max_attempts:
                        task["status"] = "queued"
                        task["lastAgent"] = agent_id
                        if error_class == "unknown" and int(task.get("unknownFailures", 0)) >= 2 and backoff_base > 0:
                            delay = min(backoff_max, backoff_base * (2 ** (int(task["unknownFailures"]) - 2)))
                            if delay > 0:
                                task["nextEligibleAt"] = now_end + delay
                        add_history(task, event_name, agent=agent_id, exitCode=rc, errorClass=error_class)
                        record_metric(
                            "task_retry", task,
                            agent=agent_id, model=run_model,
                            duration_s=dur_s, exit_code=rc, bytes_log=bytes_log,
                            error_class=error_class,
                        )
                    else:
                        task["status"] = "failed"
                        task["lastAgent"] = agent_id
                        task["failedAt"] = now_end
                        task.pop("nextEligibleAt", None)
                        add_history(task, event_name, agent=agent_id, exitCode=rc, errorClass=error_class)
                        record_metric(
                            "task_failed", task,
                            agent=agent_id, model=run_model,
                            duration_s=dur_s, exit_code=rc, bytes_log=bytes_log,
                            error_class=error_class,
                        )
                        send_notification(cfg, "Task Failed", f"{task['title']} ({agent_id})")
            changed = True

        # 2. Start waiting tasks on free agents only (no preemption), in strict
        # priority order: Failed High > High > Failed medium > medium > Failed low > low.
        # Within each rank, prefer complexity-matched agents first before
        # falling back to idle agents below strictMinComplexity. Only block
        # lower ranks when waiting tasks in this rank are actually schedulable
        # (so an unschedulable high task does not starve lower-priority work).
        if not rt.get("paused"):
            sorted_tasks = ordered_tasks(store)
            for target_status, prio in SCHEDULE_RANKS:
                started_this_rank = False
                for allow_near_limit in (False, True):
                    for allow_below_min in (False, True):
                        for task in sorted_tasks:
                            if task.get("status") != target_status or task_priority(task) != prio:
                                continue
                            if task.get("approval"):
                                # Halted until the user allows or rejects this agent.
                                continue
                            if _task_in_backoff(task, now):
                                continue
                            exclude = None
                            if target_status == "failed" and task.get("lastAgent"):
                                failed_at = float(task.get("failedAt", 0) or 0)
                                if (now - failed_at) < retry_failed_cooldown:
                                    exclude = {str(task["lastAgent"])}
                            agent_id = choose_agent(
                                store, task, cfg, usage, rt,
                                allow_below_min=allow_below_min,
                                allow_near_limit=allow_near_limit,
                                exclude_agents=exclude,
                                tasks_by_id=tasks_by_id,
                                statuses=statuses,
                            )
                            if not agent_id:
                                continue
                            chosen_profile = profiles.get(agent_id, {})
                            if agent_requires_approval(chosen_profile, cfg):
                                granted = str(task.get("approvedAgent") or "").strip().lower()
                                if granted != str(agent_id).strip().lower():
                                    model_id = resolve_model(
                                        chosen_profile,
                                        complexity=int(task.get("complexity", 1)),
                                        explicit_model=str(task.get("model") or ""),
                                    )
                                    prev_agent = str(task.get("lastAgent") or "").strip()
                                    task["approval"] = {
                                        "agent": agent_id,
                                        "agentName": str(chosen_profile.get("name") or agent_id),
                                        "model": model_id,
                                        "reason": (f"Handoff from {prev_agent}" if prev_agent else
                                                   "Best available agent for this task"),
                                        "requestedAt": now_iso(),
                                    }
                                    task.pop("approvedAgent", None)
                                    add_history(task, "approval-requested", agent=agent_id, model=model_id)
                                    changed = True
                                    continue
                            if target_status == "failed":
                                task["attempts"] = 0
                                task["status"] = "queued"
                                task["assignee"] = ""
                                _clear_task_failure_state(task)
                                add_history(task, "retry-idle")
                            started_nl = bool((statuses.get(agent_id) or {}).get("nearLimit"))
                            start_task(store, task, agent_id, cfg, rt, procs,
                                       started_near_limit=started_nl)
                            started_this_rank = True
                            changed = True
                still_waiting = [
                    t for t in store.get("tasks", [])
                    if t.get("status") == target_status and task_priority(t) == prio
                ]
                if still_waiting:
                    blocked_by_running_conflict = False
                    runnable_no_free_agent = False
                    for t in still_waiting:
                        if _task_in_backoff(t, now):
                            continue
                        exclude = None
                        if target_status == "failed" and t.get("lastAgent"):
                            failed_at = float(t.get("failedAt", 0) or 0)
                            if (now - failed_at) < retry_failed_cooldown:
                                exclude = {str(t["lastAgent"])}
                        if task_has_eligible_agent_now(
                            t, cfg, usage, rt,
                            exclude_agents=exclude, statuses=statuses, now=now,
                        ):
                            if has_workdir_conflict(t, rt, tasks_by_id, cfg):
                                blocked_by_running_conflict = True
                            else:
                                runnable_no_free_agent = True
                    if started_this_rank or blocked_by_running_conflict or runnable_no_free_agent:
                        break

        has_active = bool(rt["running"]) or (
            not rt.get("paused") and any(t.get("status") in ("queued", "failed") for t in store.get("tasks", []))
        )
        if has_active and (now - float(rt.get("lastTick", 0) or 0)) >= 30.0:
            rt["lastTick"] = now
        if changed:
            save_store(store)
        if not rt_existed or json.dumps(rt, sort_keys=True) != rt_before:
            save_runtime(rt)
    return changed, has_active


def tick(procs: dict, daemon_pid: int = 0) -> bool:
    """One scheduler pass. Returns True if tasks.json changed."""
    changed, _ = _tick_impl(procs, daemon_pid)
    return changed


def wake_daemon() -> bool:
    if not daemon_lock_held():
        return False
    try:
        pid = int((state_dir() / "daemon.pid").read_text().strip())
    except (OSError, ValueError):
        return False
    if pid > 0:
        try:
            os.kill(pid, signal.SIGUSR1)
            return True
        except OSError:
            pass
    return False


def daemon_loop() -> int:
    state_dir().mkdir(parents=True, exist_ok=True)
    lock_file = open(state_dir() / "daemon.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # already running
    (state_dir() / "daemon.pid").write_text(str(os.getpid()))
    stop = {"flag": False}
    procs: dict = {}
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def _notify_pipe() -> None:
        try:
            os.write(wake_w, b"\x01")
        except OSError:
            pass

    def on_stop(_signum, _frame):
        stop["flag"] = True
        _notify_pipe()

    def on_wake(_signum, _frame):
        _notify_pipe()

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    signal.signal(signal.SIGUSR1, on_wake)
    try:
        while not stop["flag"]:
            rotate_daemon_log()
            has_active = False
            try:
                _, has_active = _tick_impl(procs, os.getpid())
            except Exception as exc:  # keep the queue alive on bad input
                try:
                    with open(state_dir() / "daemon.log", "a") as log:
                        log.write(f"{now_iso()} tick error: {exc!r}\n")
                except OSError:
                    pass
            cfg = load_agents()
            if has_active:
                poll = float(cfg.get("pollSeconds", 1.5))
            else:
                poll = float(cfg.get("idlePollSeconds", max(5.0, float(cfg.get("pollSeconds", 1.5)))))
            poll = max(0.2, poll)
            try:
                ready_r, _, _ = select.select([wake_r], [], [], poll)
                if ready_r:
                    try:
                        os.read(wake_r, 1024)
                    except OSError:
                        pass
            except (InterruptedError, ValueError, OSError):
                pass
    finally:
        for fd in (wake_r, wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            (state_dir() / "daemon.pid").unlink()
        except OSError:
            pass
    return 0


def daemon_lock_held() -> bool:
    lock_path = state_dir() / "daemon.lock"
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "a+") as lf:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(lf, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def ensure_daemon() -> bool:
    ensure_boot_id_recorded()
    if daemon_lock_held():
        return False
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
    print(json.dumps({
        "tasks": ordered_tasks(store),
        "running": rt.get("running", {}),
        "paused": bool(rt.get("paused", False)),
    }, indent=2))
    return 0


def cmd_add(args) -> int:
    with locked():
        store = load_store()
        status = "paused" if getattr(args, "paused", False) else "queued"
        task = new_task(
            store, args.title, args.notes or "", args.priority or "medium",
            args.workdir or "", status=status, pinned_agent=getattr(args, "agent", "") or "",
            model=getattr(args, "model", "") or "",
            allow_bus=bool(getattr(args, "allow_bus", False)),
        )
        save_store(store)
    wake_daemon()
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
        if getattr(args, "agent", None) is not None:
            pinned = args.agent.strip()
            if pinned:
                task["pinnedAgent"] = pinned
            else:
                task.pop("pinnedAgent", None)
        if getattr(args, "model", None) is not None:
            model = args.model.strip()
            if model:
                task["model"] = model
            else:
                task.pop("model", None)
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
    wake_daemon()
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
        cleanup_job_dir(task["id"])
    wake_daemon()
    print(json.dumps({"deleted": task["id"]}))
    return 0


def cmd_clear_completed(_args) -> int:
    with locked():
        store = load_store()
        removed = clear_completed_tasks(store)
        if removed:
            save_store(store)
    wake_daemon()
    print(json.dumps({"cleared": removed, "count": len(removed)}))
    return 0


def _read_optional_tail(path: Path, max_bytes: int = 8192) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read(max_bytes).decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def cmd_show(args) -> int:
    store = load_store()
    task = find_task(store, args.id)
    if not task:
        print(f"Task not found: {args.id}", file=sys.stderr)
        return 1
    job = jobs_dir() / task["id"]
    exit_txt = _read_optional_tail(job / "exit_code", 64)
    progress = _read_optional_tail(job / "progress.md", 16384)
    result = _read_optional_tail(job / "result.md", 16384)
    log_tail = "\n".join(_read_optional_tail(job / "log.txt", 16384).splitlines()[-40:])
    errors = [
        h for h in task.get("history", [])
        if str(h.get("event", "")).startswith("failed") or h.get("event") == "retry"
    ]
    payload = {
        "task": task,
        "jobDir": str(job),
        "exitCode": exit_txt,
        "progress": progress,
        "result": result,
        "logTail": log_tail,
        "errors": errors,
    }
    print(json.dumps(payload, indent=2))
    return 0


def cmd_logs(args) -> int:
    store = load_store()
    task = find_task(store, args.id)
    if not task:
        print(f"Task not found: {args.id}", file=sys.stderr)
        return 1
    log_path = jobs_dir() / task["id"] / "log.txt"
    if not log_path.is_file():
        return 0
    lines = _read_optional_tail(log_path, 131072).splitlines()
    n = max(1, int(getattr(args, "lines", 80) or 80))
    for line in lines[-n:]:
        print(line)
    return 0


def cmd_retry(args) -> int:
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
        task["attempts"] = 0
        task["status"] = "queued"
        task["assignee"] = ""
        task.pop("approval", None)
        task.pop("approvedAgent", None)
        _clear_task_failure_state(task)
        add_history(task, "retry-manual")
        save_store(store)
    wake_daemon()
    print(json.dumps(task))
    return 0


def cmd_approve(args) -> int:
    with locked():
        store = load_store()
        task = find_task(store, args.id)
        if not task:
            print(f"Task not found: {args.id}", file=sys.stderr)
            return 1
        approval = task.get("approval")
        if not isinstance(approval, dict) or not approval.get("agent"):
            print(f"Task has no pending approval request: {args.id}", file=sys.stderr)
            return 1
        agent = str(approval.get("agent") or "")
        task["approvedAgent"] = agent
        task.pop("approval", None)
        add_history(task, "approval-allowed", agent=agent, model=str(approval.get("model") or ""))
        save_store(store)
    wake_daemon()
    print(json.dumps(task))
    return 0


def cmd_reject(args) -> int:
    with locked():
        store = load_store()
        task = find_task(store, args.id)
        if not task:
            print(f"Task not found: {args.id}", file=sys.stderr)
            return 1
        approval = task.get("approval")
        if not isinstance(approval, dict) or not approval.get("agent"):
            print(f"Task has no pending approval request: {args.id}", file=sys.stderr)
            return 1
        cfg = load_agents()
        agent = str(approval.get("agent") or "")
        rejected = sorted(set(task.get("rejectedAgents") or []) | {agent})
        task["rejectedAgents"] = rejected
        fallback = approval_fallback_agents(cfg)
        if fallback:
            task["allowedAgents"] = fallback
        if str(task.get("pinnedAgent") or "").strip().lower() == agent.lower():
            task.pop("pinnedAgent", None)
        if str(task.get("approvedAgent") or "").strip().lower() == agent.lower():
            task.pop("approvedAgent", None)
        task.pop("approval", None)
        if task.get("status") in ("queued", "failed"):
            task["status"] = "queued"
        add_history(task, "approval-rejected", agent=agent)
        save_store(store)
    wake_daemon()
    print(json.dumps(task))
    return 0


def cmd_pause(args) -> int:
    tid = getattr(args, "id", None)
    if tid:
        with locked():
            store = load_store()
            task = find_task(store, tid)
            if not task:
                print(f"Task not found: {tid}", file=sys.stderr)
                return 1
            rt = load_runtime()
            info = rt.get("running", {}).pop(task["id"], None)
            if info:
                terminate_proc(None, info)
                save_runtime(rt)
            task["status"] = "paused"
            task["assignee"] = ""
            task.pop("approval", None)
            task.pop("approvedAgent", None)
            add_history(task, "paused")
            save_store(store)
        wake_daemon()
        print(json.dumps(task))
        return 0
    with locked():
        rt = load_runtime()
        rt["paused"] = True
        save_runtime(rt)
    wake_daemon()
    print(json.dumps({"paused": True}))
    return 0


def cmd_resume(args) -> int:
    tid = getattr(args, "id", None)
    if tid:
        with locked():
            store = load_store()
            task = find_task(store, tid)
            if not task:
                print(f"Task not found: {tid}", file=sys.stderr)
                return 1
            task["status"] = "queued"
            task["assignee"] = ""
            add_history(task, "resumed")
            save_store(store)
        wake_daemon()
        print(json.dumps(task))
        return 0
    with locked():
        rt = load_runtime()
        rt["paused"] = False
        save_runtime(rt)
    wake_daemon()
    print(json.dumps({"paused": False}))
    return 0


def cmd_stop(args) -> int:
    tid = getattr(args, "id", None)
    if not tid:
        stop_daemon()
        return 0
    with locked():
        store = load_store()
        task = find_task(store, tid)
        if not task:
            print(f"Task not found: {tid}", file=sys.stderr)
            return 1
        rt = load_runtime()
        info = rt.get("running", {}).pop(task["id"], None)
        if info:
            terminate_proc(None, info)
            save_runtime(rt)
        # Stopping discards all progress; pausing keeps the job folder.
        cleanup_job_dir(task["id"])
        task["status"] = "stopped"
        task["assignee"] = ""
        task["attempts"] = 0
        task["handoffs"] = 0
        task.pop("approval", None)
        task.pop("approvedAgent", None)
        _clear_task_failure_state(task)
        task.pop("lastAgent", None)
        add_history(task, "stopped")
        save_store(store)
    wake_daemon()
    print(json.dumps(task))
    return 0


def cmd_start(args) -> int:
    with locked():
        store = load_store()
        task = find_task(store, args.id)
        if not task:
            print(f"Task not found: {args.id}", file=sys.stderr)
            return 1
        task["status"] = "queued"
        task["assignee"] = ""
        task["attempts"] = 0
        task["handoffs"] = 0
        task.pop("approval", None)
        task.pop("approvedAgent", None)
        _clear_task_failure_state(task)
        add_history(task, "started-manual")
        save_store(store)
    wake_daemon()
    print(json.dumps(task))
    return 0


def cmd_doctor(args) -> int:
    cfg = load_agents()
    usage = load_usage()
    rt = load_runtime()
    threshold = float(cfg.get("limitThreshold", 0.85))
    hard_threshold = float(cfg.get("hardLimitThreshold", 1.0))
    boot_id = read_boot_id()
    boot_method = "env" if os.environ.get("TASKS_BOOT_ID") is not None else (
        "/proc/sys/kernel/random/boot_id" if Path("/proc/sys/kernel/random/boot_id").exists() else "fallback"
    )
    agents_report = []
    for p in cfg.get("agents", []):
        if not p.get("id"):
            continue
        cmd = p.get("command") or []
        binary = str(p.get("binary") or (cmd[0] if cmd else "")).strip()
        resolved_bin = shutil.which(binary) if binary else None
        st = agent_status(p, usage, threshold, rt=rt, hard_threshold=hard_threshold)
        aid = p["id"]
        rc = p.get("readyCheck")
        uid = str(rc.get("usageId") or aid) if isinstance(rc, dict) else aid
        agents_report.append({
            "id": aid,
            "name": p.get("name", aid),
            "binary": binary,
            "binaryPath": resolved_bin or "",
            "usagePresent": (uid in usage) or (aid in usage),
            **st,
        })
    report = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "bootId": boot_id,
        "bootMethod": boot_method,
        "tmux": shutil.which("tmux") or "",
        "daemonRunning": daemon_lock_held(),
        "queuePaused": bool(rt.get("paused", False)),
        "paths": {
            "pluginDir": str(PLUGIN_DIR),
            "stateDir": str(state_dir()),
            "userAgentsFile": str(user_agents_file()),
            "userAgentsExists": user_agents_file().is_file(),
            "usageDir": str(usage_dir()),
            "usageDirExists": usage_dir().is_dir(),
        },
        "agents": agents_report,
    }
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        print(f"Platform: {report['platform']} | Python {report['python']}")
        print(f"Boot ID: {boot_id or '(unavailable)'} ({boot_method})")
        print(f"Daemon: {'running' if report['daemonRunning'] else 'stopped'} | Queue: {'paused' if report['queuePaused'] else 'active'}")
        print(f"tmux: {report['tmux'] or 'not found'}")
        print(f"State dir: {report['paths']['stateDir']}")
        print(f"User config: {report['paths']['userAgentsFile']} ({'present' if report['paths']['userAgentsExists'] else 'not created'})")
        print(f"Usage dir: {report['paths']['usageDir']} ({'present' if report['paths']['usageDirExists'] else 'not present'})")
        print("Agents:")
        for a in agents_report:
            flags = [
                "enabled" if a["enabled"] else "disabled",
                "installed" if a["installed"] else "missing",
                "ready" if a["ready"] else "not-ready",
            ]
            if a.get("atLimit"):
                flags.append("at-limit")
            elif a["nearLimit"]:
                flags.append("near-limit")
            print(f"  - {a['id']} ({a['name']}): {', '.join(flags)} | bin={a['binaryPath'] or a['binary']}")
    return 0


def cmd_agents(_args) -> int:
    cfg = load_agents()
    usage = load_usage()
    threshold = float(cfg.get("limitThreshold", 0.85))
    hard_threshold = float(cfg.get("hardLimitThreshold", 1.0))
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
            **agent_status(p, usage, threshold, rt=rt, hard_threshold=hard_threshold),
        }
        if p.get("defaultModel"):
            entry["defaultModel"] = p["defaultModel"]
        if p.get("models"):
            entry["models"] = p["models"]
        if p.get("modelsByComplexity"):
            entry["modelsByComplexity"] = p["modelsByComplexity"]
        if p.get("note"):
            entry["note"] = p["note"]
        out.append(entry)
    print(json.dumps(out, indent=2))
    return 0


def summarize_metrics(days: float = 7.0, now: float | None = None) -> dict:
    now_ts = time.time() if now is None else now
    cutoff = (now_ts - float(days) * 86400.0) if days and days > 0 else 0.0
    path = metrics_path()
    events: list[dict] = []
    if path.is_file():
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    ep = float(rec.get("epoch") or _parse_iso_ts(rec.get("ts", "")) or 0)
                    if cutoff > 0 and ep < cutoff:
                        continue
                    events.append(rec)
        except OSError:
            pass

    totals = {
        "events": len(events),
        "started": 0,
        "completed": 0,
        "retried": 0,
        "failed": 0,
        "handoffs": 0,
        "splits": 0,
        "avgDurationSec": None,
        "successRate": None,
    }
    dur_sum = 0.0
    dur_cnt = 0
    by_agent: dict[str, dict] = {}
    by_agent_model: dict[str, dict] = {}

    def _bucket(mapping: dict, key: str, extra: dict) -> dict:
        if key not in mapping:
            mapping[key] = {
                **extra,
                "started": 0,
                "completed": 0,
                "retried": 0,
                "failed": 0,
                "handoffs": 0,
                "splits": 0,
                "totalLogBytes": 0,
                "errorClasses": {},
                "_durSum": 0.0,
                "_durCnt": 0,
            }
        return mapping[key]

    ev_map = {
        "task_started": "started",
        "task_completed": "completed",
        "task_retry": "retried",
        "task_failed": "failed",
        "task_handoff": "handoffs",
        "task_split": "splits",
    }

    for rec in events:
        ev = str(rec.get("event") or "")
        field = ev_map.get(ev)
        if not field:
            continue
        totals[field] += 1
        agent = str(rec.get("agent") or "(unknown)")
        model = str(rec.get("model") or "(default)")
        am_key = f"{agent} | {model}"
        ab = _bucket(by_agent, agent, {"agent": agent})
        amb = _bucket(by_agent_model, am_key, {"agent": agent, "model": model})
        for b in (ab, amb):
            b[field] += 1
            if isinstance(rec.get("bytes_log"), (int, float)):
                b["totalLogBytes"] += int(rec["bytes_log"])
            ec = str(rec.get("errorClass") or "")
            if ec:
                b["errorClasses"][ec] = b["errorClasses"].get(ec, 0) + 1
            if isinstance(rec.get("duration_s"), (int, float)):
                b["_durSum"] += float(rec["duration_s"])
                b["_durCnt"] += 1
        if isinstance(rec.get("duration_s"), (int, float)):
            dur_sum += float(rec["duration_s"])
            dur_cnt += 1

    if dur_cnt > 0:
        totals["avgDurationSec"] = round(dur_sum / dur_cnt, 2)
    finished_total = totals["completed"] + totals["failed"]
    if finished_total > 0:
        totals["successRate"] = round(totals["completed"] / finished_total, 4)

    def _finalize(mapping: dict) -> list[dict]:
        rows = []
        for _k, b in sorted(mapping.items()):
            dc = b.pop("_durCnt")
            ds = b.pop("_durSum")
            b["avgDurationSec"] = round(ds / dc, 2) if dc > 0 else None
            fin = b["completed"] + b["failed"]
            b["successRate"] = round(b["completed"] / fin, 4) if fin > 0 else None
            rows.append(b)
        return rows

    return {
        "days": days,
        "metricsFile": str(metrics_path()),
        "totals": totals,
        "byAgent": _finalize(by_agent),
        "byAgentModel": _finalize(by_agent_model),
    }


def cmd_stats(args) -> int:
    days = float(getattr(args, "days", 7) or 7)
    summary = summarize_metrics(days=days)
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2))
        return 0
    t = summary["totals"]
    sr = f"{t['successRate'] * 100:.1f}%" if t["successRate"] is not None else "n/a"
    avg_d = f"{t['avgDurationSec']}s" if t["avgDurationSec"] is not None else "n/a"
    print(f"Task stats (last {days:g} days) | file={summary['metricsFile']}")
    print(
        f"Totals: started={t['started']} completed={t['completed']} retried={t['retried']} "
        f"failed={t['failed']} handoffs={t['handoffs']} splits={t['splits']} "
        f"success={sr} avg_dur={avg_d}"
    )
    if not summary["byAgentModel"]:
        print("No metrics events recorded in window.")
        return 0
    print("By agent / model:")
    for row in summary["byAgentModel"]:
        r_sr = f"{row['successRate'] * 100:.1f}%" if row["successRate"] is not None else "n/a"
        r_dur = f"{row['avgDurationSec']}s" if row["avgDurationSec"] is not None else "n/a"
        errs = f" errors={row['errorClasses']}" if row["errorClasses"] else ""
        print(
            f"  - {row['agent']} ({row['model']}): started={row['started']} done={row['completed']} "
            f"retry={row['retried']} fail={row['failed']} handoff={row['handoffs']} "
            f"success={r_sr} avg={r_dur}{errs}"
        )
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
    p_add.add_argument("--paused", action="store_true")
    p_add.add_argument("--agent", default="")
    p_add.add_argument("--model", default="", help="Model override for the chosen agent")
    p_add.add_argument("--allow-bus", action="store_true", help="Always include agentbus instructions in prompts")
    p_add.set_defaults(func=cmd_add)

    p_edit = sub.add_parser("edit")
    p_edit.add_argument("id")
    p_edit.add_argument("--title")
    p_edit.add_argument("--notes")
    p_edit.add_argument("--priority", choices=PRIORITY_NAMES)
    p_edit.add_argument("--workdir")
    p_edit.add_argument("--status", choices=("queued", "paused", "stopped", "done", "failed", "split"))
    p_edit.add_argument("--agent")
    p_edit.add_argument("--model")
    p_edit.set_defaults(func=cmd_edit)

    p_del = sub.add_parser("delete")
    p_del.add_argument("id")
    p_del.set_defaults(func=cmd_delete)

    sub.add_parser("clear-completed").set_defaults(func=cmd_clear_completed)

    p_prio = sub.add_parser("priority")
    p_prio.add_argument("id")
    p_prio.add_argument("priority", choices=PRIORITY_NAMES)
    p_prio.set_defaults(func=cmd_edit, title=None, notes=None, workdir=None, status=None, agent=None, model=None)

    p_show = sub.add_parser("show")
    p_show.add_argument("id")
    p_show.set_defaults(func=cmd_show)

    p_logs = sub.add_parser("logs")
    p_logs.add_argument("id")
    p_logs.add_argument("--lines", type=int, default=80)
    p_logs.set_defaults(func=cmd_logs)

    p_retry = sub.add_parser("retry")
    p_retry.add_argument("id")
    p_retry.set_defaults(func=cmd_retry)

    p_approve = sub.add_parser("approve")
    p_approve.add_argument("id")
    p_approve.set_defaults(func=cmd_approve)

    p_reject = sub.add_parser("reject")
    p_reject.add_argument("id")
    p_reject.set_defaults(func=cmd_reject)

    p_pause = sub.add_parser("pause")
    p_pause.add_argument("id", nargs="?")
    p_pause.set_defaults(func=cmd_pause)

    p_resume = sub.add_parser("resume")
    p_resume.add_argument("id", nargs="?")
    p_resume.set_defaults(func=cmd_resume)

    p_start = sub.add_parser("start")
    p_start.add_argument("id")
    p_start.set_defaults(func=cmd_start)

    p_stop_task = sub.add_parser("stop")
    p_stop_task.add_argument("id", nargs="?")
    p_stop_task.set_defaults(func=cmd_stop)

    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_stats = sub.add_parser("stats")
    p_stats.add_argument("--days", type=float, default=7.0)
    p_stats.add_argument("--json", action="store_true")
    p_stats.set_defaults(func=cmd_stats)

    p_once = sub.add_parser("daemon")
    p_once.set_defaults(func=lambda _a: daemon_loop())

    p_ensure = sub.add_parser("ensure-daemon")
    p_ensure.set_defaults(func=lambda _a: ensure_daemon() and 0 or 0)

    args = parser.parse_args()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
