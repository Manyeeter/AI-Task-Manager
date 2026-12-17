import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import agentbus  # noqa: E402
import tasksd  # noqa: E402


class AgentBusGuardrailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.usage = self.root / "usage"
        self.agents_cfg = self.root / "agents.json"
        self.state.mkdir()
        self.usage.mkdir()
        self.agents_cfg.write_text(json.dumps({
            "maxConcurrentSessions": 1,
            "maxSessionSeconds": 30,
            "maxAskBytes": 120,
            "defaultAskTimeoutSec": 15,
            "agents": [
                {
                    "id": "sleeper",
                    "binary": sys.executable,
                    "command": [sys.executable, "-c", "import time; time.sleep(0.5)"],
                    "enabled": True,
                    "headless": True,
                },
                {
                    "id": "printer",
                    "binary": sys.executable,
                    "command": [
                        sys.executable, "-c",
                        "import json; print('A' * 100); print(json.dumps({'tokens': 42, 'cost': 0.0}))",
                    ],
                    "enabled": True,
                    "headless": True,
                    "defaultModel": "m-default",
                    "modelArgs": ["--model", "{model}"],
                },
            ],
        }))
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "TASKS_STATE_DIR": str(self.state),
                "TASKS_USAGE_DIR": str(self.usage),
                "TASKS_AGENTS_FILE": str(self.agents_cfg),
            },
            clear=False,
        )
        self.env_patch.start()
        tasksd._AGENTS_CACHE["sig"] = None
        tasksd._AGENTS_CACHE["cfg"] = None

    def tearDown(self):
        # Ensure any test sessions are cleaned up before tempdir removal.
        base = agentbus.sessions_dir()
        if base.is_dir():
            for sdir in base.iterdir():
                if sdir.is_dir() and (sdir / "meta.json").is_file():
                    agentbus.kill_session(sdir.name)
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_concurrency_limit_and_force_override(self):
        sid1, _ = agentbus.start_session("sleeper", "", "hi", str(self.root), 0)
        try:
            with self.assertRaises(SystemExit) as ctx:
                agentbus.start_session("sleeper", "", "second", str(self.root), 0)
            self.assertIn("Active session limit reached", str(ctx.exception))

            sid2, _ = agentbus.start_session("sleeper", "", "forced", str(self.root), 0, force=True)
            agentbus.wait_session(sid2, 5)
        finally:
            agentbus.wait_session(sid1, 5)

    def test_prompt_max_ask_bytes_cap(self):
        with self.assertRaises(SystemExit) as ctx:
            agentbus.start_session("printer", "", "x" * 200, str(self.root), 0)
        self.assertIn("maxAskBytes", str(ctx.exception))

    def test_ask_max_output_chars_and_metadata(self):
        buf = io.StringIO()
        args = type("Args", (), {
            "agent": "printer",
            "model": "",
            "complexity": 0,
            "prompt": "say hi",
            "prompt_file": "",
            "cwd": str(self.root),
            "timeout": 0,
            "force": False,
            "max_output_chars": 40,
        })()
        with redirect_stdout(buf):
            rc = agentbus.cmd_ask(args)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("...[truncated to 40 chars", out)

        sdirs = [p for p in agentbus.sessions_dir().iterdir() if p.is_dir()]
        self.assertEqual(len(sdirs), 1)
        meta = json.loads((sdirs[0] / "meta.json").read_text())
        self.assertEqual(meta["model"], "m-default")
        self.assertEqual(meta["exitCode"], 0)
        self.assertIn("durationSec", meta)
        self.assertEqual(meta["usage"], {"tokens": 42, "cost": 0.0})

    def test_session_clean_retains_running_and_prunes_old_finished(self):
        sid_run, sdir_run = agentbus.start_session("sleeper", "", "keep", str(self.root), 0)
        try:
            old_dir = agentbus.sessions_dir() / "s-old"
            old_dir.mkdir(parents=True)
            (old_dir / "meta.json").write_text(json.dumps({
                "id": "s-old",
                "startedAtEpoch": time.time() - 7200,
                "finishedAtEpoch": time.time() - 7200,
            }))
            (old_dir / "exit_code").write_text("0")

            removed = agentbus.clean_sessions(max_age_hours=1.0, keep=10)
            self.assertEqual(removed, ["s-old"])
            self.assertFalse(old_dir.exists())
            self.assertTrue(sdir_run.exists())
        finally:
            agentbus.wait_session(sid_run, 5)


if __name__ == "__main__":
    unittest.main()
