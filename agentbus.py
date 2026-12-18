#!/usr/bin/python3
"""Agent bus for manyeeter.tasks: let agents talk to each other and run
parallel sessions with different models.

Subcommands:
  send <from> <to> <message...>     Send a mailbox message ("*" broadcasts)
  inbox <agent> [--all] [--peek]    Read unread mailbox messages
  ask --agent ID [--model M] ...    Run one synchronous sibling session, print its output
  session start --agent ID [--model M] --prompt TEXT   Start a detached session
  session list                      Show sessions and their state
  session wait <id> [--timeout N]   Wait for a session and print its output
  session output <id> [--lines N]   Print a session's output
  session kill <id>                 Terminate a session
  agents                            List agents, models and default models

State lives in $TASKS_STATE_DIR (default ~/.local/state/omarchy/tasks):
  bus/<agent>.jsonl     mailbox messages for an agent
  bus/public.jsonl      broadcast messages
  sessions/<id>/        meta.json, prompt.txt, output.log, exit_code
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
import tasksd  # noqa: E402

VALID_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_MESSAGE_CHARS = 20000
DEFAULT_MAX_CONCURRENT_SESSIONS = 2
DEFAULT_MAX_SESSION_SECONDS = 900
DEFAULT_MAX_ASK_BYTES = 32768
DEFAULT_ASK_TIMEOUT_SEC = 180
DEFAULT_MAX_OUTPUT_CHARS = 16000
DEFAULT_SESSION_RETAIN_HOURS = 24.0
DEFAULT_MAX_RETAINED_SESSIONS = 50


def _env_or_cfg_num(env_name: str, cfg: dict, key: str, default, cast):
    raw_env = os.environ.get(env_name, "").strip()
    if raw_env:
        try:
            return cast(raw_env)
        except ValueError:
            pass
    val = cfg.get(key)
    if val is not None:
        try:
            return cast(val)
        except (TypeError, ValueError):
            pass
    return default


def bus_limits(cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else tasksd.load_agents()
    return {
        "maxConcurrentSessions": _env_or_cfg_num(
            "AGENTBUS_MAX_CONCURRENT_SESSIONS", cfg, "maxConcurrentSessions",
            DEFAULT_MAX_CONCURRENT_SESSIONS, int,
        ),
        "maxSessionSeconds": _env_or_cfg_num(
            "AGENTBUS_MAX_SESSION_SECONDS", cfg, "maxSessionSeconds",
            DEFAULT_MAX_SESSION_SECONDS, float,
        ),
        "maxAskBytes": _env_or_cfg_num(
            "AGENTBUS_MAX_ASK_BYTES", cfg, "maxAskBytes",
            DEFAULT_MAX_ASK_BYTES, int,
        ),
        "defaultAskTimeoutSec": _env_or_cfg_num(
            "AGENTBUS_ASK_TIMEOUT_SEC", cfg, "defaultAskTimeoutSec",
            DEFAULT_ASK_TIMEOUT_SEC, float,
        ),
        "maxOutputChars": _env_or_cfg_num(
            "AGENTBUS_MAX_OUTPUT_CHARS", cfg, "maxAskOutputChars",
            DEFAULT_MAX_OUTPUT_CHARS, int,
        ),
        "sessionRetainHours": _env_or_cfg_num(
            "AGENTBUS_SESSION_RETAIN_HOURS", cfg, "sessionRetainHours",
            DEFAULT_SESSION_RETAIN_HOURS, float,
        ),
        "maxRetainedSessions": _env_or_cfg_num(
            "AGENTBUS_MAX_RETAINED_SESSIONS", cfg, "maxRetainedSessions",
            DEFAULT_MAX_RETAINED_SESSIONS, int,
        ),
    }


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def bus_dir() -> Path:
    return tasksd.state_dir() / "bus"


def sessions_dir() -> Path:
    return tasksd.state_dir() / "sessions"


def check_name(value: str, what: str) -> str:
    value = str(value or "").strip()
    if not VALID_NAME.match(value):
        raise SystemExit(f"Invalid {what}: {value!r}")
    return value


@contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Mailbox
# ---------------------------------------------------------------------------

def cmd_send(args) -> int:
    sender = check_name(args.sender, "sender")
    recipient = args.recipient.strip()
    if recipient != "*":
        recipient = check_name(recipient, "recipient")
    text = " ".join(args.message).strip()
    if not text:
        print("Message must not be empty", file=sys.stderr)
        return 2
    if len(text) > MAX_MESSAGE_CHARS:
        print(f"Message too long (max {MAX_MESSAGE_CHARS} chars)", file=sys.stderr)
        return 2
    rec = {
        "id": secrets.token_hex(8),
        "from": sender,
        "to": recipient,
        "text": text,
        "at": iso_now(),
    }
    target = bus_dir() / ("public.jsonl" if recipient == "*" else f"{recipient}.jsonl")
    with file_lock(bus_dir() / ".lock"):
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    print(json.dumps(rec))
    return 0


def _read_jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("id"):
                    out.append(rec)
    except OSError:
        pass
    return out


def cmd_inbox(args) -> int:
    agent = check_name(args.agent, "agent")
    msgs = _read_jsonl(bus_dir() / f"{agent}.jsonl") + _read_jsonl(bus_dir() / "public.jsonl")
    msgs.sort(key=lambda m: str(m.get("at", "")))
    cursor_path = bus_dir() / f"{agent}.cursor"
    seen = set(load_json(cursor_path, []) or [])
    unread = msgs if args.all else [m for m in msgs if m.get("id") not in seen]
    if not args.peek:
        new_seen = (list(seen) + [m["id"] for m in unread])[-1000:]
        write_json_atomic(cursor_path, new_seen)
    if args.json:
        print(json.dumps(unread, indent=2))
        return 0
    if not unread:
        print("(no new messages)")
        return 0
    for m in unread:
        print(f"[{m.get('at', '')}] from {m.get('from', '?')}: {m.get('text', '')}")
    return 0


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def find_profile(cfg: dict, agent_id: str) -> dict | None:
    for p in cfg.get("agents", []):
        if p.get("id") == agent_id:
            return p
    return None


def profile_supports_model(profile: dict) -> bool:
    if profile.get("modelArgs"):
        return True
    return any("{model}" in str(part) for part in profile.get("command") or [])


def build_command(profile: dict, *, prompt: str, prompt_file: Path, job_dir: Path,
                  model: str) -> list[str]:
    return tasksd.build_command(
        profile, prompt=prompt, prompt_file=prompt_file, job_dir=job_dir, model=model,
    )


def session_exit_path(sdir: Path) -> Path:
    return sdir / "exit_code"


def session_state(sdir: Path) -> dict:
    meta = load_json(sdir / "meta.json", {}) or {}
    exit_path = session_exit_path(sdir)
    rc = None
    if exit_path.is_file():
        try:
            rc = int(exit_path.read_text().strip())
        except (OSError, ValueError):
            rc = 1
    if rc is not None:
        status = "done" if rc == 0 else "failed"
    elif tasksd.pid_alive(int(meta.get("pid") or 0), str(meta.get("startTime") or "")):
        status = "running"
    else:
        status = "lost"
    return {**meta, "status": status, "exitCode": rc,
            "log": str(sdir / "output.log")}


def _new_session_id() -> str:
    return "s" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def _active_sessions() -> list[dict]:
    base = sessions_dir()
    if not base.is_dir():
        return []
    active = []
    for sdir in base.iterdir():
        if (sdir / "meta.json").is_file():
            st = session_state(sdir)
            if st.get("status") == "running":
                active.append(st)
    return active


def _extract_usage_from_log(log_path: Path) -> dict | None:
    """Best-effort parse of structured token/cost metadata from session output tail."""
    try:
        size = log_path.stat().st_size
        with open(log_path, "rb") as fh:
            if size > 32768:
                fh.seek(size - 32768)
            tail = fh.read(32768).decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        s = line.strip()
        if not (s.startswith("{") and s.endswith("}")):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        out = {}
        for k in ("tokens", "input_tokens", "output_tokens", "total_tokens", "cost", "total_cost_usd"):
            if k in obj and isinstance(obj[k], (int, float, dict)):
                out[k] = obj[k]
        if out:
            return out
    return None


def ensure_agent_approved(parent_id: str, cfg: dict, profile: dict, agent: str,
                          model: str) -> None:
    """Halt a task's agentbus call until the user allows or rejects the agent."""
    aid_l = agent.strip().lower()
    while True:
        with tasksd.locked():
            store = tasksd.load_store()
            task = tasksd.find_task(store, parent_id)
            if not task:
                raise SystemExit("The task that asked for this agent no longer exists.")
            if str(task.get("assignee") or "").strip().lower() == aid_l:
                return
            granted = str(task.get("approvedAgent") or "").strip().lower()
            if granted == aid_l:
                task.pop("approvedAgent", None)
                tasksd.add_history(task, "bus-agent-approved", agent=agent)
                tasksd.save_store(store)
                return
            rejected, allowed = tasksd.task_agent_pool_excludes(task)
            if aid_l in rejected or (allowed and aid_l not in allowed):
                raise SystemExit(f"Use of {agent} was rejected for this task.")
            approval = task.get("approval")
            if not (isinstance(approval, dict) and str(approval.get("agent") or "").strip().lower() == aid_l):
                if isinstance(approval, dict) and approval.get("agent"):
                    raise SystemExit("Task already has a different pending approval request.")
                task["approval"] = {
                    "agent": agent,
                    "agentName": str(profile.get("name") or agent),
                    "model": model,
                    "reason": f"Task agent {task.get('assignee') or '?'} wants to delegate to {agent}",
                    "requestedAt": tasksd.now_iso(),
                }
                tasksd.add_history(task, "approval-requested", agent=agent, model=model)
                tasksd.save_store(store)
        deadline = time.time() + 300
        while time.time() < deadline:
            time.sleep(0.5)
            with tasksd.locked():
                store = tasksd.load_store()
                task = tasksd.find_task(store, parent_id)
                if not task:
                    raise SystemExit("The task that asked for this agent no longer exists.")
                approval = task.get("approval")
                if isinstance(approval, dict) and str(approval.get("agent") or "").strip().lower() == aid_l:
                    continue
                rejected, allowed = tasksd.task_agent_pool_excludes(task)
                if aid_l in rejected or (allowed and aid_l not in allowed):
                    raise SystemExit(f"Use of {agent} was rejected for this task.")
                granted = str(task.get("approvedAgent") or "").strip().lower()
                if granted == aid_l:
                    task.pop("approvedAgent", None)
                    tasksd.add_history(task, "bus-agent-approved", agent=agent)
                    tasksd.save_store(store)
                    return
                raise SystemExit(f"Approval request for {agent} was cancelled.")
        with tasksd.locked():
            store = tasksd.load_store()
            task = tasksd.find_task(store, parent_id)
            if task and (task.get("approval") or {}).get("agent") == agent:
                task.pop("approval", None)
                tasksd.add_history(task, "approval-expired", agent=agent)
                tasksd.save_store(store)
        raise SystemExit(f"Timed out waiting for approval to use {agent}.")


