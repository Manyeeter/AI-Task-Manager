#!/usr/bin/env python3
"""Headless tmux runner for Freebuff CLI tasks in manyeeter.tasks.

Freebuff CLI is an interactive OpenTUI application with no --prompt/--print
flag, and some environments wrap `freebuff` in a backgrounding shell script.
This adapter locates the underlying Freebuff binary, launches it inside an
isolated tmux session, submits the task prompt once the input box is ready,
waits for result.md or split.json, and captures the transcript for tasksd.py.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

READY_MARKERS = ("Enter a coding task", "Add to the current task")
AUTH_MARKERS = ("freebuff login", "Sign in to Freebuff", "Log in to continue")
LIMIT_MARKERS = (
    "Free usage limit reached",
    "usage limit reached",
    "rate limit exceeded",
    "quota exceeded",
    "Session ended",
    "Insufficient credits",
    "out of credits",
)


def is_background_wrapper(candidate: Path) -> bool:
    """Return True if candidate looks like a shell wrapper around freebuff."""
    parts = candidate.parts
    for i in range(len(parts) - 1):
        if parts[i] == "overrides" and parts[i + 1] == "bin":
            return True
    try:
        if candidate.stat().st_size > 16384:
            return False
        raw = candidate.read_bytes()
    except OSError:
        return False
    if not raw.startswith(b"#!"):
        return False
    first_line, _, rest = raw.decode("utf-8", errors="replace").partition("\n")
    is_shell = any(tok in first_line for tok in ("/sh", "/bash", " sh", " bash"))
    if not is_shell:
        return False
    return "REAL_FREEBUFF" in rest or ("freebuff" in rest and ("nohup" in rest or " &" in rest))


def find_freebuff_binary() -> str | None:
    """Return the real Freebuff executable, bypassing backgrounding wrappers."""
    env_bin = os.environ.get("TASKS_FREEBUFF_BIN", "").strip()
    if env_bin:
        cand = Path(os.path.expanduser(env_bin))
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    fallback_wrapper: str | None = None
    seen: set[Path] = set()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        cand = Path(entry) / "freebuff"
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        if resolved in seen:
            continue
        seen.add(resolved)
        if not cand.is_file() or not os.access(cand, os.X_OK):
            continue
        if is_background_wrapper(cand):
            if fallback_wrapper is None:
                fallback_wrapper = str(cand)
            continue
        return str(cand)

    for std in (Path("/usr/bin/freebuff"), Path("/usr/local/bin/freebuff")):
        if std.is_file() and os.access(std, os.X_OK):
            return str(std)
    return fallback_wrapper


def run_pre_hook() -> None:
    """Run optional pre-launch hook configured via TASKS_FREEBUFF_PRE_HOOK."""
    raw = os.environ.get("TASKS_FREEBUFF_PRE_HOOK", "").strip()
    if not raw:
        return
    hook_path = Path(os.path.expanduser(raw))
    if hook_path.is_file():
        cmd = [sys.executable, str(hook_path), "--check"] if hook_path.suffix == ".py" else [str(hook_path)]
    else:
        parts = shlex.split(raw)
        if not parts:
            return
        cmd = parts
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        if res.stdout.strip():
            print(f"[freebuff-runner] pre-hook: {res.stdout.strip()}", flush=True)
    except (OSError, subprocess.SubprocessError):
        pass


def tmux_cmd(sock: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["tmux", "-L", sock, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def session_alive(sock: str, session: str) -> bool:
    return tmux_cmd(sock, "has-session", "-t", session).returncode == 0


def capture_pane(sock: str, session: str, history_lines: int = 300) -> str:
    res = tmux_cmd(sock, "capture-pane", "-p", "-S", f"-{history_lines}", "-t", session)
    return res.stdout if res.returncode == 0 else ""


def send_prompt(sock: str, session: str, text: str) -> None:
    single_line = " ".join(text.split())
    tmux_cmd(sock, "send-keys", "-t", session, "-l", single_line)
    time.sleep(0.25)
    tmux_cmd(sock, "send-keys", "-t", session, "Enter")


def pick_effective_cwd(workdir: Path, job_dir: Path | None) -> Path:
    """Avoid Freebuff's interactive project picker when cwd is $HOME or above."""
    home = Path.home().resolve()
    resolved = workdir.resolve()
    try:
        rel = os.path.relpath(str(home), str(resolved))
    except ValueError:
        rel = ".."
    in_home_or_parent = rel == "." or (not rel.startswith("..") and not os.path.isabs(rel))
    if in_home_or_parent:
        if job_dir is not None and job_dir.is_dir():
            return job_dir.resolve()
        return home
    return resolved


def has_file(path: Path | None) -> bool:
    return path is not None and path.is_file() and path.stat().st_size > 0


