# Tasks (`manyeeter.tasks`)

An Omarchy bar widget and Python scheduler daemon that maintains a persistent task queue for AI coding agents. Add, edit, delete, inspect, pause, and prioritize tasks from the desktop bar or the CLI, and let the daemon automatically route each task to the best-fit agent based on complexity, cost tier, domain strengths, and live usage quotas.

- **Plugin ID:** `manyeeter.tasks`
- **Version:** `1.0.0`
- **Kind:** `bar-widget` (Quickshell / Omarchy plugin, default bar section: `right`)
- **Category:** `AI`
- **License:** MIT

---

## Features

- **Desktop Bar Widget (`Panel.qml`):** Displays open task count, highlights when high-priority tasks are active, shows an inline error banner, and opens a keyboard-accessible popup panel with filter tabs (`All`, `Pending`, `Running`, `Completed`), expandable add-task details (`workdir`, `notes`, `hold`), incremental `ListModel` updates that preserve inline edit focus, a task inspector (`result.md`, `progress.md`, `log.txt`, open job folder), and queue pause/resume controls.
- **Smart Agent Routing (`tasksd.py`):** Scores enabled, installed, and ready agents using task complexity (`1–5`), cost tiers (`free`, `cheap`, `standard`, `premium`), word-boundary-matched strengths/weaknesses, and normalized quota usage (`0.0–1.0` or `0–100`).
- **Per-Workdir Concurrency Lock:** Prevents multiple agents from running concurrently in the same or overlapping (parent/child) project folders unless `allowConcurrentWorkdir: true` is configured.
- **Strict Priority Queue (No Preemption):** Running tasks are never interrupted; waiting tasks start in strict order: `Failed High > High > Failed Medium > Medium > Failed Low > Low`.
- **Quota & Timeout Handoff:** Monitors usage limits in `$XDG_STATE_HOME/omarchy/agents/usage/`. When an agent reaches `limitThreshold` (`0.85` by default) or exceeds its timeout, the daemon stops it, records `lastAgent` and `handoffs` (without consuming failure `attempts`), and re-queues the task at the top of its priority band so another agent can continue from `progress.md`.
- **Agent Approval Gate:** When the next best agent for a task is in `requireApprovalAgents` (default `["agy"]`), the daemon halts the task and shows a full-screen popup with the task details and **Allow** / **Reject** buttons. This applies to the first start and to any later handoff or retry that would switch to `agy`. **Allow** starts it once on that agent; **Reject** adds the agent to `rejectedAgents`, limits the task to `approvalFallbackAgents` (default `["opencode", "freebuff"]`), and keeps it queued so the best available fallback agent runs it. Set `requireApprovalAgents` to `[]` to disable the gate.
- **Automatic Task Splitting:** Top-level tasks that are too large for one agent can be split by the assigned agent writing `split.json`, turning subtasks into queued child tasks (subtasks cannot be split again; invalid `split.json` files are moved to `split.invalid`).
- **Result Verification & Retries:** Verifies `result.md` is non-empty on `rc == 0` when `requireResultFile` is enabled (`failed-empty-result` otherwise), retries up to `maxAttempts` (`4` by default), and applies cooldowns on rate-limit errors in the log tail (`limitCooldownSec`) and recently failed agents (`retryFailedCooldownSec`).
- **Cross-Platform Reboot Safety & Retention:** Verifies kernel `bootId` and per-PID start times before signaling processes from `runtime.json`, and supports configurable completed-task retention (`clearOnReboot`, `retainCompletedHours`, `maxCompleted`) with automatic `jobs/<id>/` cleanup.
- **Headless Freebuff Adapter (`adapters/freebuff_run.py`):** Runs `freebuff` inside an isolated `tmux` session with adaptive polling, bypassing backgrounding shell wrappers via `TASKS_FREEBUFF_BIN` or `PATH` inspection.

---

## Requirements & Installation

### Requirements

