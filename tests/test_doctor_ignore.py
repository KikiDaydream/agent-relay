"""Git, not a local pattern matcher, decides what a normal add will pick up."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay import doctor

RUNNER = Path(__file__).resolve().parents[1] / "run_relay.py"
CHECKPOINT = ".agent-relay/checkpoint.json"


class IgnoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONUTF8="1")
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "initial", "--allow-empty")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env)

    def relay(self, *args, code=0):
        result = subprocess.run([sys.executable, "-B", RUNNER, *args], cwd=self.root, env=self.env,
                                capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-goal", result.stdout)
        return result.stdout

    def check_ignore(self, state):
        ok = state == "ignored"
        report = json.loads(self.relay("doctor", "--check-ignore", "--json", code=0 if ok else 1))
        self.assertIs(report["healthy"], ok)
        check = report["checks"][-1]
        self.assertEqual(check["name"], "checkpoint_ignore")
        self.assertEqual(check["status"], "ok" if ok else "error")
        self.assertEqual(check["state"], state)

    def test_first_save_preview_respects_local_excludes_without_creating_files(self):
        self.check_ignore("not_ignored")
        exclude = self.root / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("/.agent-relay/\n", encoding="utf-8")
        self.check_ignore("ignored")
        self.assertEqual(exclude.read_bytes().splitlines(), [b"/.agent-relay/"])
        self.assertFalse((self.root / ".agent-relay").exists())
        self.assertFalse((self.root / ".gitignore").exists())

    def test_negative_rule_and_tracked_checkpoint_override_broad_ignore(self):
        self.relay("save", "--goal", "private-goal", "--next", "review")
        path = self.root / CHECKPOINT
        original = path.read_bytes(), path.stat().st_mtime_ns
        ignore = self.root / ".gitignore"
        ignore.write_text("/.agent-relay/*\n!/.agent-relay/checkpoint.json\n", encoding="utf-8")
        self.assertIn(CHECKPOINT.encode(), self.git("add", "-n", "-A"))
        self.check_ignore("not_ignored")
        ignore.write_text("/.agent-relay/\n", encoding="utf-8")
        self.assertNotIn(CHECKPOINT.encode(), self.git("add", "-n", "-A"))
        self.check_ignore("ignored")
        self.git("add", "-f", "--", CHECKPOINT)
        index = (self.root / ".git/index").read_bytes()
        self.check_ignore("tracked")
        self.assertIn("已跟踪", self.relay("doctor", "--check-ignore", code=1))
        plain = json.loads(self.relay("doctor", "--json"))
        self.assertEqual([c["name"] for c in plain["checks"]], ["git", "checkpoint"])
        self.assertEqual(index, (self.root / ".git/index").read_bytes())
        self.assertEqual(original, (path.read_bytes(), path.stat().st_mtime_ns))
        self.assertEqual(ignore.read_bytes().splitlines(), [b"/.agent-relay/"])

    def test_git_error_is_not_evidence_of_exclusion(self):
        failure = subprocess.CompletedProcess([], 128, b"", b"")
        with patch.object(doctor.subprocess, "run", return_value=failure):
            check = doctor._check_ignore(self.root)
        self.assertEqual((check["status"], check["state"]), ("error", "unknown"))

    def test_outside_repository_skips_ignore_check(self):
        with tempfile.TemporaryDirectory() as outside:
            self.root = Path(outside)
            self.env["GIT_CEILING_DIRECTORIES"] = str(self.root.parent)
            report = json.loads(self.relay("doctor", "--json", "--check-ignore", code=1))
            self.assertIs(report["healthy"], False)
            check = report["checks"][-1]
            self.assertEqual((check["name"], check["status"], check["state"]),
                             ("checkpoint_ignore", "skipped", "unknown"))


if __name__ == "__main__":
    unittest.main()