def start_session(agent: str, model: str, prompt: str, cwd: str,
                  timeout: float, complexity: int | None = None,
                  force: bool = False, is_ask: bool = False) -> tuple[str, Path]:
    agent = check_name(agent, "agent")
    cfg = tasksd.load_agents()
    limits = bus_limits(cfg)
    max_ask_bytes = int(limits["maxAskBytes"])
    prompt_bytes = len(prompt.encode("utf-8"))
    if not force and max_ask_bytes > 0 and prompt_bytes > max_ask_bytes:
        raise SystemExit(
            f"Prompt exceeds maxAskBytes ({prompt_bytes} > {max_ask_bytes} bytes); pass --force to override"
        )
    profile = find_profile(cfg, agent)
    if not profile:
        raise SystemExit(f"Unknown agent: {agent} (see: agentbus.py agents)")
    model_req = (model or "").strip()
    effective_model = tasksd.resolve_model(profile, complexity=complexity, explicit_model=model_req)
    if tasksd.agent_requires_approval(profile, cfg):
        parent_id = os.environ.get("TASKS_TASK_ID", "").strip()
        if not parent_id:
            raise SystemExit(
                f"Use of {agent} needs approval. Run it from a task and approve it in the popup."
            )
        ensure_agent_approved(parent_id, cfg, profile, agent, effective_model)
    supports_model = profile_supports_model(profile)
    if model_req and not supports_model:
        print(f"Note: agent {agent!r} has no model option; requested model "
              f"{model_req!r} is ignored.", file=sys.stderr)
    models = [str(m) for m in (profile.get("models") or [])]
    if model_req and models and model_req not in models:
        print(f"Note: model {model_req!r} is not in the listed models for {agent!r}: "
              f"{', '.join(models)}", file=sys.stderr)

    max_session_sec = float(limits["maxSessionSeconds"])
    if timeout <= 0:
        if is_ask:
            timeout = float(limits["defaultAskTimeoutSec"])
        else:
            timeout = float(profile.get("timeoutSec") or cfg.get("defaultTimeoutSec") or 1800)
        if not force and max_session_sec > 0 and timeout > max_session_sec:
            timeout = max_session_sec
    elif not force and max_session_sec > 0 and timeout > max_session_sec:
        print(f"Note: clamping timeout {int(timeout)}s to maxSessionSeconds ({int(max_session_sec)}s).",
              file=sys.stderr)
        timeout = max_session_sec

    cwd_path = Path(os.path.expanduser(cwd or os.getcwd()))
    if not cwd_path.is_dir():
        cwd_path = Path.home()

    with file_lock(sessions_dir() / ".lock"):
        max_concurrent = int(limits["maxConcurrentSessions"])
        if not force and max_concurrent > 0:
            active = _active_sessions()
            if len(active) >= max_concurrent:
                raise SystemExit(
                    f"Active session limit reached ({len(active)}/{max_concurrent}); "
                    "wait/kill a session or pass --force to override"
                )
        sid = _new_session_id()
        sdir = sessions_dir() / sid
        sdir.mkdir(parents=True, exist_ok=True)
        prompt_file = sdir / "prompt.txt"
        prompt_file.write_text(prompt)
        cmd = build_command(
            profile, prompt=prompt, prompt_file=prompt_file, job_dir=sdir,
            model=effective_model if supports_model else "",
        )
        if not cmd:
            raise SystemExit(f"Agent {agent!r} has no command configured")
        meta = {
            "id": sid,
            "agent": agent,
            "model": effective_model if supports_model else "",
            "requestedModel": model_req,
            "modelSupported": supports_model,
            "promptBytes": prompt_bytes,
            "cwd": str(cwd_path),
            "startedAt": iso_now(),
            "startedAtEpoch": time.time(),
            "timeoutSec": timeout,
            "cmd": cmd,
            "pid": 0,
            "pgid": 0,
            "startTime": "",
            "parentTask": os.environ.get("TASKS_TASK_ID", ""),
            "parentSession": os.environ.get("TASKS_BUS_SESSION", ""),
        }
        write_json_atomic(sdir / "meta.json", meta)
        child_env = dict(os.environ)
        child_env.pop("TASKS_JOB_DIR", None)
        child_env.pop("TASKS_TASK_ID", None)
        child_env["TASKS_STATE_DIR"] = str(tasksd.state_dir())
        if meta["parentTask"]:
            child_env["TASKS_BUS_PARENT"] = meta["parentTask"]
        child_env["TASKS_BUS_SESSION"] = sid
        log = open(sdir / "output.log", "ab")
        try:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "_exec", str(sdir)],
                cwd=str(cwd_path), env=child_env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        finally:
            log.close()
        meta["pid"] = proc.pid
        meta["pgid"] = proc.pid
        meta["startTime"] = tasksd.proc_start_time(proc.pid)
        write_json_atomic(sdir / "meta.json", meta)
    return sid, sdir