- **Omarchy / Quickshell** (optional — only required for the `Panel.qml` bar widget; `tasksd.py` works standalone)
- **Python 3** (standard library only; no external `pip` dependencies)
- **`tmux`** (required if the `freebuff` agent is enabled)
- One or more supported agent CLIs installed and authenticated on `PATH` (`freebuff`, `opencode`, `pi`, `copilot`, `codex`, `claude`, `agy`, or `openclaw`)

### Installation (Omarchy Bar Widget)

Install or symlink this directory into your Omarchy plugins folder as `manyeeter.tasks`:

```bash
mkdir -p ~/.config/omarchy/plugins
ln -s "$(pwd)" ~/.config/omarchy/plugins/manyeeter.tasks
```

Once loaded by the Omarchy bar, `Panel.qml` automatically starts `tasksd.py ensure-daemon` on startup and whenever the panel is opened (or when right-clicking the bar button).

### Standalone / Headless Usage (Without Omarchy)

`tasksd.py` has zero Omarchy runtime dependencies. To run the daemon via `systemd --user`:

```bash
mkdir -p ~/.config/systemd/user
cp contrib/tasks-daemon.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tasks-daemon.service
```

When `$XDG_STATE_HOME/omarchy/agents/usage` does not exist, agent readiness falls back to `readyCheck` rules in `agents.json`. Use `python3 tasksd.py doctor` to verify agent discovery and readiness on any machine.

---

## Bar Widget & UI Controls

- **Bar Button:**
  - Shows the task icon (`󰄲`) and the count of open (`queued` + `running` + `paused`) tasks, with a hover tooltip.
  - Activates/highlights when any open task has `high` priority.
  - **Left-click:** Toggle the task panel.
  - **Right-click:** Ensure the background daemon is running (`ensure-daemon`).
- **Header:**
  - Displays localized open/done counts (`summaryOpen` / `summaryDone`) and paused indicator.
  - **Pause / Resume (`󰏤` / `󰐊`):** Pause or resume scheduling new tasks globally.
  - **Clear completed:** Removes all `done` and `split` tasks and prunes their `jobs/<id>/` directories.
- **Filter Tabs:** `All`, `Pending` (`queued` / `paused` / `failed`), `Running`, and `Completed` (`done` / `split`).
- **Adding a Task:**
  - Type a title, choose a priority chip (`Low`, `Medium`, `High`), optionally expand **Details** (`󰍉`) to enter **Project folder**, **Notes**, or toggle **Hold (paused)** before queuing, and press `Enter` or click **Add** (`󰐕`).
  - Press `Esc` inside the title box to close the panel.
- **Task Rows:**
  - **Priority Chip:** Click (or focus and press `Enter` / `Space` / `Down`) to open the priority popup menu (`Up`/`Down` or `j`/`k`, `Enter`/`Space` to select, `Esc` to close).
  - **Retry (`󰑐`):** Reset attempts and re-queue a `failed` task.
  - **Pause (`󰏤`):** Hold a `queued` or `running` task in `paused` in the Pending tab and keep its progress files. It starts only when you press **Resume (`󰐊`)**.
  - **Stop (`󰓛`):** Stop a task, delete its `jobs/<id>/` progress folder, and move it to `stopped` in the Pending tab. It starts only when you press **Start (`󰐊`)**.
  - **Inspect (`󰈈`):** Toggle task details (`complexity`, `attempts`, `handoffs`, `workdir`, `lastAgent`, `result.md` / `progress.md` / log tail, and **Open job folder**).
  - **Edit (`󰏫`):** Opens an inline editor for **Task title**, multi-line **Notes** (`Ctrl+Enter` saves, `Esc` cancels), **Project folder**, and **Priority**.
  - **Delete (`󰆴`):** Terminates the task if running, removes it from `tasks.json`, and deletes its `jobs/<id>/` directory.

---

## CLI Reference (`tasksd.py`)

All queue operations can be driven directly from the command line:

