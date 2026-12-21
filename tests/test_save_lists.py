import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

LAUNCHER = Path(__file__).resolve().parents[1] / "run_relay.py"


class SaveListTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / ".agent-relay" / "checkpoint.json"
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "initial"], cwd=self.root, check=True)
        self.relay("save", "--goal", "任务", "--next", "验证", "--done", "修改", "--blocker", "失败")
        self.relay("record", "--", "git", "rev-parse", "HEAD")
        self.records = json.loads(self.path.read_bytes())["records"]
        self.assertEqual(len(self.records), 1)

    def relay(self, *args, expected=0):
        result = subprocess.run([sys.executable, "-B", str(LAUNCHER), *args], cwd=self.root,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                                capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, expected, result.stderr)

    def check_save(self, done, blockers, *args):
        self.relay("save", *args)
        data = json.loads(self.path.read_bytes())
        self.assertEqual(data["goal"], "任务")
        self.assertEqual(data["next_action"], "验证")
        self.assertEqual(data["done_claims"], done)
        self.assertEqual(data["blockers"], blockers)
        self.assertEqual(data["records"], self.records)

    def test_omitted_and_empty_values(self):
        self.check_save(["修改"], ["失败"])
        self.check_save([""], [""], "--done", "", "--blocker", "")

    def test_clear_each_list_and_preserve_the_other(self):
        self.check_save(["修改"], [], "--clear-blockers")
        self.check_save(["修改"], ["待查"], "--blocker", "待查")
        self.check_save([], ["待查"], "--clear-done")

    def test_clear_both_lists(self):
        self.check_save([], [], "--clear-done", "--clear-blockers")

    def test_clear_one_list_and_replace_the_other(self):
        self.check_save([], ["甲", "乙"], "--clear-done", "--blocker", "甲", "--blocker", "乙")
        self.check_save(["一", "二"], [], "--done", "一", "--done", "二", "--clear-blockers")

    def test_conflicting_options_leave_checkpoint_unchanged(self):
        before = self.path.read_bytes()
        for option, clear in (("--done", "--clear-done"), ("--blocker", "--clear-blockers")):
            for args in ((option, "新值", clear), (clear, option, "新值")):
                with self.subTest(args=args):
                    self.relay("save", *args, expected=2)
                    self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