def cmd_exec(args) -> int:
    sdir = Path(args.session_dir).resolve()
    meta = load_json(sdir / "meta.json", {}) or {}
    cmd = [str(x) for x in (meta.get("cmd") or [])]
    timeout = float(meta.get("timeoutSec") or 1800)
    rc = 127
    if not cmd:
        print("[agentbus] empty command", flush=True)
    else:
        try:
            proc = subprocess.Popen(cmd, cwd=meta.get("cwd") or None,
                                    stdin=subprocess.DEVNULL)
        except OSError as exc:
            print(f"[agentbus] failed to start {cmd[0]!r}: {exc}", flush=True)
            proc = None
        if proc is not None:
            try:
                rc = proc.wait(timeout=timeout if timeout > 0 else None)
            except subprocess.TimeoutExpired:
                print(f"\n[agentbus] session timed out after {int(timeout)}s", flush=True)
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=3)
                except (subprocess.SubprocessError, OSError):
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                rc = 124
    try:
        session_exit_path(sdir).write_text(str(rc))
    except OSError:
        pass
    try:
        latest_meta = load_json(sdir / "meta.json", meta) or meta
        now_ep = time.time()
        started_ep = float(latest_meta.get("startedAtEpoch") or now_ep)
        latest_meta["finishedAt"] = iso_now()
        latest_meta["finishedAtEpoch"] = now_ep
        latest_meta["durationSec"] = round(max(0.0, now_ep - started_ep), 3)
        latest_meta["exitCode"] = rc
        out_log = sdir / "output.log"
        if out_log.is_file():
            latest_meta["outputBytes"] = out_log.stat().st_size
            usage_info = _extract_usage_from_log(out_log)
            if usage_info:
                latest_meta["usage"] = usage_info
        write_json_atomic(sdir / "meta.json", latest_meta)
    except OSError:
        pass
    return rc