```bash
P=~/.config/omarchy/plugins/manyeeter.tasks/tasksd.py

# Add a task (optionally paused or pinned to a specific agent)
python3 "$P" add "Fix the login bug" --priority high --workdir ~/Work/myproject --notes "Check OAuth callback"
python3 "$P" add "Plan migration" --paused --agent claude

# Edit a task (title, notes, workdir, priority, status, or pinned agent)
python3 "$P" edit t1 --priority medium --notes "Updated scope"
python3 "$P" edit t1 --status queued

# Retry, pause, stop, or resume
python3 "$P" retry t1
python3 "$P" approve t1      # allow the pending agent for this task
python3 "$P" reject t1       # reject the pending agent and use opencode/freebuff
python3 "$P" pause t1        # pause a single task (keeps progress)
python3 "$P" resume t1       # resume a paused task
python3 "$P" stop t1         # stop a task and delete its progress
python3 "$P" start t1        # start a stopped task
python3 "$P" pause           # pause entire scheduler queue
python3 "$P" resume          # resume entire scheduler queue

# Inspect tasks, outputs, logs, and environment health
python3 "$P" list
python3 "$P" show t1
python3 "$P" logs t1 --lines 100
python3 "$P" agents
python3 "$P" doctor

# Delete or clear completed tasks
python3 "$P" delete t1
python3 "$P" clear-completed

# Daemon control & manual scheduler tick
python3 "$P" ensure-daemon
python3 "$P" daemon
python3 "$P" tick
python3 "$P" stop
```

### Supported Commands

| Command | Arguments / Flags | Description |
| :--- | :--- | :--- |
| `add` | `<title>` `[--notes TEXT]` `[--priority low\|medium\|high]` `[--workdir PATH]` `[--paused]` `[--agent ID]` `[--model MODEL]` `[--allow-bus]` | Add a queued (or paused) task and wake the daemon |
| `edit` | `<id>` `[--title TEXT]` `[--notes TEXT]` `[--priority ...]` `[--workdir PATH]` `[--status queued\|paused\|stopped\|done\|failed\|split]` `[--agent ID]` `[--model MODEL]` | Update task fields, recompute complexity, and stop running process if status leaves `running` |
| `priority` | `<id>` `<low\|medium\|high>` | Shorthand to update a task's priority |
| `retry` | `<id>` | Reset `attempts` and re-queue a failed or completed task |
| `approve` | `<id>` | Allow the agent named in the task's pending approval request |
| `reject` | `<id>` | Reject the pending agent, keep the task queued, and limit it to `approvalFallbackAgents` |
| `pause` | `[id]` | Pause a single task (`id`) or pause the global scheduler queue |
| `resume` | `[id]` | Resume a paused task (`id`) or resume the global scheduler queue |
| `stop` | `[id]` | Stop a task, delete its `jobs/<id>/` progress, and mark it `stopped` (no `id` stops the daemon) |
| `start` | `<id>` | Queue a stopped task so the daemon starts it |
| `show` | `<id>` | Print full task JSON along with `progress.md`, `result.md`, `logTail`, and error history |
| `logs` | `<id>` `[--lines N]` | Print the last `N` lines (default `80`) of `jobs/<id>/log.txt` |
| `delete` | `<id>` | Terminate any running process, delete the task, and remove `jobs/<id>/` |
| `clear-completed` | — | Remove all `done` and `split` tasks and clean up their `jobs/<id>/` directories |
| `list` | — | Output ordered tasks, running jobs, and global `paused` flag as JSON |
| `agents` | — | Output each agent's status (`installed`, `enabled`, `headless`, `ready`, `nearLimit`, `busyWith`, `onCooldown`) |
| `doctor` | `[--json]` | Inspect OS/boot detection, `tmux`, paths, daemon status, and each agent's binary/`readyCheck` status |
| `stats` | `[--days N]` `[--json]` | Summarize task runs, success rate, avg duration, handoffs, and failures by agent/model from `metrics.jsonl` |
| `tick` | — | Run a single scheduler pass |
| `daemon` | — | Run the foreground scheduler loop (`SIGUSR1` wakes immediately; adaptive active/idle polling) |
| `ensure-daemon` | — | Start `daemon` detached in the background if `daemon.lock` is not held |
| `stop` | `[id]` | Without `id`, send `SIGTERM` to the running daemon; with `id`, stop that task and delete its progress |

