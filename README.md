# Tasks (manyeeter.tasks)

An Omarchy bar widget with a task queue for AI agents.

## Use

- Click the bar icon to open the list. Add a task, pick Low / Medium / High, press Enter.
- Click a task's priority dropdown to pick Low, Medium or High.
- Click the pencil to edit the title, notes, project folder or priority.
- Click the bin to delete a task.
- Click **Clear completed** in the header to remove completed (`done` and `split`) tasks; completed tasks are also cleared automatically after each system restart.
- The same actions work from the command line:

```bash
P=~/.config/omarchy/plugins/manyeeter.tasks/tasksd.py
python3 $P add "Fix the login bug" --priority high --workdir ~/Work/myproject
python3 $P edit t1 --priority medium
python3 $P priority t1 low
python3 $P delete t1
python3 $P clear-completed
python3 $P list
python3 $P agents
```

State is in `~/.local/state/omarchy/tasks/` (`tasks.json`, `runtime.json`,
`jobs/<task>/` with prompt, progress, log and result).

## How work is assigned

The widget starts `tasksd.py daemon` when it loads. The daemon reads
`agents.json` (edit it to change agents, their commands, strengths and
weaknesses) and the existing usage data in
`~/.local/state/omarchy/agents/usage/`.

- **Best fit & cost tiering**: each task gets a complexity from 1 to 5 (word count, heavy architectural terms, and intricate-coding indicators). Agents have a `costTier` (`free`, `cheap`, `standard`, `premium`) and optional `strictMinComplexity` gate:
  - Less demanding tasks (complexity 1–3) strongly prefer free/cheaper agents (`opencode`, `pi`, `copilot`, plus `freebuff`/`openclaw` when headless-capable and enabled).
  - High-power agents (`codex`, `claude`, `agy`) enforce `strictMinComplexity` while matching cheaper agents or complex tasks exist, and fall back to picking up remaining pending easier tasks whenever they are idle.
- **Pending queue & strict priority**: when no agent is free, all new tasks
  stay in the pending (`queued`) state without preempting running work. When an
  agent becomes free, waiting tasks only start if no higher-priority task is
  present, following `Failed High > High > Failed medium > medium > Failed low > low`.
- **Handoff at the limit**: the daemon reads each agent's usage limits. When
  a limit reaches 85% (or the agent runs over its timeout), the daemon stops
  the agent and puts the task back in the queue. The next best agent takes
  it and reads `progress.md` left by the first agent.
- **Splitting large tasks**: the agent prompt tells an agent to write
  `split.json` with subtasks when the task is too large. The daemon turns
  those subtasks into new queued tasks (a subtask is not split again) and
  stops the original task.
- A failed run retries up to `maxAttempts` times, then the task is marked
  failed with its log in `jobs/<task>/log.txt`. Failed tasks are retried with
  a fresh set of `maxAttempts` ahead of new tasks of the same priority
  (`Failed High > High > Failed medium > medium > Failed low > low`).

## Files

- `Panel.qml` – bar widget and task list/editor.
- `tasksd.py` – task store, CLI and scheduler daemon.
- `freebuff_run.py` – isolated `tmux` runner for Freebuff TUI tasks.
- `agents.json` – agent commands, strengths, weaknesses and complexity range.
- `i18n/en.json` – widget strings.