def read_output(sdir: Path, lines: int = 0) -> str:
    try:
        raw = (sdir / "output.log").read_text(errors="replace")
    except OSError:
        return ""
    if lines and lines > 0:
        raw = "\n".join(raw.splitlines()[-lines:])
    return raw


def wait_session(sid: str, timeout: float) -> tuple[dict, Path]:
    sdir = sessions_dir() / check_name(sid, "session id")
    if not (sdir / "meta.json").is_file():
        raise SystemExit(f"Unknown session: {sid}")
    deadline = time.time() + timeout if timeout and timeout > 0 else None
    while True:
        state = session_state(sdir)
        if state["status"] in ("done", "failed"):
            return state, sdir
        if deadline and time.time() >= deadline:
            return state, sdir
        if state["status"] == "lost":
            return state, sdir
        time.sleep(0.5)


def kill_session(sid: str) -> bool:
    sdir = sessions_dir() / check_name(sid, "session id")
    state = session_state(sdir)
    if state["status"] != "running":
        return False
    info = {"pid": state.get("pid"), "pgid": state.get("pgid"),
            "startTime": state.get("startTime")}
    tasksd.terminate_proc(None, info)
    exit_path = session_exit_path(sdir)
    if not exit_path.exists():
        try:
            exit_path.write_text("143")
        except OSError:
            pass
    return True