---

## Agent Bus & Parallel Sessions (`agentbus.py`)

Agents can talk to each other and open several sessions with different agents/models while working on a task. First-run task prompts include a concise reminder of these commands (resume prompts omit it unless `allowBus` or `includeBusInstructions: "always"` is set).

- **Ask another agent (synchronous)**: runs a one-shot headless session with the chosen agent/model and prints its output, so the calling agent can read the reply.
  ```bash
  python3 agentbus.py ask --agent opencode --model opencode/big-pickle --max-output-chars 8000 --prompt "Review this plan"
  python3 agentbus.py ask --agent agy --model gemini-4-hydrogen-high --prompt-file question.md
  ```
- **Start several sessions in parallel (async)**:
  ```bash
  python3 agentbus.py session start --agent opencode --model opencode/deepseek-v4.1-flash-free --prompt "..."
  python3 agentbus.py session start --agent agy --model gemini-4-hydrogen-high --prompt "..."
  python3 agentbus.py session list
  python3 agentbus.py session wait <id>
  python3 agentbus.py session output <id> --lines 40
  python3 agentbus.py session kill <id>
  python3 agentbus.py session clean --max-age-hours 24 --keep 50
  ```
  Each session runs in its own process group with its own output log and timeout, and does not touch the task queue or `jobs/` folders. Freebuff sessions use the tmux adapter; its CLI picks its own model, so `--model` is ignored for Freebuff. Concurrent sessions are capped at `maxConcurrentSessions` (default `2`) and prompts at `maxAskBytes` (default `32768`) unless `--force` is passed.
- **Mailboxes**:
  ```bash
  python3 agentbus.py send opencode agy "check the parser change in src/foo.py"
  python3 agentbus.py send opencode '*' "tests pass on my branch"   # broadcast
  python3 agentbus.py inbox agy            # unread messages; marks them read
  python3 agentbus.py inbox agy --peek     # show without marking read
  ```
- **List agents and models**: `python3 agentbus.py agents`

Options shared by `ask`/`run`/`session start`: `--agent ID`, `--model M`, `--complexity N`, `--prompt TEXT` or `--prompt-file PATH` (or stdin), `--cwd DIR`, `--timeout SEC`, `--force` (and `--max-output-chars N` for `ask`/`run`).

---

## Configuration (`agents.json` & User Overrides)

Base defaults live in `agents.json` inside the plugin directory. **Do not edit plugin files directly** if you track updates via git or a package manager; instead, create a user override file at:

```text
$XDG_CONFIG_HOME/omarchy/tasks/agents.json   (default: ~/.config/omarchy/tasks/agents.json)
```

Top-level keys in your user file override the base defaults, and entries in `"agents"` are **merged by `"id"`**, so you can disable an agent or tweak its settings in just a few lines:

```json
{
  "notifications": true,
  "retainCompletedHours": 48,
  "agents": [
    { "id": "claude", "enabled": false },
    { "id": "pi", "weight": 2.0 }
  ]
}
```

### Global Settings