def contains_any(text: str, needles: tuple[str, ...]) -> str | None:
    low = text.lower()
    for needle in needles:
        if needle.lower() in low:
            return needle
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a tasksd job via Freebuff TUI in tmux")
    parser.add_argument("--prompt", default="", help="Prompt text if TASKS_JOB_DIR/prompt.md is absent")
    parser.add_argument("--startup-timeout", type=float, default=180.0)
    args = parser.parse_args()

    freebuff_bin = find_freebuff_binary()
    if not freebuff_bin:
        print("freebuff binary not found", file=sys.stderr)
        return 127
    if not shutil.which("tmux"):
        print("tmux is required to run freebuff tasks headlessly", file=sys.stderr)
        return 127

    task_id = os.environ.get("TASKS_TASK_ID", "ad-hoc")
    job_env = os.environ.get("TASKS_JOB_DIR", "").strip()
    job_dir = Path(job_env) if job_env else None
    result_file = (job_dir / "result.md") if job_dir else None
    split_file = (job_dir / "split.json") if job_dir else None
    prompt_file = (job_dir / "prompt.md") if job_dir else None

    workdir = pick_effective_cwd(Path.cwd(), job_dir)
    run_pre_hook()

    sock = f"omarchy-fb-{task_id}-{os.getpid()}"
    session = "job"
    stop_flag = {"stop": False}

    def cleanup() -> None:
        tmux_cmd(sock, "kill-server")

    def on_signal(_signum, _frame) -> None:
        stop_flag["stop"] = True
        cleanup()
        sys.exit(143)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    launch = shlex.join([freebuff_bin, "--trust-agents", "--cwd", str(workdir)])
    tmux_cmd(sock, "kill-server")
    start_res = tmux_cmd(sock, "new-session", "-d", "-x", "140", "-y", "45", "-s", session, launch)
    if start_res.returncode != 0:
        print(f"Failed to start tmux session: {start_res.stderr.strip()}", file=sys.stderr)
        return 1

    try:
        # 1. Wait until Freebuff renders its prompt input box.
        deadline = time.time() + args.startup_timeout
        ready = False
        last_pane = ""
        while time.time() < deadline and not stop_flag["stop"]:
            if not session_alive(sock, session):
                print("Freebuff exited during startup.", file=sys.stderr)
                if last_pane.strip():
                    print(last_pane, file=sys.stderr)
                return 1
            last_pane = capture_pane(sock, session, history_lines=120)
            auth_hit = contains_any(last_pane, AUTH_MARKERS)
            if auth_hit:
                print(last_pane, file=sys.stderr)
                print(f"Freebuff requires authentication ({auth_hit}).", file=sys.stderr)
                return 1
            if any(m in last_pane for m in READY_MARKERS):
                ready = True
                break
            time.sleep(0.5)

        if not ready:
            print(last_pane, file=sys.stderr)
            print("Timed out waiting for Freebuff prompt box.", file=sys.stderr)
            return 1

        # Give OpenTUI a moment to mount input handlers after drawing the placeholder.
        time.sleep(1.0)

        if prompt_file is not None and prompt_file.is_file():
            task_prompt = (
                f"Read and complete all instructions in {prompt_file}. "
                f"Follow every rule in that file, including updating {job_dir / 'progress.md'} "
                f"and writing {result_file} (or {split_file} if splitting)."
            )
        else:
            task_prompt = args.prompt.strip()
        if not task_prompt:
            print("Empty task prompt.", file=sys.stderr)
            return 1

        send_prompt(sock, session, task_prompt)

        # 2. Poll with adaptive backoff until result.md / split.json is written, or the turn finishes/errors.
        nudged = False
        idle_since: float | None = None
        result_seen_at: float | None = None
        submitted_at = time.time()
        poll_interval = 0.5

        while not stop_flag["stop"]:
            time.sleep(poll_interval)
            poll_interval = min(2.0, poll_interval + 0.25)

            if has_file(split_file):
                time.sleep(0.5)
                print(capture_pane(sock, session))
                return 0

            pane = capture_pane(sock, session)
            is_idle = any(m in pane for m in READY_MARKERS) and "Thinking" not in pane

            if has_file(result_file):
                if result_seen_at is None:
                    result_seen_at = time.time()
                # Wait until Freebuff finishes its response turn or 5s after result.md appears.
                if is_idle or (time.time() - result_seen_at >= 5.0):
                    print(pane)
                    return 0
                poll_interval = 0.5
                continue

            if not session_alive(sock, session):
                if pane.strip():
                    print(pane)
                return 0 if (has_file(result_file) or has_file(split_file)) else 1

            limit_hit = contains_any(pane, LIMIT_MARKERS)
            if limit_hit:
                print(pane, file=sys.stderr)
                print(f"Freebuff stopped due to limit/session state: {limit_hit}", file=sys.stderr)
                return 1

            # Detect when Freebuff completed a turn without creating result.md/split.json.
            turn_done = (
                is_idle
                and (time.time() - submitted_at > 4.0)
                and "Chat: New chat" not in pane
            )
            if turn_done:
                if idle_since is None:
                    idle_since = time.time()
                    poll_interval = 0.5
                elif time.time() - idle_since >= 4.0:
                    if result_file is None:
                        print(pane)
                        return 0
                    if not nudged:
                        nudged = True
                        idle_since = None
                        poll_interval = 0.5
                        send_prompt(
                            sock,
                            session,
                            f"Finish any remaining work and write the final summary to {result_file} (or {split_file} if splitting).",
                        )
                        submitted_at = time.time()
                    else:
                        print(pane)
                        print("Freebuff finished without writing result.md or split.json.", file=sys.stderr)
                        return 1
            else:
                idle_since = None
    finally:
        cleanup()

    return 1


if __name__ == "__main__":
    sys.exit(main())
