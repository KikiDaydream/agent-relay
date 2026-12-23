import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / "run_relay.py"


class SaveFieldTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / ".agent-relay" / "checkpoint.json"
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "initial"], cwd=self.root, check=True)

    def relay(self, *args, code=0):
        result = subprocess.run([sys.executable, "-B", RUNNER, *args], cwd=self.root,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        if code:
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
        return result

    def test_blank_initial_fields_do_not_create_a_checkpoint_or_lock(self):
        for goal, action in [("   ", "run"), ("goal", "\t\n"), ("goal", "\u3000")]:
            with self.subTest(goal=goal, action=action):
                self.relay("save", "--if-revision", "missing", "--goal", goal, "--next", action, code=2)
                self.assertFalse(self.path.parent.exists())

    def test_invalid_partial_update_preserves_history_and_revision_conflicts_win(self):
        self.relay("save", "--goal", "task", "--next", "run tests")
        old = json.loads(self.relay("read").stdout)["revision"]
        self.relay("record", "--", "git", "rev-parse", "HEAD")
        current = json.loads(self.relay("read").stdout)["revision"]
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        self.relay("save", "--if-revision", old, "--next", "\u3000", code=3)
        self.relay("save", "--if-revision", current, "--next", "\u3000", code=2)
        self.relay("save", "--goal", " ", code=2)
        self.assertEqual(before, (self.path.read_bytes(), self.path.stat().st_mtime_ns))
        self.relay("save", "--if-revision", current, "--next", "  review  ", "--done", "")
        updated = json.loads(self.path.read_bytes())
        self.assertEqual(updated["next_action"], "  review  ")
        self.assertEqual(updated["done_claims"], [""])
        self.assertEqual(updated["records"], json.loads(before[0])["records"])
        self.relay("doctor")

    def test_malformed_inherited_fields_can_be_replaced_explicitly(self):
        self.relay("save", "--goal", "task", "--next", "run tests")
        data = json.loads(self.path.read_bytes())
        for field, bad, replacement in [
            ("goal", ["not text"], ["--goal", "restored"]),
            ("next_action", "\t", ["--next", "restored"]),
            ("done_claims", "not a list", ["--clear-done"]),
            ("blockers", [1], ["--clear-blockers"]),
        ]:
            with self.subTest(field=field):
                before = json.dumps({**data, field: bad}).encode()
                self.path.write_bytes(before)
                self.relay("save", code=2)
                self.assertEqual(self.path.read_bytes(), before)
                self.relay("save", *replacement)
                self.relay("doctor")


if __name__ == "__main__":
    unittest.main()