| Key | Default | Description |
| :--- | :--- | :--- |
| `limitThreshold` | `0.85` | Usage fraction (`0.0–1.0`) at which a running agent hands off its task |
| `pollSeconds` | `1.5` | Scheduler loop interval in seconds while work is active |
| `idlePollSeconds` | `5.0` | Scheduler loop interval when the queue is idle (CLI mutations wake immediately via `SIGUSR1`) |
| `maxAttempts` | `4` | Execution failure attempts before marking a task `failed` (handoffs do not count) |
| `defaultTimeoutSec` | `1800` | Fallback per-run timeout in seconds |
| `limitCooldownSec` | `900` | Cooldown applied to an agent after a rate/quota error in logs |
| `authCooldownSec` | `3600` | Cooldown applied to an agent after `auth` or `missing_binary` failures |
| `retryFailedCooldownSec` | `120` | Delay before retrying a `failed` task on the same `lastAgent` |
| `retryBackoffBaseSec` | `10` | Base exponential backoff delay (`nextEligibleAt`) for repeated `unknown` failures |
| `retryBackoffMaxSec` | `300` | Maximum per-task retry backoff delay in seconds |
| `requireResultFile` | `true` | Require non-empty `result.md` on `rc == 0` (also configurable per agent) |
| `autoSummarizeResult` | `false` | When `rc == 0` and `result.md` is missing/empty, auto-summarize from `progress.md` tail (also per agent) |
| `promptMode` | `"auto"` | Prompt verbosity: `"auto"` (lean on resume/retry), `"full"`, or `"lean"` |
| `includeBusInstructions` | `"first-run"` | Include teamwork/bus commands: `"first-run"`, `"always"`, or `"never"` (overridden by task `allowBus`) |
| `maxConcurrentSessions` | `2` | Max simultaneous `agentbus.py` sessions (override with `--force` or `AGENTBUS_MAX_CONCURRENT_SESSIONS`) |
| `maxSessionSeconds` | `900` | Hard timeout cap for `agentbus.py` sessions (`AGENTBUS_MAX_SESSION_SECONDS`) |
| `maxAskBytes` | `32768` | Maximum prompt size in bytes for `agentbus.py` (`AGENTBUS_MAX_ASK_BYTES`) |
| `defaultAskTimeoutSec` | `180` | Default timeout for synchronous `agentbus.py ask` calls (`AGENTBUS_ASK_TIMEOUT_SEC`) |
| `maxAskOutputChars` | `16000` | Default stdout character cap for `agentbus.py ask` (`AGENTBUS_MAX_OUTPUT_CHARS`) |
| `allowConcurrentWorkdir` | `false` | Allow multiple agents to run concurrently in the same or overlapping project folders. Tasks with no `workdir` set are treated as general jobs and never block other agents. |
| `clearOnReboot` | `true` | Clear `done`/`split` tasks on system reboot |
| `retainCompletedHours` | `0` | Automatically prune completed tasks older than N hours (`0` = disabled) |
| `maxCompleted` | `0` | Keep at most N completed tasks (`0` = unlimited) |
| `notifications` | `false` | Send desktop notifications on `done`, `failed`, or `split` via `omarchy-notification-send` or `notify-send` |

### Command Placeholders & `readyCheck`

Command templates support single-pass substitution for:
- `{prompt}` — Full generated prompt text
- `{prompt_file}` — Path to `jobs/<id>/prompt.md` (avoids `ARG_MAX` limits)
- `{job_dir}` — Path to `jobs/<id>/`
- `{plugin_dir}` — Path to this plugin directory
- `{model}` — Task/agent model override (when configured)

Agent profiles may also set:
- `defaultModel` — Model used when a task does not set `--model`.
- `models` — List of model ids the agent CLI accepts (shown by `agentbus.py agents`).
- `modelsByComplexity` — Optional rules selecting a model by task complexity (`1–5`) when `--model` is omitted, e.g. `[{"min": 1, "max": 2, "model": "opencode/deepseek-v4.1-flash-free"}, {"min": 3, "max": 4, "model": "opencode/big-pickle"}]` or `{"1-2": "...", "3-4": "..."}`. Recommended tiering: fast/free models for complexity `1–2`, `opencode/big-pickle` for `3–4`, `gemini-4-hydrogen-high` for `agy` `4`, and `gemini-4-hydrogen-xhigh` reserved for `5`.
- `modelArgs` — Extra argv tokens inserted before the prompt when a model is set, e.g. `["--model", "{model}"]`.

