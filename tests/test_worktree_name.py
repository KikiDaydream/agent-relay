"""A nearby checkout must never supply the current repository's handoff."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


LAUNCHER = Path(__file__).resolve().parents[1] / "run_relay.py"


class WorktreeNameTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONUTF8="1")
        self.other = self.root / "work"
        self.init_repo(self.other)
        self.relay(self.other, "save", "--goal", "sibling-only", "--next", "do not change")
        self.neighbor = self.other / ".agent-relay/checkpoint.json"
        self.before = self.neighbor.read_bytes(), self.neighbor.stat().st_mtime_ns

    def init_repo(self, repo):
        repo.mkdir()
        for args in (("init", "-q"), ("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                     "commit", "--allow-empty", "-qm", "initial")):
            subprocess.run(["git", *args], cwd=repo, env=self.env, check=True, timeout=20)

    def relay(self, cwd, *args, env=None, expected=0):
        result = subprocess.run([sys.executable, "-B", LAUNCHER, *args], cwd=cwd, env=env or self.env,
                                capture_output=True, timeout=25)
        self.assertNotIn(b"sibling-only", result.stdout + result.stderr)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout

    def test_explicit_worktree_must_not_select_a_trimmed_neighbor(self):
        for tail in (" ", "\t", "\r", "\n", "."):
            with self.subTest(tail=tail):
                configured = self.root / ("work" + tail)
                if os.name == "posix":
                    configured.mkdir()
                env = dict(self.env, GIT_WORK_TREE=str(configured))
                raw = subprocess.check_output(["git", "rev-parse", "--show-toplevel"],
                                              cwd=self.other, env=env, timeout=20)
                # Git for Windows may itself resolve a trailing space or dot.
                if os.name != "nt" or tail not in (" ", "."):
                    self.assertTrue(raw.endswith(b"work" + tail.encode() + b"\n"), raw)
                out = self.relay(self.other, "read", env=env, expected=2 if os.name == "nt" else 0)
                if os.name != "nt":
                    self.assertEqual(json.loads(out)["revision"], "missing")
                else:
                    self.relay(self.other, "save", "--next", "not allowed", env=env, expected=2)
                self.assertEqual(self.before, (self.neighbor.read_bytes(), self.neighbor.stat().st_mtime_ns))

    @unittest.skipUnless(os.name == "posix", "real POSIX trailing whitespace")
    def test_separate_checkouts_preserve_root_for_read_save_and_record(self):
        for i, tail in enumerate((" ", "\t", "\n", "\r\n")):
            with self.subTest(tail=tail):
                repo = self.root / ("work" + tail)
                self.init_repo(repo)
                sub = repo / "pkg"
                sub.mkdir()
                self.assertEqual(json.loads(self.relay(sub, "read"))["revision"], "missing")
                self.relay(sub, "save", "--goal", "correct", "--next", "check")
                self.assertEqual(json.loads(self.relay(sub, "read"))["self_reported"]["goal"], "correct")
                marker = self.root / f"cwd-{i}"
                code = "import os,sys;from pathlib import Path;Path(sys.argv[1]).write_bytes(os.getcwdb())"
                self.relay(sub, "record", "--", sys.executable, "-B", "-c", code, marker)
                self.assertEqual(marker.read_bytes(), os.fsencode(repo))
                self.assertEqual(self.before, (self.neighbor.read_bytes(), self.neighbor.stat().st_mtime_ns))

    def test_subdirectory_of_a_normal_worktree_with_spaces(self):
        repo = self.root / "work copy"
        self.init_repo(repo)
        sub = repo / "nested"
        sub.mkdir()
        self.relay(sub, "save", "--goal", "correct", "--next", "check")
        self.assertEqual(json.loads(self.relay(sub, "read"))["self_reported"]["goal"], "correct")
        explicit = self.relay(repo, "read", env=dict(self.env, GIT_WORK_TREE="."))
        self.assertEqual(json.loads(explicit)["self_reported"]["goal"], "correct")
        self.assertEqual(self.before, (self.neighbor.read_bytes(), self.neighbor.stat().st_mtime_ns))
