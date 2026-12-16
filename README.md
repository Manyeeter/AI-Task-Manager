# Tasks (`manyeeter.tasks`)

An Omarchy bar widget and Python scheduler daemon that maintains a persistent task queue for AI coding agents. Add, edit, delete, and prioritize tasks from the desktop bar or the CLI, and let the daemon automatically route each task to the best-fit agent based on complexity, cost tier, domain strengths, and live usage quotas.

- **Plugin ID:** `manyeeter.tasks`
- **Version:** `1.0.0`
- **Kind:** `bar-widget` (Quickshell / Omarchy plugin, default bar section: `right`)
- **Category:** `AI`
- **License:** MIT

---

## Features

- **Desktop Bar Widget (`Panel.qml`):** Displays open task count, highlights when high-priority tasks are active, and opens a keyboard-accessible popup panel with filter tabs (`All`, `Pending`, `Running`, `Completed`), inline editing, and a priority menu.
- **Smart Agent Routing (`tasksd.py`):** Scores enabled, installed, and ready agents using task complexity (`1–5`), cost tiers (`free`, `cheap`, `standard`, `premium`), keyword-matched strengths/weaknesses, and current quota usage.
- **Strict Priority Queue (No Preemption):** Running tasks are never interrupted; waiting tasks start in strict order: `Failed High > High > Failed Medium > Medium > Failed Low > Low`.
- **Quota & Timeout Handoff:** Monitors usage limits in `~/.local/state/omarchy/agents/usage/`. When an agent reaches the limit threshold (`85%` by default) or exceeds its timeout, the daemon stops it, records `lastAgent`, and re-queues the task at the top of its priority band so another agent can continue from `progress.md`.
- **Automatic Task Splitting:** Top-level tasks that are too large for one agent can be split by the assigned agent writing `split.json`, turning subtasks into queued child tasks (subtasks cannot be split again).
- **Automatic Retries & Cooldowns:** Failed runs retry up to `maxAttempts` (`4` by default) with cooldowns on rate-limit errors (`limitCooldownSec`) and recently failed agents (`retryFailedCooldownSec`).
- **Reboot Cleanup:** Tracks the Linux kernel `boot_id` and automatically clears completed (`done` and `split`) tasks after a system restart.
- **Headless Freebuff Runner (`freebuff_run.py`):** Runs `/usr/bin/freebuff` inside an isolated `tmux` session so interactive TUI sessions work reliably as background jobs.

---

## Requirements & Installation

### Requirements

- **Omarchy / Quickshell** (for the `Panel.qml` bar widget)
- **Python 3** (standard library only; no external `pip` dependencies)
- **`tmux`** (required if the `freebuff` agent is enabled)
- One or more supported agent CLIs installed and authenticated on `PATH` (`freebuff`, `opencode`, `pi`, `copilot`, `codex`, `claude`, `agy`, or `openclaw`)

### Installation

Install or symlink this directory into your Omarchy plugins folder as `manyeeter.tasks`:

```bash
mkdir -p ~/.config/omarchy/plugins
ln -s "$(pwd)" ~/.config/omarchy/plugins/manyeeter.tasks
```

Once loaded by the Omarchy bar, `Panel.qml` automatically starts `tasksd.py ensure-daemon` on startup and whenever the panel is opened (or when right-clicking the bar button).

---

## Bar Widget & UI Controls

- **Bar Button:**
  - Shows the task icon (`󰄲`) and the count of open (`queued` + `running`) tasks.
  - Activates/highlights when any open task has `high` priority.
  - **Left-click:** Toggle the task panel.
  - **Right-click:** Ensure the background daemon is running (`ensure-daemon`).
- **Header:**
  - Displays the open/done summary (`%1 open · %2 done`).
  - **Clear completed:** Removes all `done` and `split` tasks from the list.
- **Filter Tabs:** `All`, `Pending` (`queued`), `Running`, and `Completed` (`done` / `split`).
- **Adding a Task:**
  - Type a title, choose a priority chip (`Low`, `Medium`, `High`), and press `Enter` or click the add button (`󰐕`).
  - Press `Esc` inside the input box to close the panel.
- **Task Rows:**
  - **Priority Chip:** Click (or focus and press `Enter` / `Space` / `Down`) to open the priority popup menu (`Up`/`Down` or `j`/`k`, `Enter`/`Space` to select, `Esc` to close).
  - **Edit (`󰏫`):** Opens an inline editor for **Task title**, **Notes for the agents**, **Project folder (optional)**, and **Priority** (`Enter` saves, `Esc` cancels).
  - **Delete (`󰆴`):** Terminates the task if running and removes it from `tasks.json`.

---

## CLI Reference (`tasksd.py`)

All queue operations can also be driven directly from the command line:

```bash
P=~/.config/omarchy/plugins/manyeeter.tasks/tasksd.py

# Add a task
python3 "$P" add "Fix the login bug" --priority high --workdir ~/Work/myproject --notes "Check OAuth callback"

# Edit a task (title, notes, workdir, priority, or status)
python3 "$P" edit t1 --priority medium --notes "Updated scope"
python3 "$P" edit t1 --status queued

# Change priority directly
python3 "$P" priority t1 low

# Delete or clear completed tasks
python3 "$P" delete t1
python3 "$P" clear-completed

# Inspect tasks and agent availability
python3 "$P" list
python3 "$P" agents

# Daemon control & manual scheduler tick
python3 "$P" ensure-daemon
python3 "$P" daemon
python3 "$P" tick
python3 "$P" stop
```

### Supported Commands

| Command | Arguments / Flags | Description |
| :--- | :--- | :--- |
| `add` | `<title>` `[--notes TEXT]` `[--priority low\|medium\|high]` `[--workdir PATH]` | Add a new queued task and print its JSON record |
| `edit` | `<id>` `[--title TEXT]` `[--notes TEXT]` `[--priority ...]` `[--workdir PATH]` `[--status queued\|done\|failed\|split]` | Update task fields, recompute complexity, and stop running process if status leaves `running` |
| `priority` | `<id>` `<low\|medium\|high>` | Shorthand to update a task's priority |
| `delete` | `<id>` | Terminate any running process for the task and delete it |
| `clear-completed` | — | Remove all `done` and `split` tasks |
| `list` | — | Output ordered tasks and currently running jobs as JSON |
| `agents` | — | Output each agent's status (`installed`, `enabled`, `headless`, `ready`, `nearLimit`, `busyWith`, `onCooldown`) |
| `tick` | — | Run a single scheduler pass |
| `daemon` | — | Run the foreground scheduler loop |
| `ensure-daemon` | — | Start `daemon` detached in the background if not already running |
| `stop` | — | Send `SIGTERM` to the running daemon |

---

## How Scheduling & Routing Work

### 1. Complexity Scoring (`1–5`)

Every task is assigned a complexity score from `1` to `5` based on its title and notes:
- Starts at `1`.
- `+1` if total word count `> 15`; another `+1` if `> 35`.
- `+1` per matching heavy architectural/systems keyword (up to `+3`, e.g. `architecture`, `refactor`, `migrate`, `concurrency`, `security`, `oauth`, `deadlock`).
- `+1` per matching intricate-work phrase (up to `+2`, e.g. `entire codebase`, `from scratch`, `race condition`, `state machine`, `multi-file`).

### 2. Agent Scoring & Cost Tiering

Agents are scored using:
- Base `weight` from `agents.json`.
- Complexity range penalty if outside `[minComplexity, maxComplexity]`.
- `costTier` bonus:
  - Complexity `1–3`: strongly favors `free` (`+5.0`) and `cheap` (`+2.0`), penalizes `premium` (`-4.0`).
  - Complexity `4`: favors `premium` (`+3.5`) and `standard` (`+2.0`).
  - Complexity `5`: favors `premium` (`+4.5`) and `standard` (`+2.0`), slightly penalizes `free` (`-1.5`) and `cheap` (`-0.5`).
- Up to `+3.0` for matching `strengths` keywords (with built-in synonym expansion) and up to `-3.0` for matching `weaknesses`.
- Penalty (`-2.0 * maxUsagePercent`) as an agent approaches its quota, and `-1.5` for `lastAgent` on retries/handoffs to prefer fresh agents.
- **Two-pass `strictMinComplexity` gate:** High-tier agents (`codex`, `claude`, `agy`) with `strictMinComplexity: true` are skipped in the first pass for tasks below their `minComplexity`, allowing cheaper agents to claim easier tasks first; if no lower-tier agent can take the task and the high-tier agent is idle, it picks it up in the fallback pass.

### 3. Handoff, Splitting & Retries

- **Shared job protocol:** Each task runs with `prompt.md` inside `$XDG_STATE_HOME/omarchy/tasks/jobs/<id>/` and is instructed to append progress notes to `progress.md` and write a final summary to `result.md`.
- **Usage & timeout handoff:** If `max_usage_percent >= limitThreshold` (`0.85`) or runtime exceeds `timeoutSec`, the daemon sends `SIGTERM` (then `SIGKILL` after 1.5s) to the process group, records `handoff-near-limit` or `handoff-timeout`, and places the task back at the top of its priority queue.
- **Splitting:** If a top-level task writes `split.json` (`{"subtasks": [{"title": "...", "notes": "...", "priority": "low|medium|high"}]}` — up to 20 subtasks), the daemon creates child tasks (`parentId` set), marks the parent `split`, and renames `split.json` to `split.done`. Subtasks cannot split further.
- **Retries & cooldowns:** Non-zero exits retry up to `maxAttempts` (`4`). Log output matching rate/quota limit markers puts that agent on cooldown for `limitCooldownSec` (`900s`). Exhausting `maxAttempts` marks the task `failed`, which later gets top-priority retry slots (`Failed High > High > ...`) once `retryFailedCooldownSec` (`120s`) has elapsed for the previous agent.

---

## Configuration (`agents.json`)