Agent profiles may also define a declarative `readyCheck` object:
- `commandsAll`: Required binaries on `PATH` (e.g. `["tmux"]`).
- `envAny`: Environment variables where any non-empty value marks the agent ready.
- `filesAny`: Config/credential files (supports `~`, `$XDG_CONFIG_HOME`, `$PI_CODING_AGENT_DIR`) where any non-empty file/JSON marks the agent ready.
- `cmd`: Optional probe command `[...]` returning `0` when ready.
- `usageId` / `usageIds`: Usage JSON IDs in `$XDG_STATE_HOME/omarchy/agents/usage/` (authoritative when present).

---

## State Layout & Environment Variables

### State Directory

By default, runtime state is stored under `$XDG_STATE_HOME/omarchy/tasks` (`~/.local/state/omarchy/tasks`):

- `tasks.json` — Persistent task list, sequence counter, and `bootId`.
- `runtime.json` — Active daemon PID, `bootId`, `paused` flag, running job metadata (`startTime`, `workdir`, `model`), cooldowns, near-limit/unhealthy caches, and `lastTick`.
- `metrics.jsonl` — Append-only structured run events (`task_started`, `task_completed`, `task_retry`, `task_failed`, `task_handoff`, `task_split`) consumed by `tasksd.py stats`.
- `daemon.pid`, `daemon.lock`, `daemon.log` (`daemon.log.1`), `tasks.lock`, `runner.py` — Daemon lock/process management, log rotation (>2 MB), and exit-code wrapper.
- `jobs/<task_id>/` — Per-task artifacts: `prompt.md`, `progress.md`, `result.md`, `split.json` (`split.done` / `split.invalid` / `split.ignored`), `exit_code`, and `log.txt`.
- `bus/<agent>.jsonl`, `bus/public.jsonl`, `bus/<agent>.cursor` — Agent-to-agent mailbox messages and read cursors.
- `sessions/<id>/` — Ad-hoc agent sessions from `agentbus.py`: `meta.json`, `prompt.txt`, `output.log`, `exit_code`.

### Environment Variables

- `TASKS_STATE_DIR` — Override the task state directory.
- `TASKS_AGENTS_FILE` — Override `agents.json` directly (skips layered merging when set).
- `TASKS_USAGE_DIR` — Override the agent usage directory (defaults to `$XDG_STATE_HOME/omarchy/agents/usage`).
- `TASKS_BOOT_ID` — Override kernel `boot_id` detection.
- `TASKS_FREEBUFF_BIN` — Override the `freebuff` executable path used by `adapters/freebuff_run.py`.
- `TASKS_FREEBUFF_PRE_HOOK` — Optional pre-launch check script/command run by `adapters/freebuff_run.py`.
- `TASKS_NO_NOTIFY` — Disable desktop notifications even if `notifications: true` is configured.
- `TASKS_TASK_ID`, `TASKS_JOB_DIR` — Exported to spawned agent processes.

---

## Running Tests & Validation

Run the Python standard-library unit test suite:

```bash
python3 -m unittest discover -s tests -v
```

Validate the Omarchy plugin manifest and QML widget:

```bash
omarchy plugin validate .
omarchy agent look plugin .
```

---

## Files

- `manifest.json` — Omarchy plugin manifest (`manyeeter.tasks`).
- `Panel.qml` — Quickshell / Omarchy bar widget and interactive task panel.
- `tasksd.py` — Task store, CLI, and multi-agent scheduler daemon.
- `adapters/freebuff_run.py` — Isolated `tmux` runner for Freebuff TUI tasks (`freebuff_run.py` forwards here for compatibility).
- `agentbus.py` — Agent-to-agent mailbox and multi-session runner (see below).
- `agents.json` — Base agent profiles, commands, `readyCheck` rules, and scheduler thresholds.
- `i18n/en.json` — English UI translations for the widget.
- `contrib/tasks-daemon.service` — Example `systemd --user` service unit for standalone daemon operation.
- `tests/` — `unittest` suite covering scheduler, safety, config, and adapter logic.
- `README.md` — Documentation.

---

## License

MIT
