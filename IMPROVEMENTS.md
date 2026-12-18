# AI-Task-Manager (`manyeeter.tasks`) — Technical Audit & Improvement Guide

This document provides a full engineering analysis of [`Manyeeter/AI-Task-Manager`](https://github.com/Manyeeter/AI-Task-Manager) along with concrete recommendations for bug fixes, feature additions/removals, efficiency gains, cross-machine portability, and a logical step-by-step execution guide for a coding agent.

---

## Part I: Repository Analysis & Recommendations

### 1. Current Architecture Summary

The repository implements an Omarchy/Quickshell bar widget paired with a Python standard-library scheduler daemon:

- [`manifest.json`](manifest.json) — Omarchy `bar-widget` manifest (`manyeeter.tasks`, entry point `Panel.qml`).
- [`Panel.qml`](Panel.qml) — Quickshell widget (`BarIconButton` + `KeyboardPanel`) that watches `tasks.json` via `FileView` + a 2s polling `Timer`, and mutates state by queuing `python3 tasksd.py ...` subprocesses.
- [`tasksd.py`](tasksd.py) — File-locked (`fcntl.flock`) JSON task store, CLI, complexity/cost/keyword router, and `1.5s` polling daemon (`daemon_loop` / `tick`).
- [`freebuff_run.py`](freebuff_run.py) — Isolated `tmux` wrapper that drives `/usr/bin/freebuff` interactively and polls `tmux capture-pane` for completion markers (`result.md`, `split.json`).
- [`agents.json`](agents.json) — Global scheduler thresholds and profiles for 8 agent CLIs (`freebuff`, `openclaw`, `opencode`, `pi`, `copilot`, `codex`, `claude`, `agy`).
- [`i18n/en.json`](i18n/en.json) — English translation catalog loaded via `Commons.Translations`.

---

### 2. Critical Bugs & Correctness Issues to Fix

1. **Unsafe Task Creation Race in `Panel.qml` (`addTask` vs `tasksd.py`):**
   - `Panel.qml` (`#L410-L478`) only allows entering `title` and `priority` when adding a task; `notes` and `workdir` can only be added afterward via inline Edit (`#L707-L814`).
   - Meanwhile, `tasksd.py` (`#L663`, `#L941`) falls back to `Path.home()` when `workdir` is empty and polls every `1.5s`. An idle agent with `--dangerously-skip-permissions` / `--allow-all` can claim and start the task in `$HOME` **before** the user finishes clicking Edit to set `workdir` and `notes`.
2. **Post-Reboot PID Reuse Hazard (`runtime.json` vs `sync_boot_id`):**
   - `sync_boot_id()` (`tasksd.py#L350-L361`) tracks `bootId` in `tasks.json` and clears completed tasks on reboot, **but `runtime.json` does not store `bootId` or process start times**.
   - If the machine reboots while a task was `running`, `rt["running"]` still holds the old `pid`/`pgid`. On startup, `pid_alive(pid)` (`#L139-L148`) can match an unrelated OS process with the same recycled PID, and `requeue()` / `terminate_proc()` (`#L592-L613`) will later send `SIGTERM`/`SIGKILL` to that unrelated process group.
3. **Concurrent Same-Directory Execution Hazard (No `workdir` Lock):**
   - `tick()` can schedule multiple free agents simultaneously on different tasks pointing at the same `workdir`, causing concurrent file edits, git index locks, and corrupted builds.
4. **Prompt Placeholder Re-Substitution & `ARG_MAX` Risk (`tasksd.py#L657-L660`):**
   - `str(part).replace("{prompt}", prompt).replace("{plugin_dir}", str(PLUGIN_DIR))` runs two sequential `.replace()` calls. If a task's `title` or `notes` contains the literal string `{plugin_dir}`, it gets expanded into `PLUGIN_DIR`. Passing the full multi-line prompt as a CLI argument also risks hitting OS `ARG_MAX` and leaks task details in `/proc/<pid>/cmdline`.
5. **Silent `rc == 0` Completion Without Output Verification (`tasksd.py#L857-L860`):**
   - `tasksd.py` marks any task `done` when `rc == 0`, without checking whether `result.md` was written or non-empty (unlike `freebuff_run.py`). CLIs that exit `0` after printing an error or refusing work are falsely marked `done`.
6. **Sub-Word False Positives in `tag_matches()` (`tasksd.py#L429-L432`):**
   - `complexity_of()` uses word-boundary matching (`_has_term`), whereas `tag_matches()` uses raw substring `k in hay`. Short synonym tokens (`"ui"`, `"fix"`, `"doc"`, `"plan"`) match inside unrelated words (`"require"`, `"prefix"`, `"docker"`, `"explanation"`), skewing agent scores.
7. **Log Tail Blind Spot (`limit_error_in_log`, `tasksd.py#L756-L764`):**
   - `limit_error_in_log()` seeks to `logOffset` and reads only the first `65536` bytes (`fh.read(65536)`). Rate-limit errors occurring after 64 KB of output are missed completely.
8. **Malformed `split.json` Retry Loop (`read_split`, `tasksd.py#L698-L723`):**
   - Invalid JSON is renamed to `split.invalid`, **but** valid JSON whose `subtasks` field is empty, non-list, or yields zero valid entries returns `None` without renaming `split.json`, causing it to be re-parsed on every tick.
9. **Handoffs Consume Failure Retries (`tasksd.py#L688`, `#L745-L753`, `#L864`):**
   - `start_task()` increments `attempts` unconditionally, and `requeue()` on `handoff-near-limit` or `handoff-timeout` does not distinguish handoffs from failures. Four quota handoffs exhaust `maxAttempts` (`4`), causing a single subsequent error to mark the task `failed`.
10. **QML Inline Edit Form Destruction & Silent CLI Errors (`Panel.qml`):**
    - `Repeater { model: root.filteredTasks }` (`Panel.qml#L481-L487`) binds to a regenerated JS array; every `tasksFile.reload()` (every 2s or on any daemon tick) recreates all `TaskRow` delegates, disrupting focus/cursor state during inline editing.
    - `root.message` (`Panel.qml#L55`, `#L143`) is never rendered, and `ctl` (`Panel.qml#L265-L271`) ignores non-zero exit codes and `stderr`, so CLI failures are invisible in the UI.
11. **`ensure_daemon()` PID-File Race & PID Reuse (`tasksd.py#L952-L967`):**
    - `ensure_daemon()` checks `daemon.pid` with `pid_alive(pid)` rather than probing `daemon.lock` (`fcntl.flock(..., LOCK_EX | LOCK_NB)`), which is vulnerable to startup races and PID reuse.
12. **Unbounded State/Log Growth:**
    - `jobs/<id>/` directories are never deleted on `cmd_delete`, `cmd_clear_completed`, or `sync_boot_id()`, and `daemon.log` / `jobs/<id>/log.txt` have no size cap or rotation.
13. **Usage Percentage Scale Ambiguity (`max_usage_percent`, `tasksd.py#L273-L280`):**
    - `limitThreshold` is documented as a `0.0–1.0` fraction (`0.85`), yet the field is named `percent`. If any usage producer writes `0–100` values (e.g., `85`), `85 >= 0.85` immediately marks the agent `nearLimit` and `score_agent()` applies `-170` penalty.

---

### 3. Features to Add vs. Remove

#### Features to Add

| Priority | Feature | Why It Matters |
| :--- | :--- | :--- |
| **P0** | **Expandable "Details" in Add Form (`notes`, `workdir`, `hold`)** | Prevents tasks from launching in `$HOME` before users set `workdir` and `notes`. Allow creating a task in a `paused`/`hold` state or entering details before queuing. |
| **P0** | **Per-`workdir` Concurrency Lock (or Optional Git Worktree Isolation)** | Prevents two running agents from modifying the same repository simultaneously. |
| **P0** | **User Config Override Layer (`$XDG_CONFIG_HOME/.../agents.json`)** | Lets users customize agent commands, weights, and `enabled` flags without modifying git-tracked plugin files (and works when plugin dir is read-only). |
| **P1** | **Task Inspector & Lifecycle Controls in UI (`Panel.qml`) & CLI** | View `result.md`, `progress.md`, `log.txt` tail, `complexity`, `attempts`, and failure history; add **Retry** (`failed`), **Stop/Requeue** (`running`), **Run Now / Pause Queue**, and **Open Job Folder**. |
| **P1** | **Declarative Agent Readiness Checks (`readyCheck` in `agents.json`)** | Replaces hardcoded `pi_configured()` / `freebuff_configured()` in Python with configurable `envAny`, `filesAny`, and optional probe commands, avoiding false `ready: true` when an unauthenticated binary is in `PATH`. |
| **P1** | **`tasksd.py doctor`, `show <id>`, `logs <id>`, `retry <id>`, `pause`/`resume`** | Essential CLI ergonomics for debugging why an agent wasn't chosen, inspecting outputs, and recovering failed jobs. |
| **P1** | **Automated Test Suite (`tests/`)** | Zero tests currently exist. Unit tests for scoring, word-boundary matching, `split.json`, PID/boot safety, workdir locking, and QML safety prevent regressions. |
| **P2** | **Optional Desktop Notifications** | Notify on `done`, `failed`, or `split` via `omarchy-notification-send` or `notify-send` when available (configurable, off/quiet option). |
| **P2** | **Configurable Completed-Task Retention** | Replace silent wipe-on-reboot with configurable retention (`clearOnReboot`, `retainCompletedHours`, `maxCompleted`) and prune deleted/expired `jobs/<id>/` folders. |
| **P2** | **Optional Agent Pinning (`--agent`) & Model Override** | Let power users pin a specific task to a specific agent (e.g., `--agent claude`) when routing heuristics aren't desired. |

#### Features to Remove, Simplify, or Decouple

1. **Remove Dead Preemption Code (`allow_busy` in `choose_agent()`, `tasksd.py#L496-L536`):**
   - `allow_busy` is only ever called as `False` (`#L892`) and contradicts the documented no-preemption scheduler. Remove the unused parameter and preemption branch.
2. **Remove Hardcoded Personal/Machine-Specific Logic from Core:**
   - Remove `~/.config/manicode/autoswitch-freebuff.py` (`freebuff_run.py#L24`), hardcoded `~/Work` fallback (`#L102`), and `/usr/bin/freebuff` assumption (`#L40`) from default code paths; replace with optional hook/env configuration.
   - Remove machine-specific status notes from default [`agents.json`](agents.json#L36) (e.g., `"OpenClaw is not installed on this machine"`).
   - Remove hardcoded `if aid == "pi"` / `elif aid == "freebuff"` branches from `agent_status()` (`tasksd.py#L291-L296`).
3. **Decouple `freebuff_run.py` into an Optional Adapter (`adapters/freebuff_run.py`):**
   - Moving TUI-specific `tmux` screen-scraping into `adapters/` keeps the core scheduler clean and makes it obvious how to add or disable TUI wrappers.
4. **Remove Unconditional Background Polling / Idle Disk Writes:**
   - Remove unconditional `save_runtime(rt)` on every tick (`tasksd.py#L912`).
   - Remove the unconditional 2s `FileView` reload timer when the panel is closed (`Panel.qml#L258-L263`).
   - Remove unused `root.message` dead property (by wiring it to an inline error banner in `Panel.qml`).

---

### 4. Efficiency & Performance Improvements

1. **Stop Idle Disk Thrashing (`tasksd.py#L912`, `#L769`, `#L941`):**
   - **Problem:** Every `1.5s`, `daemon_loop` reads `agents.json` **twice** (`tick()` + `daemon_loop()`), scans all JSON files in `usage_dir()`, acquires `tasks.lock`, reads `tasks.json` + `runtime.json`, and atomically writes `runtime.json` (`write_json_atomic` creates `.tmp.<pid>` + `os.replace`) even when the queue is completely empty (~57,600 unnecessary atomic renames/day).
   - **Fix:**
     - Cache `agents.json` by `(st_mtime_ns, st_size)`.
     - Only call `save_runtime(rt)` when `running`, `cooldowns`, or `pid` changed (or throttle `lastTick` heartbeat writes to e.g. every `30s` while active and `0` when idle).
     - Skip `load_usage()` when `rt["running"]` is empty and no tasks are `queued`/`failed`.
     - Add a wake mechanism (`SIGUSR1` to `daemon.pid` or a lightweight Unix domain socket) from CLI mutators (`add`, `edit`, `delete`, `priority`) so `pollSeconds` can relax to `5s–10s` when idle while keeping response latency near `0ms` when tasks are added.
2. **Eliminate Repeated Per-Tick `PATH` Lookups & Sorting (`tasksd.py#L880-L908`):**
   - **Problem:** `ordered_tasks(store)` is re-sorted inside `6 ranks * 2 passes = 12` loop iterations, and `choose_agent()` calls `agent_status()` (which invokes `shutil.which()` and reads credential JSON files) for every `(task, agent)` pair.
   - **Fix:** Sort `store["tasks"]` once per tick, group by `(status, priority)`, and precompute `agent_status()` once per tick before evaluating tasks.
3. **Reduce `Panel.qml` QML Thrashing & Wakeups:**
   - Replace `Repeater { model: root.filteredTasks }` JS-array reassignment with an incrementally-updated `ListModel` (keyed by `id`) so `TaskRow` delegates and inline edit state are preserved across reloads.
   - Run the safety-net reload `Timer` only while `root.opened || root.openCount > 0 || root.runningCount > 0` (at `1500ms` when open/running, `0`/stopped when idle and relying on `FileView.watchChanges` or `FolderListModel`/directory watch).
4. **Optimize `freebuff_run.py` & Log Handling:**
   - Replace repeated `subprocess.run(["tmux", "capture-pane", ...])` every `1.0s` with `tmux pipe-pane` streaming output to a log file (or adaptive polling `0.5s -> 2.0s`) to reduce subprocess spawns.
   - Bound `log.txt` tail reads to the last `64 KB` from EOF (clamped to `logOffset`).

---

### 5. Cross-Machine & Environment Compatibility

1. **Layered Configuration & Read-Only Plugin Support:**
   - Load base defaults from `PLUGIN_DIR / "agents.json"`, then deep-merge user overrides from `$XDG_CONFIG_HOME/omarchy/tasks/agents.json` (or `TASKS_AGENTS_FILE` if set). This ensures `git pull` or package upgrades never clobber local agent preferences.
2. **OS & Kernel Portability (`tasksd.py`, `freebuff_run.py`):**
   - `read_boot_id()` (`tasksd.py#L129-L136`) relies solely on Linux `/proc/sys/kernel/random/boot_id`. Add fallbacks for macOS (`sysctl -n kern.boottime`) and BSD/generic POSIX (e.g., `who -b` or `uptime -s` hashed, or persisted PID+start-time verification via `ps -o lstart=`).
   - Verify process identity (`bootId` + process start time or cmdline check) before sending `SIGTERM`/`SIGKILL` to a PID read from `runtime.json` or `daemon.pid`.
   - Avoid Linux/distro-specific paths like `/usr/bin/freebuff` as first choice; detect wrapper scripts dynamically (e.g., inspect `shutil.which("freebuff")` or check `realpath` / shebang / `TASKS_FREEBUFF_BIN`) so Homebrew, Nix, `~/.local/bin`, and `/usr/local/bin` installs all work.
3. **Non-Omarchy & Headless Compatibility:**
   - Keep `tasksd.py` 100% functional without Omarchy/Quickshell:
     - When `$XDG_STATE_HOME/omarchy/agents/usage` does not exist, treat external usage as unavailable rather than assuming all agents are authenticated; rely on `readyCheck` in `agents.json`.
     - Add a fallback state directory option (or document `TASKS_STATE_DIR`) and ship an example `contrib/tasks-daemon.service` systemd `--user` unit for non-Omarchy/headless setups.
     - Normalize `max_usage_percent()` values (`if val > 1.0: val /= 100.0`) so both `0.0–1.0` fractions and `0–100` percentages work seamlessly.
4. **Agent CLI Diversity Across Machines:**
   - Different machines have different subsets of agents and different CLI versions. Make `agents.json` tolerant of unknown/missing tools, allow a `readyCheck` schema (`envAny`, `filesAny`, `cmd`), and provide `tasksd.py doctor` to check each configured agent's binary, flags, and readiness on the current machine.
   - Make dangerous permission flags (`--dangerously-skip-permissions`, `--allow-all`, `--full-auto`) configurable via a global/per-agent `permissionMode` or clearly documented in `agents.json` overrides so security-conscious machines can opt into stricter modes.
5. **Omarchy Shell / Locale / Theme Polish (`Panel.qml`, `i18n/en.json`):**
   - Fix fragmented translation concatenation at `Panel.qml#L679` (`statusLabel + " · " + subtaskOf`) by using whole parameterized strings in `i18n/en.json` (e.g., `"statusWithParent": "%1 · part of %2"`).
   - Use `strings.tn(...)` pluralization for open/done counts so all 50 Omarchy locales render grammatically.
   - Add a `tooltipText` on `BarIconButton` (`Panel.qml#L292`), ensuring any dynamic text passed to shared Omarchy components is sanitized against QML RichText/markup.
   - Keep `Panel.qml` `python3` invocation configurable or resolve via `/usr/bin/env python3` (consistent with PATH) and surface clear UI feedback if `python3` or `tasksd.py` fails.

---

## Part II: Step-by-Step Guide for a Coding Agent

Follow these phases in order. Complete each phase's verification checks before moving to the next.

### Agent Guardrails (Read Before Editing)
- Keep Python dependencies strictly within the **Python 3 standard library** (no `pip` packages).
- Preserve existing CLI subcommands (`add`, `edit`, `priority`, `delete`, `clear-completed`, `list`, `agents`, `tick`, `daemon`, `ensure-daemon`, `stop`) and `tasks.json` `schemaVersion: 1` compatibility.
- Keep all file writes to `tasks.json` and `runtime.json` atomic (`write_json_atomic`) and under `locked()` (`tasks.lock`).
- In `Panel.qml`, keep `textFormat: Text.PlainText` on all `Text` elements and follow Omarchy plugin rules (no `Text.AutoText` on dynamic data, `Style.duration()` for any animations, `strings.t` / `strings.tn` inside bindings).
- Do not commit or modify personal/machine-specific state under `~/.local/state` or `~/.config` during development; test using temporary directories via `TASKS_STATE_DIR`, `TASKS_AGENTS_FILE`, `TASKS_USAGE_DIR`, and `TASKS_BOOT_ID`.

---

### Phase 1: Establish Test Harness & Fix Critical Safety/Correctness Bugs

**Goal:** Add a `unittest` suite and eliminate data-corruption, PID-reuse, and prompt-injection bugs.

1. **Create `tests/` with `unittest` scaffolding:**
   - Add `tests/test_tasksd.py` using `tempfile.TemporaryDirectory` + `TASKS_STATE_DIR` / `TASKS_AGENTS_FILE` / `TASKS_USAGE_DIR` / `TASKS_BOOT_ID` overrides.
2. **Fix PID reuse & post-reboot process tracking in `tasksd.py`:**
   - Implement a cross-platform `read_boot_id()` (Linux `/proc/sys/kernel/random/boot_id`, macOS `sysctl -n kern.boottime`, fallback to `uptime -s` or empty string) and a `proc_start_time(pid)` helper (reading `/proc/<pid>/stat` field 22 on Linux, or `ps -p <pid> -o lstart=` fallback).
   - Store `bootId` in `runtime.json` and `startTime` in `rt["running"][tid]`.
   - In `tick()`, if `rt.get("bootId") != current_boot_id` (when non-empty), clear stale `rt["running"]` entries and requeue any tasks still marked `"running"` **without** calling `terminate_proc()` on recycled PIDs.
   - In `pid_alive()` / `terminate_proc()`, verify `startTime` matches (when recorded) before signaling.
   - Update `ensure_daemon()` to probe `daemon.lock` (`fcntl.flock(..., LOCK_EX | LOCK_NB)`) instead of relying solely on `daemon.pid`.
3. **Fix prompt placeholder substitution & `ARG_MAX` safety (`tasksd.py`):**
   - Replace chained `.replace("{prompt}", ...).replace("{plugin_dir}", ...)` in `start_task()` with single-pass regex substitution (`re.sub(r"\{(prompt|prompt_file|job_dir|plugin_dir)\}", ...)`).
   - Add `{prompt_file}` and `{job_dir}` placeholders so CLIs that accept a file or short instruction don't need the entire prompt on `argv`.
4. **Fix `tag_matches()`, `limit_error_in_log()`, `read_split()`, and handoff `attempts` (`tasksd.py`):**
   - Update `tag_matches()` to use `_has_term(hay, k)` instead of `k in hay`.
   - Update `limit_error_in_log()` to read the **last 64 KB** from EOF (clamped to `>= logOffset`).
   - Update `read_split()` so valid JSON with invalid/empty `subtasks` is also renamed to `split.invalid` instead of looping forever.
   - Track `handoffs` separately from `attempts` (do not increment failure `attempts` when `requeue()` is triggered by `handoff-near-limit` or `handoff-timeout`).
5. **Add output verification on `rc == 0` (`tasksd.py`):**
   - Add a configurable `requireResultFile` option (default `true` for jobs using `build_prompt`), or check `result.md` existence/non-emptiness when `rc == 0` (with a clear history event like `"failed-empty-result"` if missing, configurable per agent for simple one-shot tools).
6. **Verify:**
   - Run `python3 -m unittest discover -s tests -v`.

---

### Phase 2: Per-Workdir Concurrency Safety & Layered Configuration

**Goal:** Prevent concurrent edits in the same project directory and make configuration portable across machines.

1. **Enforce per-`workdir` mutual exclusion (`tasksd.py`):**
   - Resolve `Path(workdir).resolve()` (defaulting to `Path.home().resolve()` when empty, or configurable `defaultWorkdir`) for running and candidate tasks.
   - In `choose_agent()` / `tick()`, skip starting a task if another currently running task shares the same resolved `workdir` (or if one workdir is a parent/child of the other, unless `allowConcurrentWorkdir: true` is configured).
2. **Add layered configuration (`tasksd.py` + `agents.json`):**
   - Resolve user config at `$XDG_CONFIG_HOME/omarchy/tasks/agents.json` (fallback `~/.config/omarchy/tasks/agents.json`).
   - Load `PLUGIN_DIR / "agents.json"` as base, then merge user config (override top-level settings; merge `agents` list by matching `"id"` so users can disable an agent or tweak `command`/`weight` in 3 lines without copying the whole file). Preserve `TASKS_AGENTS_FILE` as highest-priority override.
3. **Clean up `agents.json` defaults & add declarative `readyCheck`:**
   - Remove machine-specific notes from `agents.json` (e.g., `openclaw` local note).
   - Add an optional `readyCheck` object on agent profiles:
     ```json
     "readyCheck": {
       "envAny": ["OPENAI_API_KEY"],
       "filesAny": ["~/.pi/agent/auth.json", "~/.pi/agent/models.json"],
       "usageId": "pi"
     }
     ```
   - Replace hardcoded `if aid == "pi"` / `elif aid == "freebuff"` in `agent_status()` with generic evaluation of `readyCheck` + `usage_dir()` fallback (returning `ready: false` when `readyCheck` is defined and none of its conditions pass, and keeping `usage.get(aid, {}).get("ready")` authoritative when present).
   - Normalize `max_usage_percent()`: if a limit's `percent > 1.0`, divide by `100.0` (clamped `[0.0, 1.0]`).
4. **Remove dead `allow_busy` preemption logic (`tasksd.py`):**
   - Clean up `choose_agent()` to remove unused `allow_busy` parameter and dead lower-priority preemption branch.
5. **Verify:**
   - Add unit tests for workdir collision prevention, layered config merging, `readyCheck` evaluation, and `0..1` vs `0..100` usage normalization.
   - Run `python3 -m unittest discover -s tests -v`.

---

### Phase 3: Scheduler Efficiency, State Retention & CLI Tooling

**Goal:** Eliminate idle disk writes, optimize `tick()`, bound disk/log growth, and add diagnostic CLI commands.

1. **Eliminate redundant I/O & sorting in `tasksd.py`:**
   - Cache `agents.json` (both base and user override) using `(mtime_ns, size)`.
   - In `tick()`, check early if there are any `running`, `queued`, or `failed` tasks; skip `load_usage()` and per-agent `shutil.which()` checks when idle.
   - Precompute `ordered_tasks` once and `agent_status` once per tick before the `SCHEDULE_RANKS` loop.
   - Only call `save_runtime(rt)` when `running`, `cooldowns`, `pid`, or `bootId` changed (or throttle `lastTick` updates to every `30s` only while daemon is actively managing work).
2. **Add immediate daemon wakeup (`SIGUSR1` or Unix socket):**
   - Have `daemon_loop()` handle `SIGUSR1` (interrupting its sleep wait cleanly via `threading.Event` or `signal.sigwaitinfo` / `select` on a self-pipe).
   - Send `SIGUSR1` to `daemon.pid` at the end of mutating CLI commands (`cmd_add`, `cmd_edit`, `cmd_delete`, `cmd_retry`, `cmd_resume`).
   - Raise default idle `pollSeconds` (or adaptive sleep: `1.5s` when running/queued, `5.0s` when idle).
3. **Add job cleanup & log rotation (`tasksd.py`):**
   - Add `cleanup_job_dir(task_id)` called on `cmd_delete`, `cmd_clear_completed`, and configurable retention pruning (`retainCompletedHours` / `clearOnReboot` replacing hard wipe on reboot).
   - Cap `daemon.log` (rotate to `daemon.log.1` above e.g. 2 MB).
4. **Add new CLI subcommands (`tasksd.py`):**
   - `show <id>` — Print full task JSON plus `progress.md`, `result.md`, and error summary.
   - `logs <id> [--lines N]` — Print tail of `jobs/<id>/log.txt`.
   - `retry <id>` — Reset `attempts` and re-queue a `failed` or `done` task.
   - `pause` / `resume` — Global queue pause flag stored in `runtime.json` (`paused: true/false`) so users can batch-add tasks safely.
   - `doctor` — Print environment summary (OS, `boot_id` method, `tmux`, state/config paths, each agent's binary resolution, `readyCheck` result, and `usage` file status).
5. **Verify:**
   - Add tests verifying idle `tick()` performs zero writes to `runtime.json` and `tasks.json`, `retry`/`pause`/`resume`/`doctor` CLI behavior, and `cleanup_job_dir`.
   - Run `python3 -m unittest discover -s tests -v`.

---

### Phase 4: Decouple & Harden `freebuff_run.py`

**Goal:** Make TUI wrapping portable across machines and decouple personal scripts.

1. **Move `freebuff_run.py` to `adapters/freebuff_run.py` (keep a thin compatibility shim or update `agents.json`):**
   - Update `agents.json` command to `{plugin_dir}/adapters/freebuff_run.py` (or keep `freebuff_run.py` as a forwarding shim if backwards compatibility with existing user `agents.json` is needed).
2. **Remove machine-specific assumptions in `freebuff_run.py`:**
   - Replace hardcoded `AUTOSWITCH_HELPER` (`~/.config/manicode/autoswitch-freebuff.py`) with an optional `TASKS_FREEBUFF_PRE_HOOK` env var (no-op if unset).
   - Replace hardcoded `/usr/bin/freebuff` preference with `TASKS_FREEBUFF_BIN` env var, then `shutil.which("freebuff")` while skipping known backgrounding wrappers (e.g., if resolved path is inside `omarchy/overrides/bin/` or is a tiny shell wrapper, resolve next executable on `PATH` or fallback `/usr/bin/freebuff`).
   - Replace hardcoded `home / "Work"` fallback in `pick_effective_cwd()` with `job_dir` -> `Path.home()`.
   - Replace `1.0s` polling `capture_pane` loop with adaptive backoff (`0.5s` while waiting for prompt, `2.0s` while running) and ensure `tmux` server cleanup happens reliably in `finally`.
3. **Verify:**
   - Add unit tests for `find_freebuff_binary()`, `pick_effective_cwd()`, and wrapper detection with mocked `PATH` / temp executables.

---

### Phase 5: Upgrade `Panel.qml` & `i18n/en.json`

**Goal:** Fix the add-task UX race, preserve inline edit state, expose logs/errors/controls, and align fully with Omarchy UI/i18n guidelines.

1. **Fix `addTask` details & race condition (`Panel.qml`):**
   - Add an expandable "Details" section in the Add form (`notes`, `workdir`, and optional "Pause/Hold" or "Add as queued"). Pressing a toggle button (`󰍉` / `Details`) expands `notes` and `workdir` fields **before** submitting `addTask()` so tasks start with the right `workdir` and `notes` on the first run.
   - Update `addTask()` to pass `--notes=...` and `--workdir=...` (and `--paused` if supported).
2. **Stabilize `TaskRow` delegates (`Panel.qml`):**
   - Replace `Repeater { model: root.filteredTasks }` JS-array binding with a `ListModel` synced by task `id` (updating properties in-place, inserting/moving/removing only changed items) so `tasksFile.reload()` does not destroy an active inline edit form or reset scroll/focus.
   - Upgrade `editNotesField` to support multi-line input (`TextArea` with `Ctrl+Enter` to save) or clear helper hint.
3. **Wire error handling & add Task Inspector + Queue Controls (`Panel.qml`):**
   - Check `ctl` `Process` `exitCode` and capture `stderr` via `StdioCollector`; display errors in an inline dismissible banner bound to `root.message` (`Text.PlainText`).
   - Add header **Pause / Resume** toggle and **BarIconButton `tooltipText`** (showing open/running counts, sanitized).
   - Add per-row actions:
     - **Expand / Inspect** toggle showing `complexity`, `attempts`, `workdir`, `lastAgent`, and reading `result.md` / `progress.md` / error info from `jobs/<id>/` (via `FileView` or `tasksd.py show <id>`).
     - **Retry** button on `failed` tasks (`tasksd.py retry <id>`).
     - **Requeue / Stop** button on `running` tasks (`tasksd.py edit <id> --status=queued`).
4. **Optimize polling & fix i18n (`Panel.qml` + `i18n/en.json`):**
   - Make the safety-net reload `Timer` active only when `root.opened || root.openCount > 0 || root.runningCount > 0` (`interval: root.opened ? 1500 : 5000`).
   - Fix fragmented translation string (`Panel.qml#L679`) by adding whole parameterized strings (`"statusWithParent": "%1 · part of %2"`) and pluralized summary keys (`strings.tn(...)`) in `i18n/en.json`.
   - Ensure `Panel.qml` passes `omarchy plugin validate` and `omarchy agent look plugin` with zero QML warnings.
5. **Verify:**
   - Run `omarchy plugin validate .` and `omarchy agent look plugin .` (and `--set` states if supported on the machine).

---

### Phase 6: Documentation, Systemd Unit & Final Verification

**Goal:** Update docs, add standalone service template, and verify everything end-to-end.

1. **Add `contrib/tasks-daemon.service`:**
   - Standard `systemd --user` unit running `python3 %h/.config/omarchy/plugins/manyeeter.tasks/tasksd.py daemon` for users who want the scheduler active independently of the bar widget.
2. **Update `README.md`:**
   - Document layered user config (`$XDG_CONFIG_HOME/omarchy/tasks/agents.json`), new CLI commands (`doctor`, `show`, `logs`, `retry`, `pause`, `resume`), `readyCheck` schema, per-workdir locking, non-Omarchy/standalone usage, and how to run the test suite.
3. **Final End-to-End Verification:**
   - Run full test suite: `python3 -m unittest discover -s tests -v`.
   - Run `python3 tasksd.py doctor` (with safe temp `TASKS_STATE_DIR`) and verify JSON/text output.
   - Run `omarchy plugin validate .` and inspect `git diff` for cleanliness, preserved comments, and no leaked local paths.
