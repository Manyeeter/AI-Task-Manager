import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import tasksd  # noqa: E402


class TasksdPhase1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.usage = self.root / "usage"
        self.agents_cfg = self.root / "agents.json"
        self.state.mkdir()
        self.usage.mkdir()
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "TASKS_STATE_DIR": str(self.state),
                "TASKS_USAGE_DIR": str(self.usage),
                "TASKS_AGENTS_FILE": str(self.agents_cfg),
                "TASKS_BOOT_ID": "boot-1",
            },
            clear=False,
        )
        self.env_patch.start()
        self.agents_cfg.write_text(json.dumps({
            "limitThreshold": 0.85,
            "maxAttempts": 4,
            "agents": [
                {
                    "id": "echoagent",
                    "name": "Echo",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "print('ok')"],
                    "enabled": True,
                    "headless": True,
                    "costTier": "free",
                    "strengths": ["frontend", "docs"],
                    "weaknesses": [],
                    "minComplexity": 1,
                    "maxComplexity": 5,
                    "weight": 1.0,
                }
            ],
        }))

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_tag_matches_word_boundaries(self):
        self.assertFalse(tasksd.tag_matches("frontend", "require prefix explanation"))
        self.assertFalse(tasksd.tag_matches("docs", "docker container"))
        self.assertFalse(tasksd.tag_matches("testing", "prefixing string"))
        self.assertTrue(tasksd.tag_matches("frontend", "build ui layout"))
        self.assertTrue(tasksd.tag_matches("docs", "update readme doc"))

    def test_limit_error_in_log_reads_tail_past_64kb(self):
        log_path = self.root / "log.txt"
        padding = b"a" * (90 * 1024)
        log_path.write_bytes(padding + b"\nError: rate limit exceeded\n")
        self.assertTrue(tasksd.limit_error_in_log(log_path, 0))
        self.assertFalse(tasksd.limit_error_in_log(log_path, len(padding) + 50))

    def test_read_split_renames_invalid_structure_to_split_invalid(self):
        job = self.state / "jobs" / "t1"
        job.mkdir(parents=True)
        for payload in (
            '{"subtasks": []}',
            '{"subtasks": "nope"}',
            '{"subtasks": [{"title": "  "}]}',
            '{not valid json',
        ):
            split_path = job / "split.json"
            invalid_path = job / "split.invalid"
            if invalid_path.exists():
                invalid_path.unlink()
            split_path.write_text(payload)
            self.assertIsNone(tasksd.read_split(job))
            self.assertFalse(split_path.exists())
            self.assertTrue(invalid_path.exists())

    def test_prompt_placeholder_no_resubstitution_and_file_placeholders(self):
        workdir = self.root / "proj"
        workdir.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib, sys; "
                            "print(sys.argv[1]); "
                            "pathlib.Path(sys.argv[2], 'result.md').write_text('done\\n')"
                        ),
                        "{prompt}",
                        "{job_dir}",
                        "{prompt_file}",
                        "{plugin_dir}",
                    ],
                    "enabled": True,
                    "headless": True,
                }
            ]
        }))
        store = tasksd.load_store()
        task = tasksd.new_task(store, "Literal {plugin_dir} and {job_dir}", workdir=str(workdir))
        rt = {"pid": 1, "running": {}, "lastTick": 0, "cooldowns": {}}
        procs = {}
        tasksd.start_task(store, task, "echoagent", tasksd.load_agents(), rt, procs)
        proc = procs["t1"]
        proc.wait(timeout=5)
        log_text = (self.state / "jobs" / "t1" / "log.txt").read_text()
        self.assertIn("Literal {plugin_dir} and {job_dir}", log_text)
        self.assertNotIn(f"Literal {tasksd.PLUGIN_DIR}", log_text)
        self.assertTrue(rt["running"]["t1"]["startTime"])

    def test_handoffs_do_not_consume_failure_attempts(self):
        store = tasksd.load_store()
        task = tasksd.new_task(store, "Long task")
        rt = {"pid": 1, "running": {}, "lastTick": 0, "cooldowns": {}}
        procs = {}
        for _ in range(5):
            task["attempts"] = int(task.get("attempts", 0)) + 1
            rt["running"][task["id"]] = {"agent": "echoagent", "pid": 0, "pgid": 0}
            tasksd.requeue(store, task, "echoagent", "handoff-near-limit", rt, procs)
        self.assertEqual(task["attempts"], 0)
        self.assertEqual(task["handoffs"], 5)
        self.assertEqual(task["status"], "queued")

    def test_reboot_requeues_without_signaling_recycled_pid(self):
        # Spawn a benign sleeper to represent an unrelated process owning a recycled PID.
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            store = tasksd.load_store()
            store["bootId"] = "boot-old"
            task = tasksd.new_task(store, "Interrupted work")
            task["status"] = "running"
            task["assignee"] = "echoagent"
            tasksd.save_store(store)
            tasksd.save_runtime({
                "pid": 999999,
                "bootId": "boot-old",
                "running": {
                    "t1": {
                        "agent": "echoagent",
                        "pid": sleeper.pid,
                        "pgid": sleeper.pid,
                        "startTime": "different-start-time",
                        "startedAt": 1.0,
                    }
                },
                "cooldowns": {},
            })
            cfg = json.loads(self.agents_cfg.read_text())
            cfg["agents"][0]["enabled"] = False
            self.agents_cfg.write_text(json.dumps(cfg))
            with mock.patch.dict(os.environ, {"TASKS_BOOT_ID": "boot-new"}):
                changed = tasksd.tick({})
            self.assertTrue(changed)
            self.assertIsNone(sleeper.poll())  # Unrelated process was NOT killed.
            reloaded = tasksd.load_store()
            self.assertEqual(reloaded["tasks"][0]["status"], "queued")
            self.assertEqual(reloaded["tasks"][0]["history"][-1]["reason"], "reboot")
            rt = tasksd.load_runtime()
            self.assertEqual(rt["bootId"], "boot-new")
            self.assertEqual(rt["running"], {})
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

    def test_pid_alive_checks_start_time(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            real_start = tasksd.proc_start_time(sleeper.pid)
            self.assertTrue(real_start)
            self.assertTrue(tasksd.pid_alive(sleeper.pid, real_start))
            self.assertFalse(tasksd.pid_alive(sleeper.pid, "9999999999"))
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

    def test_empty_result_on_zero_exit_records_failed_empty_result(self):
        workdir = self.root / "proj"
        workdir.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "maxAttempts": 1,
            "requireResultFile": True,
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "print('did nothing')"],
                    "enabled": True,
                    "headless": True,
                }
            ],
        }))
        store = tasksd.load_store()
        task = tasksd.new_task(store, "Needs result", workdir=str(workdir))
        tasksd.save_store(store)
        procs = {}
        tasksd.tick(procs)
        procs["t1"].wait(timeout=5)
        tasksd.tick(procs)
        after = tasksd.load_store()["tasks"][0]
        self.assertEqual(after["status"], "failed")
        self.assertEqual(after["history"][-1]["event"], "failed-empty-result")

    def test_ensure_daemon_respects_daemon_lock(self):
        lock_path = self.state / "daemon.lock"
        with open(lock_path, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(tasksd.daemon_lock_held())
            self.assertFalse(tasksd.ensure_daemon())
            fcntl.flock(lf, fcntl.LOCK_UN)
        self.assertFalse(tasksd.daemon_lock_held())


class TasksdPhase2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.usage = self.root / "usage"
        self.xdg_cfg = self.root / "xdg_config"
        self.agents_cfg = self.root / "agents.json"
        self.state.mkdir()
        self.usage.mkdir()
        self.xdg_cfg.mkdir()
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "TASKS_STATE_DIR": str(self.state),
                "TASKS_USAGE_DIR": str(self.usage),
                "TASKS_AGENTS_FILE": str(self.agents_cfg),
                "XDG_CONFIG_HOME": str(self.xdg_cfg),
                "TASKS_BOOT_ID": "boot-1",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_workdir_collision_and_parent_child_exclusion(self):
        proj = self.root / "repo"
        sub = proj / "subdir"
        other = self.root / "other"
        sub.mkdir(parents=True)
        other.mkdir()
        cfg = {
            "limitThreshold": 0.85,
            "allowConcurrentWorkdir": False,
            "agents": [
                {"id": "a1", "binary": sys.executable, "enabled": True, "headless": True},
                {"id": "a2", "binary": sys.executable, "enabled": True, "headless": True},
            ],
        }
        store = tasksd.load_store()
        t1 = tasksd.new_task(store, "Task 1", workdir=str(proj))
        t2 = tasksd.new_task(store, "Task 2", workdir=str(sub))
        t3 = tasksd.new_task(store, "Task 3", workdir=str(other))
        t1["status"] = "running"
        rt = {"running": {"t1": {"agent": "a1", "workdir": str(proj.resolve())}}, "cooldowns": {}}
        self.assertIsNone(tasksd.choose_agent(store, t2, cfg, {}, rt))
        self.assertEqual(tasksd.choose_agent(store, t3, cfg, {}, rt), "a2")

        cfg["allowConcurrentWorkdir"] = True
        self.assertEqual(tasksd.choose_agent(store, t2, cfg, {}, rt), "a2")

    def test_tasks_without_workdir_do_not_block_free_agents(self):
        cfg = {
            "limitThreshold": 0.85,
            "allowConcurrentWorkdir": False,
            "agents": [
                {"id": "a1", "binary": sys.executable, "enabled": True, "headless": True},
                {"id": "a2", "binary": sys.executable, "enabled": True, "headless": True},
            ],
        }
        store = tasksd.load_store()
        t1 = tasksd.new_task(store, "Running machine task")
        t2 = tasksd.new_task(store, "Queued machine task")
        t1["status"] = "running"
        rt = {"running": {"t1": {"agent": "a1", "workdir": str(Path.home().resolve())}}, "cooldowns": {}}
        self.assertEqual(tasksd.choose_agent(store, t2, cfg, {}, rt), "a2")

        # An explicit project folder still waits for a running task in the same folder.
        t3 = tasksd.new_task(store, "Project task", workdir=str(self.root))
        t4 = tasksd.new_task(store, "Second project task", workdir=str(self.root))
        t3["status"] = "running"
        rt = {"running": {"t3": {"agent": "a1", "workdir": str(self.root.resolve())}}, "cooldowns": {}}
        self.assertIsNone(tasksd.choose_agent(store, t4, cfg, {}, rt))

    def test_layered_config_merge_from_xdg_config_home(self):
        user_cfg_path = self.xdg_cfg / "omarchy" / "tasks" / "agents.json"
        user_cfg_path.parent.mkdir(parents=True)
        user_cfg_path.write_text(json.dumps({
            "pollSeconds": 3.0,
            "agents": [
                {"id": "claude", "enabled": False},
                {"id": "pi", "weight": 2.5},
                {"id": "custom", "binary": sys.executable, "command": [sys.executable, "-c", "pass"]},
            ],
        }))
        with mock.patch.dict(os.environ, {"TASKS_AGENTS_FILE": ""}):
            cfg = tasksd.load_agents()
        self.assertEqual(cfg["pollSeconds"], 3.0)
        by_id = {p["id"]: p for p in cfg["agents"]}
        self.assertFalse(by_id["claude"]["enabled"])
        self.assertEqual(by_id["claude"]["costTier"], "premium")
        self.assertEqual(by_id["pi"]["weight"], 2.5)
        self.assertIn("custom", by_id)

    def test_ready_check_evaluation_and_usage_override(self):
        cred = self.xdg_cfg / "auth.json"
        profile = {
            "id": "myagent",
            "binary": sys.executable,
            "enabled": True,
            "headless": True,
            "readyCheck": {
                "envAny": ["TEST_AGENT_KEY"],
                "filesAny": [str(cred)],
            },
        }
        with mock.patch.dict(os.environ, {"TEST_AGENT_KEY": ""}):
            self.assertFalse(tasksd.agent_status(profile, {}, 0.85)["ready"])
            # Empty JSON dict should not count as configured.
            cred.write_text("{}")
            self.assertFalse(tasksd.agent_status(profile, {}, 0.85)["ready"])
            # Populated JSON file marks agent ready.
            cred.write_text('{"token": "abc"}')
            self.assertTrue(tasksd.agent_status(profile, {}, 0.85)["ready"])
            # Usage file ready=false overrides local files authoritatively.
            self.assertFalse(tasksd.agent_status(profile, {"myagent": {"ready": False}}, 0.85)["ready"])
        with mock.patch.dict(os.environ, {"TEST_AGENT_KEY": "secret"}):
            cred.unlink()
            self.assertTrue(tasksd.agent_status(profile, {}, 0.85)["ready"])

    def test_max_usage_percent_normalizes_0_to_1_and_0_to_100(self):
        self.assertAlmostEqual(tasksd.max_usage_percent({"limits": [{"percent": 0.42}]}), 0.42)
        self.assertAlmostEqual(tasksd.max_usage_percent({"limits": [{"percent": 85}]}), 0.85)
        self.assertAlmostEqual(tasksd.max_usage_percent({"limits": [{"percent": 150}]}), 1.0)
        self.assertAlmostEqual(tasksd.max_usage_percent({"limits": [{"percent": -5}]}), 0.0)


class TasksdPhase3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.usage = self.root / "usage"
        self.agents_cfg = self.root / "agents.json"
        self.state.mkdir()
        self.usage.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "print('ok')"],
                    "enabled": True,
                    "headless": True,
                }
            ]
        }))
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "TASKS_STATE_DIR": str(self.state),
                "TASKS_USAGE_DIR": str(self.usage),
                "TASKS_AGENTS_FILE": str(self.agents_cfg),
                "TASKS_BOOT_ID": "boot-1",
                "TASKS_NO_NOTIFY": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        tasksd._AGENTS_CACHE["sig"] = None
        tasksd._AGENTS_CACHE["cfg"] = None

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_idle_tick_performs_zero_disk_writes(self):
        # First tick initializes bootId / runtime.json.
        tasksd.tick({}, daemon_pid=12345)
        rt_path = self.state / "runtime.json"
        tasks_path = self.state / "tasks.json"
        self.assertTrue(rt_path.exists())
        rt_stat_1 = rt_path.stat()
        tasks_existed = tasks_path.exists()
        with mock.patch.object(tasksd, "load_usage", side_effect=AssertionError("should not scan usage when idle")):
            changed = tasksd.tick({}, daemon_pid=12345)
        self.assertFalse(changed)
        rt_stat_2 = rt_path.stat()
        self.assertEqual((rt_stat_1.st_ino, rt_stat_1.st_mtime_ns), (rt_stat_2.st_ino, rt_stat_2.st_mtime_ns))
        self.assertEqual(tasks_path.exists(), tasks_existed)

    def test_cleanup_job_dir_on_delete_and_clear_completed(self):
        store = tasksd.load_store()
        t1 = tasksd.new_task(store, "One")
        t2 = tasksd.new_task(store, "Two")
        t2["status"] = "done"
        tasksd.save_store(store)
        (self.state / "jobs" / t1["id"]).mkdir(parents=True)
        (self.state / "jobs" / t1["id"] / "log.txt").write_text("hi\n")
        (self.state / "jobs" / t2["id"]).mkdir(parents=True)
        (self.state / "jobs" / t2["id"] / "result.md").write_text("done\n")

        tasksd.cmd_delete(type("Args", (), {"id": t1["id"]})())
        self.assertFalse((self.state / "jobs" / t1["id"]).exists())
        tasksd.cmd_clear_completed(type("Args", (), {})())
        self.assertFalse((self.state / "jobs" / t2["id"]).exists())

    def test_pause_resume_retry_show_logs_doctor(self):
        store = tasksd.load_store()
        t = tasksd.new_task(store, "Broken task")
        t["status"] = "failed"
        t["attempts"] = 4
        t["failedAt"] = 100.0
        tasksd.save_store(store)
        job = self.state / "jobs" / t["id"]
        job.mkdir(parents=True)
        (job / "log.txt").write_text("line1\nline2\nline3\n")
        (job / "result.md").write_text("partial\n")

        # Global pause prevents starting queued tasks.
        tasksd.cmd_pause(type("Args", (), {"id": None})())
        self.assertTrue(tasksd.load_runtime()["paused"])
        tasksd.cmd_retry(type("Args", (), {"id": t["id"]})())
        reloaded = tasksd.load_store()["tasks"][0]
        self.assertEqual(reloaded["status"], "queued")
        self.assertEqual(reloaded["attempts"], 0)
        tasksd.tick({})
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "queued")  # still paused

        # Per-task pause/resume works too.
        tasksd.cmd_pause(type("Args", (), {"id": t["id"]})())
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "paused")
        tasksd.cmd_resume(type("Args", (), {"id": t["id"]})())
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "queued")

        # Resume global queue.
        tasksd.cmd_resume(type("Args", (), {"id": None})())
        self.assertFalse(tasksd.load_runtime()["paused"])

        # CLI show / logs / doctor return 0 and emit valid output.
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(tasksd.cmd_show(type("Args", (), {"id": t["id"]})()), 0)
        shown = json.loads(buf.getvalue())
        self.assertEqual(shown["result"], "partial")
        self.assertIn("line3", shown["logTail"])

        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(tasksd.cmd_logs(type("Args", (), {"id": t["id"], "lines": 2})()), 0)
        self.assertEqual(buf.getvalue().splitlines(), ["line2", "line3"])

        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(tasksd.cmd_doctor(type("Args", (), {"json": True})()), 0)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["agents"][0]["id"], "echoagent")

    def test_pause_keeps_progress_stop_deletes_it_and_start_requeues(self):
        store = tasksd.load_store()
        t = tasksd.new_task(store, "Work in progress")
        t["attempts"] = 2
        t["handoffs"] = 1
        t["lastAgent"] = "echoagent"
        tasksd.save_store(store)
        job = self.state / "jobs" / t["id"]
        job.mkdir(parents=True)
        (job / "progress.md").write_text("step 1\n")
        (job / "result.md").write_text("partial\n")
        (job / "log.txt").write_text("line\n")

        # Pause keeps progress and does not get scheduled by a tick.
        tasksd.cmd_pause(type("Args", (), {"id": t["id"]})())
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "paused")
        self.assertTrue((job / "progress.md").is_file())
        tasksd.tick({})
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "paused")

        # Resume queues the paused task again.
        tasksd.cmd_resume(type("Args", (), {"id": t["id"]})())
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "queued")

        # Stop deletes the job folder and resets progress counters.
        tasksd.cmd_stop(type("Args", (), {"id": t["id"]})())
        stopped = tasksd.load_store()["tasks"][0]
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["attempts"], 0)
        self.assertEqual(stopped["handoffs"], 0)
        self.assertNotIn("lastAgent", stopped)
        self.assertFalse(job.exists())
        tasksd.tick({})
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "stopped")

        # Start queues the stopped task.
        tasksd.cmd_start(type("Args", (), {"id": t["id"]})())
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "queued")

    def test_daemon_log_rotation_and_retention_pruning(self):
        log_path = self.state / "daemon.log"
        log_path.write_bytes(b"x" * 100)
        tasksd.rotate_daemon_log(max_bytes=50)
        self.assertFalse(log_path.exists())
        self.assertTrue((self.state / "daemon.log.1").exists())

        store = tasksd.load_store()
        for i in range(4):
            t = tasksd.new_task(store, f"Done {i}")
            t["status"] = "done"
            t["updatedAt"] = f"2026-01-0{i+1}T00:00:00+00:00"
            (self.state / "jobs" / t["id"]).mkdir(parents=True)
        removed = tasksd.prune_completed_tasks(store, {"maxCompleted": 2})
        self.assertEqual(removed, ["t1", "t2"])
        self.assertEqual([t["id"] for t in store["tasks"]], ["t3", "t4"])
        self.assertFalse((self.state / "jobs" / "t1").exists())

    def test_blocked_high_task_does_not_starve_medium_task(self):
        self.agents_cfg.write_text(json.dumps({
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "import time; time.sleep(0.2)"],
                    "enabled": True,
                    "headless": True,
                },
                {
                    "id": "missingagent",
                    "binary": "definitely_missing_binary_xyz_123",
                    "command": ["definitely_missing_binary_xyz_123", "{prompt}"],
                    "enabled": True,
                    "headless": True,
                },
            ]
        }))
        store = tasksd.load_store()
        t_high = tasksd.new_task(store, "Blocked high", priority="high", pinned_agent="missingagent")
        t_med = tasksd.new_task(store, "Runnable medium", priority="medium")
        tasksd.save_store(store)
        procs = {}
        changed = tasksd.tick(procs)
        try:
            self.assertTrue(changed)
            reloaded = {t["id"]: t for t in tasksd.load_store()["tasks"]}
            self.assertEqual(reloaded[t_high["id"]]["status"], "queued")
            self.assertEqual(reloaded[t_med["id"]]["status"], "running")
            self.assertEqual(reloaded[t_med["id"]]["assignee"], "echoagent")
        finally:
            for p in procs.values():
                p.terminate()
                p.wait(timeout=5)

    def test_schedulable_high_task_waiting_on_busy_agent_still_blocks_lower_rank(self):
        self.agents_cfg.write_text(json.dumps({
            "agents": [
                {
                    "id": "a1",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "import time; time.sleep(0.3)"],
                    "enabled": True,
                    "headless": True,
                },
                {
                    "id": "a2",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "import time; time.sleep(0.3)"],
                    "enabled": True,
                    "headless": True,
                },
            ]
        }))
        store = tasksd.load_store()
        t_run = tasksd.new_task(store, "Running on a1", priority="high", pinned_agent="a1")
        t_high = tasksd.new_task(store, "Waiting high for a1", priority="high", pinned_agent="a1")
        t_med = tasksd.new_task(store, "Medium pinned to a2", priority="medium", pinned_agent="a2")
        tasksd.save_store(store)
        procs = {}
        tasksd.tick(procs)
        try:
            reloaded = {t["id"]: t for t in tasksd.load_store()["tasks"]}
            self.assertEqual(reloaded[t_run["id"]]["status"], "running")
            self.assertEqual(reloaded[t_high["id"]]["status"], "queued")
            self.assertEqual(reloaded[t_med["id"]]["status"], "queued")
        finally:
            for p in procs.values():
                p.terminate()
                p.wait(timeout=5)

    def test_models_by_complexity_selection_and_config_merge(self):
        # Config merge preserves modelArgs and modelsByComplexity from user override.
        base = {
            "agents": [
                {
                    "id": "opencode",
                    "command": ["opencode", "run", "{prompt}"],
                    "defaultModel": "opencode/big-pickle",
                    "modelArgs": ["--model", "{model}"],
                }
            ]
        }
        override = {
            "agents": [
                {
                    "id": "opencode",
                    "modelsByComplexity": [
                        {"min": 1, "max": 2, "model": "opencode/deepseek-v4.1-flash-free"},
                        {"min": 3, "max": 4, "model": "opencode/big-pickle"},
                    ],
                }
            ]
        }
        merged = tasksd.merge_agent_configs(base, override)
        prof = merged["agents"][0]
        self.assertEqual(prof["modelArgs"], ["--model", "{model}"])
        self.assertEqual(tasksd.resolve_model(prof, complexity=1), "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(tasksd.resolve_model(prof, complexity=3), "opencode/big-pickle")
        self.assertEqual(tasksd.resolve_model(prof, complexity=5), "opencode/big-pickle")
        self.assertEqual(
            tasksd.resolve_model(prof, complexity=1, explicit_model="opencode/flint-v1.1-free"),
            "opencode/flint-v1.1-free",
        )
        # Dict range syntax also works.
        dict_prof = {
            "defaultModel": "default-m",
            "modelsByComplexity": {"1-2": "fast-m", "3": "mid-m", "4-5": "heavy-m"},
        }
        self.assertEqual(tasksd.resolve_model(dict_prof, complexity=2), "fast-m")
        self.assertEqual(tasksd.resolve_model(dict_prof, complexity=3), "mid-m")
        self.assertEqual(tasksd.resolve_model(dict_prof, complexity=5), "heavy-m")

        # start_task injects the complexity-chosen model into argv and runtime metadata.
        workdir = self.root / "proj"
        workdir.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; print('ARGS:', sys.argv[1:]); pathlib.Path(sys.argv[1]).write_text('done\\n')",
                        "{job_dir}/result.md",
                        "{prompt}",
                    ],
                    "enabled": True,
                    "headless": True,
                    "defaultModel": "fallback-m",
                    "modelArgs": ["--model", "{model}"],
                    "modelsByComplexity": [
                        {"min": 1, "max": 2, "model": "cheap-m"},
                        {"min": 3, "max": 5, "model": "strong-m"},
                    ],
                }
            ]
        }))
        store = tasksd.load_store()
        t_low = tasksd.new_task(store, "Fix typo", workdir=str(workdir))
        t_high = tasksd.new_task(
            store,
            "Full architecture rewrite for distributed security protocol",
            notes="Careful coding across multiple modules",
            workdir=str(workdir),
        )
        self.assertLessEqual(t_low["complexity"], 2)
        self.assertGreaterEqual(t_high["complexity"], 3)
        rt = {"pid": 1, "running": {}, "lastTick": 0, "cooldowns": {}}
        procs = {}
        tasksd.start_task(store, t_low, "echoagent", tasksd.load_agents(), rt, procs)
        procs[t_low["id"]].wait(timeout=5)
        self.assertEqual(rt["running"][t_low["id"]]["model"], "cheap-m")
        log_low = (self.state / "jobs" / t_low["id"] / "log.txt").read_text()
        self.assertIn("'--model', 'cheap-m'", log_low)

        tasksd.start_task(store, t_high, "echoagent", tasksd.load_agents(), rt, procs)
        procs[t_high["id"]].wait(timeout=5)
        self.assertEqual(rt["running"][t_high["id"]]["model"], "strong-m")
        log_high = (self.state / "jobs" / t_high["id"] / "log.txt").read_text()
        self.assertIn("'--model', 'strong-m'", log_high)

    def test_lean_resume_prompt_reduces_size_and_respects_config(self):
        job = self.state / "jobs" / "t1"
        job.mkdir(parents=True)
        task = {
            "id": "t1",
            "title": "Refactor module",
            "notes": "Keep tests green",
            "priority": "medium",
            "workdir": str(self.root),
            "attempts": 0,
            "handoffs": 0,
        }
        first_prompt = tasksd.build_prompt(task, job, [], agent_id="opencode", cfg={})
        self.assertIn("Teamwork", first_prompt)
        self.assertIn("You are completing one task", first_prompt)

        # Retry / progress present switches to lean resume prompt without bus block.
        (job / "progress.md").write_text("Step 1 completed\n")
        task["attempts"] = 1
        resume_prompt = tasksd.build_prompt(task, job, ["freebuff"], agent_id="opencode", cfg={})
        self.assertNotIn("Teamwork", resume_prompt)
        self.assertIn("Resume this task", resume_prompt)
        self.assertIn("progress.md", resume_prompt)
        self.assertLess(len(resume_prompt), len(first_prompt))

        # allowBus or includeBusInstructions="always" keeps teamwork block.
        bus_cfg_prompt = tasksd.build_prompt(
            task, job, [], agent_id="opencode", cfg={"includeBusInstructions": "always"}
        )
        self.assertIn("Teamwork", bus_cfg_prompt)
        task["allowBus"] = True
        allow_bus_prompt = tasksd.build_prompt(task, job, [], agent_id="opencode", cfg={})
        self.assertIn("Teamwork", allow_bus_prompt)
        task.pop("allowBus", None)

        # promptMode="full" forces full template even on retry.
        full_prompt = tasksd.build_prompt(
            task, job, [], agent_id="opencode", cfg={"promptMode": "full", "includeBusInstructions": "never"}
        )
        self.assertIn("You are completing one task", full_prompt)
        self.assertNotIn("Teamwork", full_prompt)

    def test_classify_failure_and_error_backoff_and_auto_summarize(self):
        self.assertEqual(tasksd.classify_failure(0, "", empty_result=True), "empty_result")
        self.assertEqual(tasksd.classify_failure(1, "429 Too Many Requests"), "quota_limit")
        self.assertEqual(tasksd.classify_failure(1, "401 Unauthorized: invalid api key"), "auth")
        self.assertEqual(tasksd.classify_failure(127, "foo: command not found"), "missing_binary")
        self.assertEqual(tasksd.classify_failure(124, "timed out after 60s"), "timeout")
        self.assertEqual(tasksd.classify_failure(1, "SyntaxError in foo.py"), "unknown")

        workdir = self.root / "proj"
        workdir.mkdir()

        # 1) autoSummarizeResult=True salvages empty result from progress.md
        self.agents_cfg.write_text(json.dumps({
            "maxAttempts": 2,
            "requireResultFile": True,
            "autoSummarizeResult": True,
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1], 'progress.md').write_text('step A\\nstep B\\n')",
                        "{job_dir}",
                    ],
                    "enabled": True,
                    "headless": True,
                }
            ],
        }))
        store = tasksd.load_store()
        t_auto = tasksd.new_task(store, "Auto summarize", workdir=str(workdir))
        tasksd.save_store(store)
        procs = {}
        tasksd.tick(procs)
        procs[t_auto["id"]].wait(timeout=5)
        tasksd.tick(procs)
        after_auto = tasksd.load_store()["tasks"][0]
        self.assertEqual(after_auto["status"], "done")
        self.assertTrue(after_auto["history"][-1].get("autoSummarized"))
        res_text = (self.state / "jobs" / t_auto["id"] / "result.md").read_text()
        self.assertIn("auto-summarized", res_text)
        self.assertIn("step B", res_text)

        # 2) empty_result when autoSummarizeResult=False retries with explicit reminder
        self.agents_cfg.write_text(json.dumps({
            "maxAttempts": 2,
            "requireResultFile": True,
            "autoSummarizeResult": False,
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "print('no result')"],
                    "enabled": True,
                    "headless": True,
                }
            ],
        }))
        store = {"schemaVersion": 1, "seq": 0, "tasks": []}
        t_emp = tasksd.new_task(store, "Missing result", workdir=str(workdir))
        tasksd.save_store(store)
        procs = {}
        tasksd.tick(procs)
        procs[t_emp["id"]].wait(timeout=5)
        # First tick handles attempt 1 empty-result AND immediately starts attempt 2.
        tasksd.tick(procs)
        mid = tasksd.load_store()["tasks"][0]
        self.assertEqual(mid["status"], "running")
        self.assertEqual(mid["attempts"], 2)
        self.assertEqual(mid["history"][-2]["event"], "failed-empty-result")
        retry_prompt = (self.state / "jobs" / t_emp["id"] / "prompt.md").read_text()
        self.assertIn("without writing", retry_prompt)
        procs[t_emp["id"]].wait(timeout=5)
        tasksd.tick(procs)

        # 3) auth failure marks agent unhealthy / on long cooldown
        self.agents_cfg.write_text(json.dumps({
            "maxAttempts": 3,
            "authCooldownSec": 3600,
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "import sys; print('401 Unauthorized'); sys.exit(1)"],
                    "enabled": True,
                    "headless": True,
                }
            ],
        }))
        store = {"schemaVersion": 1, "seq": 0, "tasks": []}
        t_auth = tasksd.new_task(store, "Auth fail", workdir=str(workdir))
        tasksd.save_store(store)
        procs = {}
        tasksd.tick(procs)
        procs[t_auth["id"]].wait(timeout=5)
        tasksd.tick(procs)
        rt = tasksd.load_runtime()
        self.assertIn("echoagent", rt.get("cooldowns", {}))
        self.assertEqual(rt.get("unhealthyAgents", {}).get("echoagent", {}).get("reason"), "auth")

        # 4) repeated unknown failures set nextEligibleAt exponential backoff
        (self.state / "runtime.json").unlink(missing_ok=True)
        self.agents_cfg.write_text(json.dumps({
            "maxAttempts": 4,
            "retryBackoffBaseSec": 60,
            "retryBackoffMaxSec": 300,
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "import sys; print('boom'); sys.exit(1)"],
                    "enabled": True,
                    "headless": True,
                }
            ],
        }))
        store = {"schemaVersion": 1, "seq": 0, "tasks": []}
        t_unk = tasksd.new_task(store, "Crash twice", workdir=str(workdir))
        tasksd.save_store(store)
        procs = {}
        # Attempt 1 starts -> wait -> tick handles failure 1 (no backoff) and starts attempt 2 immediately.
        tasksd.tick(procs)
        procs[t_unk["id"]].wait(timeout=5)
        tasksd.tick(procs)
        t_after_1 = tasksd.load_store()["tasks"][0]
        self.assertEqual(t_after_1["unknownFailures"], 1)
        self.assertEqual(t_after_1["status"], "running")
        self.assertEqual(t_after_1["attempts"], 2)
        # Attempt 2 fails -> sets nextEligibleAt backoff so attempt 3 does NOT start immediately.
        procs[t_unk["id"]].wait(timeout=5)
        tasksd.tick(procs)
        t_after_2 = tasksd.load_store()["tasks"][0]
        self.assertEqual(t_after_2["unknownFailures"], 2)
        self.assertEqual(t_after_2["status"], "queued")
        self.assertGreater(t_after_2["nextEligibleAt"], 0)
        tasksd.tick(procs)
        self.assertEqual(tasksd.load_store()["tasks"][0]["status"], "queued")

    def test_metrics_jsonl_and_stats_command(self):
        workdir = self.root / "proj"
        workdir.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "maxAttempts": 2,
            "agents": [
                {
                    "id": "echoagent",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; print('working'); pathlib.Path(sys.argv[1]).write_text('done\\n')",
                        "{job_dir}/result.md",
                    ],
                    "enabled": True,
                    "headless": True,
                    "defaultModel": "m-fast",
                    "modelArgs": ["--model", "{model}"],
                }
            ],
        }))
        store = tasksd.load_store()
        t = tasksd.new_task(store, "Record metrics", workdir=str(workdir))
        tasksd.save_store(store)
        procs = {}
        tasksd.tick(procs)
        procs[t["id"]].wait(timeout=5)
        tasksd.tick(procs)

        metrics_file = self.state / "metrics.jsonl"
        self.assertTrue(metrics_file.is_file())
        rows = [json.loads(line) for line in metrics_file.read_text().splitlines() if line.strip()]
        events = [r["event"] for r in rows]
        self.assertIn("task_started", events)
        self.assertIn("task_completed", events)
        comp = next(r for r in rows if r["event"] == "task_completed")
        self.assertEqual(comp["agent"], "echoagent")
        self.assertEqual(comp["model"], "m-fast")
        self.assertGreaterEqual(comp["bytes_log"], 1)

        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = tasksd.cmd_stats(type("Args", (), {"days": 7, "json": True})())
        self.assertEqual(rc, 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["totals"]["completed"], 1)
        self.assertEqual(summary["totals"]["successRate"], 1.0)
        self.assertEqual(summary["byAgentModel"][0]["model"], "m-fast")

    def test_limit_reached_cascades_across_busy_and_exhausted_agents_to_next_agent(self):
        workdir1 = self.root / "proj1"
        workdir2 = self.root / "proj2"
        workdir1.mkdir()
        workdir2.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "limitThreshold": 0.85,
            "hardLimitThreshold": 1.0,
            "maxAttempts": 2,
            "limitCooldownSec": 900,
            "requireApprovalAgents": [],
            "agents": [
                {
                    "id": "opencode",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import sys; print('Free usage limit reached'); sys.exit(1)",
                    ],
                    "enabled": True,
                    "headless": True,
                    "weight": 1.7,
                    "minComplexity": 1,
                    "maxComplexity": 4,
                },
                {
                    "id": "freebuff",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import time; time.sleep(0.5)",
                    ],
                    "enabled": True,
                    "headless": True,
                    "weight": 1.4,
                    "minComplexity": 1,
                    "maxComplexity": 3,
                },
                {
                    "id": "agy",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('done by agy\\n')",
                        "{job_dir}/result.md",
                    ],
                    "enabled": True,
                    "headless": True,
                    "weight": 1.1,
                    "minComplexity": 4,
                    "maxComplexity": 5,
                    "strictMinComplexity": True,
                },
            ],
        }))
        # agy is near weekly limit (89% >= 0.85) but still under hard limit (100%).
        (self.usage / "agy.json").write_text(json.dumps({
            "id": "agy",
            "ready": True,
            "limits": [
                {"label": "Session (5-hour)", "percent": 0.0},
                {"label": "Weekly (7-day)", "percent": 0.8932},
            ],
        }))

        store = tasksd.load_store()
        t_busy = tasksd.new_task(store, "Busy on freebuff", workdir=str(workdir1))
        t_busy["status"] = "running"
        t_busy["assignee"] = "freebuff"
        t_pending = tasksd.new_task(store, "Fix tiny css bug", workdir=str(workdir2))
        tasksd.save_store(store)

        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        try:
            tasksd.save_runtime({
                "pid": 1,
                "bootId": "boot-1",
                "running": {
                    t_busy["id"]: {
                        "agent": "freebuff",
                        "pid": sleeper.pid,
                        "pgid": sleeper.pid,
                        "startTime": tasksd.proc_start_time(sleeper.pid),
                        "workdir": str(workdir1.resolve()),
                        "startedAt": time.time(),
                    }
                },
                "cooldowns": {},
            })
            procs = {t_busy["id"]: sleeper}

            # 1) t_pending starts on opencode (highest weight).
            tasksd.tick(procs)
            procs[t_pending["id"]].wait(timeout=5)

            # 2) opencode exits with quota_limit -> freebuff is busy -> switches to agy (despite nearLimit 89% and strictMinComplexity).
            tasksd.tick(procs)
            mid = {t["id"]: t for t in tasksd.load_store()["tasks"]}
            self.assertEqual(mid[t_busy["id"]]["status"], "running")
            self.assertEqual(mid[t_busy["id"]]["assignee"], "freebuff")
            self.assertEqual(mid[t_pending["id"]]["status"], "running")
            self.assertEqual(mid[t_pending["id"]]["assignee"], "agy")
            self.assertEqual(mid[t_pending["id"]]["attempts"], 1)  # quota hit did not burn attempts
            self.assertEqual(mid[t_pending["id"]]["handoffs"], 1)
            self.assertEqual(mid[t_pending["id"]]["history"][-2]["event"], "handoff-quota-limit")

            # 3) A subsequent tick while agy is still running must NOT kill agy with handoff-near-limit.
            procs[t_pending["id"]].wait(timeout=5)
            tasksd.tick(procs)
            done = {t["id"]: t for t in tasksd.load_store()["tasks"]}
            self.assertEqual(done[t_pending["id"]]["status"], "done")
            self.assertEqual((self.state / "jobs" / t_pending["id"] / "result.md").read_text(), "done by agy\n")
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

    def test_all_agents_at_limit_keeps_task_queued_without_failing(self):
        workdir = self.root / "proj"
        workdir.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "limitThreshold": 0.85,
            "hardLimitThreshold": 1.0,
            "maxAttempts": 2,
            "limitCooldownSec": 900,
            "requireApprovalAgents": [],
            "agents": [
                {
                    "id": "opencode",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "print('Daily limit reached'); sys.exit(1)"],
                    "enabled": True,
                    "headless": True,
                    "weight": 1.7,
                },
                {
                    "id": "freebuff",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "print('Free usage limit reached'); sys.exit(1)"],
                    "enabled": True,
                    "headless": True,
                    "weight": 1.4,
                },
                {
                    "id": "agy",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "print('RESOURCE_EXHAUSTED'); sys.exit(1)"],
                    "enabled": True,
                    "headless": True,
                    "weight": 1.1,
                },
            ],
        }))
        store = tasksd.load_store()
        t = tasksd.new_task(store, "Pending task", workdir=str(workdir))
        tasksd.save_store(store)
        procs = {}

        # opencode -> freebuff -> agy -> all on cooldown, task stays queued (not failed).
        for expected_agent in ("opencode", "freebuff", "agy"):
            tasksd.tick(procs)
            cur = tasksd.load_store()["tasks"][0]
            self.assertEqual(cur["status"], "running")
            self.assertEqual(cur["assignee"], expected_agent)
            procs[t["id"]].wait(timeout=5)

        tasksd.tick(procs)
        final = tasksd.load_store()["tasks"][0]
        self.assertEqual(final["status"], "queued")
        self.assertEqual(final["attempts"], 0)
        self.assertEqual(final["handoffs"], 3)
        rt = tasksd.load_runtime()
        self.assertEqual(set(rt["cooldowns"].keys()), {"opencode", "freebuff", "agy"})
        self.assertEqual(rt["quotaHits"], {"opencode": 1, "freebuff": 1, "agy": 1})

    def _approval_config(self, opencode_enabled=True):
        workdir = self.root / "proj"
        workdir.mkdir(exist_ok=True)
        self.agents_cfg.write_text(json.dumps({
            "limitThreshold": 0.85,
            "hardLimitThreshold": 1.0,
            "maxAttempts": 2,
            "requireApprovalAgents": ["agy"],
            "approvalFallbackAgents": ["opencode", "freebuff"],
            "agents": [
                {
                    "id": "agy",
                    "name": "Gemini (agy)",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('done by agy\\n')",
                        "{job_dir}/result.md",
                    ],
                    "enabled": True,
                    "headless": True,
                    "weight": 10.0,
                    "minComplexity": 4,
                    "maxComplexity": 5,
                    "strictMinComplexity": True,
                },
                {
                    "id": "opencode",
                    "name": "OpenCode",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('opencode:' + sys.argv[2])",
                        "{job_dir}/result.md", "{model}",
                    ],
                    "enabled": opencode_enabled,
                    "headless": True,
                    "weight": 5.0,
                    "minComplexity": 1,
                    "maxComplexity": 5,
                    "defaultModel": "weak-model",
                    "modelsByComplexity": [
                        {"min": 1, "max": 2, "model": "cheap-model"},
                        {"min": 3, "max": 5, "model": "best-model"},
                    ],
                },
                {
                    "id": "freebuff",
                    "name": "Freebuff",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('done by freebuff\\n')",
                        "{job_dir}/result.md",
                    ],
                    "enabled": True,
                    "headless": True,
                    "weight": 2.0,
                    "minComplexity": 1,
                    "maxComplexity": 5,
                },
            ],
        }))
        return workdir

    def test_agy_waits_for_approval_then_starts_after_allow(self):
        workdir = self._approval_config()
        store = tasksd.load_store()
        task = tasksd.new_task(
            store, "Refactor the entire codebase architecture",
            notes="Refactor entire codebase architecture", workdir=str(workdir),
        )
        tasksd.save_store(store)
        procs = {}

        tasksd.tick(procs)
        waiting = tasksd.load_store()["tasks"][0]
        self.assertEqual(waiting["status"], "queued")
        self.assertEqual(waiting["approval"]["agent"], "agy")
        self.assertNotIn(task["id"], procs)
        self.assertEqual(tasksd.load_runtime().get("running", {}), {})

        tasksd.cmd_approve(type("Args", (), {"id": task["id"]})())
        approved = tasksd.load_store()["tasks"][0]
        self.assertNotIn("approval", approved)
        self.assertEqual(approved["approvedAgent"], "agy")

        tasksd.tick(procs)
        running = tasksd.load_store()["tasks"][0]
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["assignee"], "agy")
        procs[task["id"]].wait(timeout=5)
        tasksd.tick(procs)
        done = tasksd.load_store()["tasks"][0]
        self.assertEqual(done["status"], "done")
        self.assertEqual((self.state / "jobs" / task["id"] / "result.md").read_text(), "done by agy\n")

    def test_reject_agy_falls_back_to_best_opencode_model(self):
        workdir = self._approval_config()
        store = tasksd.load_store()
        task = tasksd.new_task(
            store, "Refactor the entire codebase architecture",
            notes="Refactor entire codebase architecture", workdir=str(workdir),
        )
        tasksd.save_store(store)
        procs = {}

        tasksd.tick(procs)
        tasksd.cmd_reject(type("Args", (), {"id": task["id"]})())
        rejected = tasksd.load_store()["tasks"][0]
        self.assertEqual(rejected["status"], "queued")
        self.assertIn("agy", rejected["rejectedAgents"])
        self.assertEqual(rejected["allowedAgents"], ["opencode", "freebuff"])
        self.assertNotIn("approval", rejected)

        tasksd.tick(procs)
        running = tasksd.load_store()["tasks"][0]
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["assignee"], "opencode")
        procs[task["id"]].wait(timeout=5)
        tasksd.tick(procs)
        done = tasksd.load_store()["tasks"][0]
        self.assertEqual(done["status"], "done")
        self.assertEqual(
            (self.state / "jobs" / task["id"] / "result.md").read_text(),
            "opencode:best-model",
        )

    def test_reject_agy_uses_freebuff_when_opencode_is_unavailable(self):
        workdir = self._approval_config(opencode_enabled=False)
        store = tasksd.load_store()
        task = tasksd.new_task(
            store, "Refactor the entire codebase architecture",
            notes="Refactor entire codebase architecture", workdir=str(workdir),
        )
        tasksd.save_store(store)
        procs = {}

        tasksd.tick(procs)
        tasksd.cmd_reject(type("Args", (), {"id": task["id"]})())
        tasksd.tick(procs)
        running = tasksd.load_store()["tasks"][0]
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["assignee"], "freebuff")
        procs[task["id"]].wait(timeout=5)
        tasksd.tick(procs)
        done = tasksd.load_store()["tasks"][0]
        self.assertEqual(done["status"], "done")
        self.assertEqual((self.state / "jobs" / task["id"] / "result.md").read_text(), "done by freebuff\n")

    def test_handoff_to_agy_halts_for_approval(self):
        workdir = self._approval_config()
        cfg = json.loads(self.agents_cfg.read_text())
        for profile in cfg["agents"]:
            if profile["id"] == "opencode":
                profile["weight"] = 20.0
                profile["command"] = [sys.executable, "-c", "print('Daily limit reached'); sys.exit(1)"]
            if profile["id"] == "freebuff":
                profile["enabled"] = False
        self.agents_cfg.write_text(json.dumps(cfg))
        store = tasksd.load_store()
        task = tasksd.new_task(
            store, "Refactor the entire codebase architecture",
            notes="Refactor entire codebase architecture", workdir=str(workdir),
        )
        tasksd.save_store(store)
        procs = {}

        tasksd.tick(procs)
        self.assertEqual(tasksd.load_store()["tasks"][0]["assignee"], "opencode")
        procs[task["id"]].wait(timeout=5)
        tasksd.tick(procs)
        after_handoff = tasksd.load_store()["tasks"][0]
        self.assertEqual(after_handoff["status"], "queued")
        self.assertEqual(after_handoff["approval"]["agent"], "agy")
        self.assertIn("opencode", after_handoff["approval"]["reason"])
        self.assertNotIn(task["id"], tasksd.load_runtime().get("running", {}))


if __name__ == "__main__":
    unittest.main()