def cmd_session_start(args) -> int:
    prompt = _resolve_prompt(args)
    raw_c = int(getattr(args, "complexity", 0) or 0)
    sid, sdir = start_session(
        args.agent, getattr(args, "model", "") or "", prompt,
        getattr(args, "cwd", "") or "", float(getattr(args, "timeout", 0) or 0),
        complexity=raw_c if raw_c > 0 else None,
        force=bool(getattr(args, "force", False)),
    )
    meta = load_json(sdir / "meta.json", {}) or {}
    print(json.dumps({
        "id": sid, "agent": args.agent, "model": meta.get("model", ""),
        "log": str(sdir / "output.log"), "dir": str(sdir),
    }))
    return 0


def _resolve_prompt(args) -> str:
    prompt_file = getattr(args, "prompt_file", None)
    if prompt_file:
        try:
            return Path(os.path.expanduser(prompt_file)).read_text()
        except OSError as exc:
            raise SystemExit(f"Cannot read prompt file: {exc}")
    prompt = getattr(args, "prompt", None)
    if prompt:
        return prompt
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data
    raise SystemExit("A prompt is required (--prompt, --prompt-file or stdin)")


def cmd_session_list(_args) -> int:
    base = sessions_dir()
    out = []
    if base.is_dir():
        for sdir in sorted(base.iterdir()):
            if (sdir / "meta.json").is_file():
                st = session_state(sdir)
                out.append({
                    "id": st.get("id", sdir.name),
                    "agent": st.get("agent", ""),
                    "model": st.get("model", ""),
                    "status": st.get("status"),
                    "exitCode": st.get("exitCode"),
                    "cwd": st.get("cwd", ""),
                    "startedAt": st.get("startedAt", ""),
                    "log": st.get("log", ""),
                })
    print(json.dumps(out, indent=2))
    return 0