Edit `agents.json` to adjust scheduler settings or customize agent commands, strengths, weaknesses, and complexity limits.

### Global Settings

| Key | Default | Description |
| :--- | :--- | :--- |
| `limitThreshold` | `0.85` | Usage fraction (`0.0–1.0`) at which a running agent hands off its task |
| `pollSeconds` | `1.5` | Scheduler loop interval in seconds |
| `maxAttempts` | `4` | Attempts before marking a task `failed` |
| `defaultTimeoutSec` | `1800` | Fallback per-run timeout in seconds |
| `limitCooldownSec` | `900` | Cooldown applied to an agent after a rate/quota error in logs |
| `retryFailedCooldownSec` | `120` | Delay before retrying a `failed` task on the same `lastAgent` |

### Default Agent Profiles

| ID | Name | Cost Tier | Complexity | Strict Min | Enabled | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `freebuff` | Freebuff | `free` | `1–3` | No | `true` | Runs `/usr/bin/freebuff` in an isolated `tmux` session via `freebuff_run.py` |
| `openclaw` | OpenClaw | `free` | `1–3` | No | `false` | Disabled by default until installed and onboarded |
| `opencode` | OpenCode | `free` | `1–3` | No | `true` | Runs `opencode run --auto {prompt}` |
| `pi` | Pi | `free` | `1–3` | No | `true` | Checks `PI_CODING_AGENT_DIR` / `~/.pi/agent` or API key env vars for readiness |
| `copilot` | GitHub Copilot | `cheap` | `1–4` | No | `true` | Runs `copilot --allow-all --silent -p {prompt}` |
| `codex` | Codex | `standard` | `3–5` | `true` | `true` | Runs `codex exec --full-auto {prompt}` |
| `claude` | Claude Code | `premium` | `4–5` | `true` | `true` | Runs `claude -p --dangerously-skip-permissions {prompt}` |
| `agy` | Gemini (agy) | `premium` | `4–5` | `true` | `true` | Runs `agy --print --dangerously-skip-permissions --mode auto --prompt {prompt}` |

Command templates support `{prompt}` and `{plugin_dir}` placeholders.

---

## Freebuff Headless Runner (`freebuff_run.py`)

Because `/usr/bin/freebuff` is an interactive OpenTUI application without a `--prompt` flag, `freebuff_run.py`:
1. Bypasses backgrounding wrapper scripts by preferring `/usr/bin/freebuff`.
2. Runs `~/.config/manicode/autoswitch-freebuff.py --check` if present to avoid near-limit models.
3. Avoids Freebuff's interactive project picker when `cwd` is `$HOME` or above by falling back to `TASKS_JOB_DIR` or `~/Work`.
4. Launches Freebuff inside an isolated `tmux` socket (`omarchy-fb-<task_id>-<pid>`), waits for prompt readiness, detects auth/limit prompts, sends the prompt referencing `prompt.md`, polls for `result.md` or `split.json` (nudging once if the turn finishes without writing output), and cleans up the `tmux` server on exit or signal.

---

## State Layout & Environment Variables

### State Directory

By default, runtime state is stored under `$XDG_STATE_HOME/omarchy/tasks` (`~/.local/state/omarchy/tasks`):

- `tasks.json` — Persistent task list, sequence counter, and `bootId`.
- `runtime.json` — Active daemon PID, running job metadata, cooldowns, and `lastTick`.
- `daemon.pid`, `daemon.lock`, `daemon.log`, `tasks.lock`, `runner.py` — Daemon lock/process management and exit-code wrapper.
- `jobs/<task_id>/` — Per-task artifacts: `prompt.md`, `progress.md`, `result.md`, `split.json` (`split.done` / `split.invalid` / `split.ignored`), `exit_code`, and `log.txt`.

### Environment Variables

- `TASKS_STATE_DIR` — Override the task state directory.
- `TASKS_AGENTS_FILE` — Override the path to `agents.json`.
- `TASKS_USAGE_DIR` — Override the agent usage directory (defaults to `$XDG_STATE_HOME/omarchy/agents/usage`).
- `TASKS_BOOT_ID` — Override kernel `boot_id` detection.
- `TASKS_TASK_ID`, `TASKS_JOB_DIR` — Exported to spawned agent processes (used by `freebuff_run.py` and job scripts).
- `XDG_STATE_HOME`, `XDG_CONFIG_HOME`, `PI_CODING_AGENT_DIR` — Standard XDG / agent config paths consulted for state and readiness checks.

---

## Files

- `manifest.json` — Omarchy plugin manifest (`manyeeter.tasks`).
- `Panel.qml` — Quickshell / Omarchy bar widget and interactive task panel.
- `tasksd.py` — Task store, CLI, and multi-agent scheduler daemon.
- `freebuff_run.py` — Isolated `tmux` runner for Freebuff TUI tasks.
- `agents.json` — Agent profiles, commands, strengths, weaknesses, and scheduler thresholds.
- `i18n/en.json` — English UI translations for the widget.
- `README.md` — Documentation.

---

## License

MIT
