"""Tests for the action's threads step: the prior review threads a standard review reads.

Like tests/test_github_action_standdown.py, these run review-pr.sh as a subprocess with a fake
`review.py` that records its argv, environment and working directory, so no network or token is
involved.
"""

import json
import os
import tempfile
from pathlib import Path

from tests.helpers import write
from tests.test_github_action import REVIEW_PY_REL, ScriptTestCase, write_fake_review_py

TOKEN = "ghs_THREADSSECRET"
SNAPSHOT = '{"version": 1, "threads": [], "omitted_threads": 0}\n'

# Stands in for review.py: logs one JSON line to FAKE_LOG, writes FAKE_SNAPSHOT to the --output
# path unless it is unset, and exits FAKE_STATUS.
FAKE_REVIEW_PY = """
import json
import os
import sys

keys = ["UV_NO_CONFIG", "UV_LOCKED", "GITHUB_TOKEN", "AI_REVIEW_BOT_LOGIN"]
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({
        "argv": args,
        "env": {k: os.environ.get(k) for k in keys},
        "cwd": os.getcwd(),
    }) + "\\n")
if "FAKE_SNAPSHOT" in os.environ:
    with open(args[args.index("--output") + 1], "w", encoding="utf-8") as f:
        f.write(os.environ["FAKE_SNAPSHOT"])
sys.exit(int(os.environ.get("FAKE_STATUS", "0")))
"""


class ThreadsStepTests(ScriptTestCase):
    def setUp(self):
        super().setUp()
        os.makedirs(self.ai_dir)
        self.action_path = os.path.join(self.tmp, "action")
        self.log = os.path.join(self.tmp, "review-py.jsonl")
        self.snapshot = os.path.join(self.ai_dir, "threads.json")
        write_fake_review_py(self.action_path, FAKE_REVIEW_PY)

    def threads(self, **env: str | None):
        defaults = dict(
            GITHUB_ACTION_PATH=self.action_path,
            FAKE_LOG=self.log,
            FAKE_SNAPSHOT=SNAPSHOT,
            GITHUB_TOKEN=TOKEN,
        )
        defaults.update(env)
        defaults = {k: v for k, v in defaults.items() if v is not None}
        return self.run_script("threads", self.runner_temp, **defaults)

    def calls(self) -> list[dict]:
        if not os.path.exists(self.log):
            return []
        return [json.loads(line) for line in Path(self.log).read_text().splitlines()]

    def leftovers(self) -> list[str]:
        return [n for n in os.listdir(self.runner_temp) if n.startswith("ai-review-threads.")]

    def test_writes_the_snapshot_into_the_mount(self):
        proc = self.threads(AI_REVIEW_BOT_LOGIN="ci-user")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(Path(self.snapshot).read_text(encoding="utf-8"), SNAPSHOT)
        (call,) = self.calls()
        self.assertEqual(call["argv"][:3], ["threads", "--platform", "github"])
        # review.py writes outside the mount; the step moves the finished file in.
        self.assertTrue(call["argv"][4].startswith(self.runner_temp + "/ai-review-threads."))
        self.assertEqual(call["cwd"], self.runner_temp)
        self.assertEqual(
            call["env"],
            {
                "UV_NO_CONFIG": "1",
                "UV_LOCKED": "1",
                "GITHUB_TOKEN": TOKEN,
                "AI_REVIEW_BOT_LOGIN": "ci-user",
            },
        )
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr)
        self.assertEqual(self.leftovers(), [])

    def test_a_failure_warns_and_leaves_no_file(self):
        write(self.ai_dir, "threads.json", "stale")
        for env in ({"FAKE_STATUS": "1"}, {"FAKE_SNAPSHOT": None}):
            with self.subTest(env=env):
                proc = self.threads(**env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("::warning::Could not collect the prior review threads", proc.stdout)
                self.assertFalse(os.path.exists(self.snapshot))
                self.assertEqual(self.leftovers(), [])

    def test_a_failed_move_only_warns(self):
        os.chmod(self.ai_dir, 0o555)
        self.addCleanup(os.chmod, self.ai_dir, 0o755)
        if os.access(self.ai_dir, os.W_OK):
            self.skipTest("running as root: a read-only directory does not block the move")
        proc = self.threads()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("::warning::Could not collect the prior review threads", proc.stdout)
        self.assertFalse(os.path.exists(self.snapshot))
        self.assertEqual(self.leftovers(), [])

    def test_a_symlinked_snapshot_is_not_moved_into_the_mount(self):
        target = os.path.join(self.tmp, "elsewhere.json")
        write(self.tmp, "elsewhere.json", SNAPSHOT)
        link = (
            f"out = args[args.index('--output') + 1]\nos.remove(out)\nos.symlink({target!r}, out)\n"
        )
        fake = FAKE_REVIEW_PY.replace("sys.exit(", link + "sys.exit(")
        write_fake_review_py(self.action_path, fake)
        proc = self.threads()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("::warning::", proc.stdout)
        self.assertFalse(os.path.lexists(self.snapshot))

    def test_deep_mode_collects_nothing_and_removes_a_stale_file(self):
        write(self.ai_dir, "threads.json", "stale")
        proc = self.threads(AI_REVIEW_MODE="deep")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(os.path.exists(self.snapshot))

    def test_an_empty_mode_is_standard(self):
        proc = self.threads(AI_REVIEW_MODE="")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_a_missing_lock_or_a_symlinked_workdir_fails_before_review_py(self):
        os.rmdir(self.ai_dir)
        os.symlink(tempfile.mkdtemp(dir=self.tmp), self.ai_dir)
        proc = self.threads()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        os.remove(self.ai_dir)
        os.makedirs(self.ai_dir)
        Path(self.action_path, REVIEW_PY_REL + ".lock").unlink()
        proc = self.threads()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(".lock is missing", proc.stdout)
        self.assertEqual(self.calls(), [])