def cmd_session_wait(args) -> int:
    state, sdir = wait_session(args.id, float(args.timeout or 0))
    output = read_output(sdir, getattr(args, "lines", 0) or 0)
    if output:
        sys.stdout.write(output)
        if not output.endswith("\n"):
            sys.stdout.write("\n")
    if state["status"] == "running":
        print(f"[agentbus] session {args.id} still running after timeout", file=sys.stderr)
        return 124
    if state["status"] == "lost":
        print(f"[agentbus] session {args.id} process is gone without an exit code", file=sys.stderr)
        return 1
    return int(state.get("exitCode") or 0)


def cmd_session_output(args) -> int:
    sdir = sessions_dir() / check_name(args.id, "session id")
    if not (sdir / "meta.json").is_file():
        raise SystemExit(f"Unknown session: {args.id}")
    output = read_output(sdir, args.lines)
    if output:
        sys.stdout.write(output)
        if not output.endswith("\n"):
            sys.stdout.write("\n")
    return 0


def clean_sessions(max_age_hours: float | None = None, keep: int | None = None) -> list[str]:
    import shutil
    limits = bus_limits()
    retain_h = float(limits["sessionRetainHours"]) if max_age_hours is None else float(max_age_hours)
    keep_n = int(limits["maxRetainedSessions"]) if keep is None else int(keep)
    base = sessions_dir()
    if not base.is_dir():
        return []
    now = time.time()
    finished: list[tuple[float, Path]] = []
    for sdir in sorted(base.iterdir()):
        if not sdir.is_dir() or not (sdir / "meta.json").is_file():
            continue
        st = session_state(sdir)
        if st.get("status") == "running":
            continue
        ts = float(st.get("finishedAtEpoch") or st.get("startedAtEpoch") or sdir.stat().st_mtime)
        finished.append((ts, sdir))
    to_remove: set[Path] = set()
    if retain_h >= 0:
        cutoff = now - retain_h * 3600.0
        for ts, sdir in finished:
            if ts < cutoff:
                to_remove.add(sdir)
    remaining = [(ts, sdir) for ts, sdir in finished if sdir not in to_remove]
    if keep_n >= 0 and len(remaining) > keep_n:
        remaining.sort(key=lambda item: item[0])
        for _ts, sdir in remaining[: len(remaining) - keep_n]:
            to_remove.add(sdir)
    removed_ids = []
    for sdir in sorted(to_remove, key=lambda p: p.name):
        shutil.rmtree(sdir, ignore_errors=True)
        removed_ids.append(sdir.name)
    return removed_ids


def cmd_session_clean(args) -> int:
    max_age = getattr(args, "max_age_hours", None)
    keep = getattr(args, "keep", None)
    removed = clean_sessions(max_age_hours=max_age, keep=keep)
    print(json.dumps({"removed": removed, "count": len(removed)}))
    return 0


def cmd_session_kill(args) -> int:
    killed = kill_session(args.id)
    print(json.dumps({"id": args.id, "killed": killed}))
    return 0


def cmd_ask(args) -> int:
    prompt = _resolve_prompt(args)
    raw_c = int(getattr(args, "complexity", 0) or 0)
    sid, sdir = start_session(
        args.agent, getattr(args, "model", "") or "", prompt,
        getattr(args, "cwd", "") or "", float(getattr(args, "timeout", 0) or 0),
        complexity=raw_c if raw_c > 0 else None,
        force=bool(getattr(args, "force", False)),
        is_ask=True,
    )
    meta = load_json(sdir / "meta.json", {}) or {}
    wait_budget = float(meta.get("timeoutSec") or 180) + 30
    state, sdir = wait_session(sid, wait_budget)
    output = read_output(sdir)
    limits = bus_limits()
    max_chars_arg = getattr(args, "max_output_chars", None)
    max_chars = int(limits["maxOutputChars"]) if max_chars_arg is None else int(max_chars_arg)
    if max_chars > 0 and len(output) > max_chars:
        output = (
            output[:max_chars]
            + f"\n...[truncated to {max_chars} chars; full log: {sdir / 'output.log'}]"
        )
    if output:
        sys.stdout.write(output)
        if not output.endswith("\n"):
            sys.stdout.write("\n")
    if state["status"] == "running":
        print(f"[agentbus] session {sid} still running; check with: "
              f"agentbus.py session output {sid}", file=sys.stderr)
        return 124
    if state["status"] == "lost":
        return 1
    return int(state.get("exitCode") or 0)


