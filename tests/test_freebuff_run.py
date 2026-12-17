import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "adapters"))

import freebuff_run  # noqa: E402


class FreebuffRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_exe(self, rel: str, content: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        p.chmod(0o755)
        return p

    def test_find_freebuff_binary_skips_wrapper_on_path(self):
        wrapper = self._make_exe(
            "overrides/bin/freebuff",
            "#!/usr/bin/env bash\nREAL_FREEBUFF=/usr/bin/freebuff\nexec \"$REAL_FREEBUFF\" \"$@\" &\n",
        )
        real = self._make_exe("local/bin/freebuff", "#!/usr/bin/env node\nconsole.log('ok')\n")
        fake_path = f"{wrapper.parent}{os.pathsep}{real.parent}"
        with mock.patch.dict(os.environ, {"PATH": fake_path, "TASKS_FREEBUFF_BIN": ""}):
            self.assertEqual(freebuff_run.find_freebuff_binary(), str(real))

    def test_find_freebuff_binary_honors_env_override(self):
        custom = self._make_exe("custom/freebuff-bin", "#!/bin/sh\necho hi\n")
        with mock.patch.dict(os.environ, {"TASKS_FREEBUFF_BIN": str(custom)}):
            self.assertEqual(freebuff_run.find_freebuff_binary(), str(custom))

    def test_is_background_wrapper_detection(self):
        sh_wrapper = self._make_exe(
            "bin/freebuff",
            "#!/usr/bin/env bash\nnohup /usr/bin/freebuff \"$@\" &\n",
        )
        node_cli = self._make_exe(
            "bin/freebuff-node",
            "#!/usr/bin/env node\n// freebuff cli\n",
        )
        self.assertTrue(freebuff_run.is_background_wrapper(sh_wrapper))
        self.assertFalse(freebuff_run.is_background_wrapper(node_cli))

    def test_pick_effective_cwd_avoids_home_and_does_not_assume_work_dir(self):
        home = self.root / "home"
        home.mkdir()
        (home / "Work").mkdir()
        job = self.root / "job"
        job.mkdir()
        proj = home / "myproj"
        proj.mkdir()
        with mock.patch.object(Path, "home", return_value=home):
            self.assertEqual(freebuff_run.pick_effective_cwd(home, job), job.resolve())
            self.assertEqual(freebuff_run.pick_effective_cwd(home, None), home.resolve())
            self.assertEqual(freebuff_run.pick_effective_cwd(proj, job), proj.resolve())


if __name__ == "__main__":
    unittest.main()