def cmd_agents(_args) -> int:
    cfg = tasksd.load_agents()
    out = []
    for p in cfg.get("agents", []):
        if not p.get("id"):
            continue
        out.append({
            "id": p["id"],
            "name": p.get("name", p["id"]),
            "enabled": bool(p.get("enabled", True)),
            "defaultModel": p.get("defaultModel", ""),
            "models": p.get("models", []),
            "modelsByComplexity": p.get("modelsByComplexity", []),
            "supportsModel": profile_supports_model(p),
        })
    print(json.dumps(out, indent=2))
    return 0


def _add_session_args(p, include_max_output: bool = False) -> None:
    p.add_argument("--agent", required=True, help="Agent id from agents.json")
    p.add_argument("--model", default="", help="Model for this session (agent default if omitted)")
    p.add_argument("--complexity", type=int, default=0, help="Optional complexity (1-5) for modelsByComplexity")
    p.add_argument("--prompt", default="", help="Prompt text")
    p.add_argument("--prompt-file", default="", help="Read prompt from a file")
    p.add_argument("--cwd", default="", help="Working directory (default: current)")
    p.add_argument("--timeout", type=float, default=0, help="Timeout in seconds")
    p.add_argument("--force", action="store_true", help="Bypass session concurrency / length / timeout caps")
    if include_max_output:
        p.add_argument("--max-output-chars", type=int, default=None,
                       help="Cap printed output characters (0 for unlimited)")


def main() -> int:
    parser = argparse.ArgumentParser(prog="agentbus", description="Agent-to-agent bus and parallel sessions")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_send = sub.add_parser("send", help="Send a message to another agent's mailbox")
    p_send.add_argument("sender")
    p_send.add_argument("recipient", help="Agent id, or * for broadcast")
    p_send.add_argument("message", nargs="+")
    p_send.set_defaults(func=cmd_send)

    p_inbox = sub.add_parser("inbox", help="Read mailbox messages")
    p_inbox.add_argument("agent")
    p_inbox.add_argument("--all", action="store_true", help="Show read messages too")
    p_inbox.add_argument("--peek", action="store_true", help="Do not mark as read")
    p_inbox.add_argument("--json", action="store_true")
    p_inbox.set_defaults(func=cmd_inbox)

    p_ask = sub.add_parser("ask", help="Run another agent synchronously and print its reply")
    _add_session_args(p_ask, include_max_output=True)
    p_ask.set_defaults(func=cmd_ask)

    p_run = sub.add_parser("run", help="Alias of ask")
    _add_session_args(p_run, include_max_output=True)
    p_run.set_defaults(func=cmd_ask)

    p_sess = sub.add_parser("session", help="Manage parallel agent sessions")
    ssub = p_sess.add_subparsers(dest="session_cmd", required=True)

    p_start = ssub.add_parser("start", help="Start a detached session")
    _add_session_args(p_start)
    p_start.set_defaults(func=cmd_session_start)

    p_list = ssub.add_parser("list", help="List sessions")
    p_list.set_defaults(func=cmd_session_list)

    p_wait = ssub.add_parser("wait", help="Wait for a session and print its output")
    p_wait.add_argument("id")
    p_wait.add_argument("--timeout", type=float, default=0)
    p_wait.add_argument("--lines", type=int, default=0)
    p_wait.set_defaults(func=cmd_session_wait)

    p_out = ssub.add_parser("output", help="Print a session's output")
    p_out.add_argument("id")
    p_out.add_argument("--lines", type=int, default=0)
    p_out.set_defaults(func=cmd_session_output)

    p_kill = ssub.add_parser("kill", help="Terminate a session")
    p_kill.add_argument("id")
    p_kill.set_defaults(func=cmd_session_kill)

    p_clean = ssub.add_parser("clean", help="Remove old finished session directories")
    p_clean.add_argument("--max-age-hours", type=float, default=None,
                         help="Delete finished sessions older than N hours")
    p_clean.add_argument("--keep", type=int, default=None,
                         help="Keep at most N newest finished sessions")
    p_clean.set_defaults(func=cmd_session_clean)

    p_exec = sub.add_parser("_exec")
    p_exec.add_argument("session_dir")
    p_exec.set_defaults(func=cmd_exec)

    sub.add_parser("agents").set_defaults(func=cmd_agents)

    args = parser.parse_args()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
