"""A nearby checkout must never supply the current repository's handoff."""

import json
import os
from pathlib import Path
import shutil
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

    def make_windows_pair(self, suffix):
        # Create two real siblings. Only the extended path preserves the suffix
        # during creation. Rename it before normal temp directory cleanup.
        raw = str(self.other) + suffix
        twin = Path("\\\\?\\" + raw)
        twin.mkdir()
        self.addCleanup(twin.rename, self.root / ("cleanup-" + str(len(suffix))))
        self.assertFalse(twin.samefile(self.other))
        shutil.copytree(self.other / ".git", twin / ".git")
        local = twin / ".agent-relay/checkpoint.json"
        local.parent.mkdir()
        local.write_bytes(self.before[0].replace(b"sibling-only", b"local-only"))
        return raw, local

    def assert_ambiguous_worktree_rejected(self, cwd, local, env=None):
        before = local.read_bytes(), local.stat().st_mtime_ns
        marker = self.root / "unexpected-command"
        code = "from pathlib import Path; import sys; Path(sys.argv[1]).touch()"
        for args in (("read",), ("save", "--next", "not allowed"),
                     ("record", "--", sys.executable, "-B", "-c", code, marker)):
            with self.subTest(action=args[0]):
                self.relay(cwd, *args, env=env, expected=2)
                self.assertFalse(marker.exists())
                self.assertEqual(before, (local.read_bytes(), local.stat().st_mtime_ns))
                self.assertEqual(self.before, (self.neighbor.read_bytes(), self.neighbor.stat().st_mtime_ns))

    @unittest.skipUnless(os.name == "nt", "Win32 directory normalization")
    def test_windows_raw_cwd_before_git_normalization(self):
        for suffix in (" ", ".."):
            with self.subTest(suffix=suffix):
                raw, local = self.make_windows_pair(suffix)
                # Without the final separator CreateProcess itself can trim
                # the name before the child can observe its actual directory.
                cwd = raw + "\\"
                seen = subprocess.check_output(
                    [sys.executable, "-B", "-c", "import os; print(os.getcwd())"],
                    cwd=cwd, env=self.env, timeout=20)
                self.assertEqual(seen.decode("utf-8").rstrip("\r\n"), raw)
                self.assert_ambiguous_worktree_rejected(cwd, local)

    @unittest.skipUnless(os.name == "nt", "Win32 configured worktree normalization")
    def test_windows_core_worktree_and_environment_precedence(self):
        for suffix in (" ", ".."):
            with self.subTest(suffix=suffix):
                raw, local = self.make_windows_pair(suffix)
                subprocess.run(["git", "config", "core.worktree", raw], cwd=self.other,
                               env=self.env, check=True, timeout=20)
                self.assert_ambiguous_worktree_rejected(self.other, local)
                override = dict(self.env, GIT_WORK_TREE=str(self.other))
                out = subprocess.check_output([sys.executable, "-B", LAUNCHER, "read"],
                                              cwd=self.other, env=override, timeout=25)
                self.assertEqual(json.loads(out)["self_reported"]["goal"], "sibling-only")

    def configure(self, *args):
        subprocess.run(["git", "config", *args], cwd=self.other, env=self.env,
                       check=True, timeout=20)

    @unittest.skipUnless(os.name == "nt", "Win32 repository discovery")
    def test_later_config_values_cannot_mask_worktree_used_by_git(self):
        extra = self.root / "include"
        self.configure("--file", extra, "core.worktree", self.other)
        injected = dict(self.env, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.worktree",
                        GIT_CONFIG_VALUE_0=str(self.other))
        for suffix in (" ", ".."):
            with self.subTest(suffix=suffix):
                raw, local = self.make_windows_pair(suffix)
                self.configure("core.worktree", raw)
                with self.subTest(source="environment"):
                    self.assert_ambiguous_worktree_rejected(self.other, local, injected)
                self.configure("include.path", extra)
                with self.subTest(source="include"):
                    self.assert_ambiguous_worktree_rejected(self.other, local)
                self.configure("--unset", "include.path")

    @unittest.skipUnless(os.name == "nt", "Win32 linked worktree discovery")
    def test_linked_common_and_worktree_specific_configuration(self):
        link = self.root / "link"
        subprocess.run(["git", "worktree", "add", "--detach", "-q", link], cwd=self.other,
                       env=self.env, check=True, timeout=20)
        raw, local = self.make_windows_pair(" ")
        self.configure("core.worktree", raw)
        with self.subTest(source="linked"):
            self.assertEqual(json.loads(self.relay(link, "read"))["revision"], "missing")
        with self.subTest(source="common"):
            env = dict(self.env, GIT_COMMON_DIR=str(self.other / ".git"))
            out = subprocess.check_output([sys.executable, "-B", LAUNCHER, "read"],
                                          cwd=self.other, env=env, timeout=25)
            self.assertEqual(json.loads(out)["self_reported"]["goal"], "sibling-only")
        self.configure("--unset", "core.worktree")
        self.configure("extensions.worktreeConfig", "true")
        subprocess.run(["git", "config", "--worktree", "core.worktree", raw],
                       cwd=link, env=self.env, check=True, timeout=20)
        self.assert_ambiguous_worktree_rejected(link, local)

    @unittest.skipUnless(os.name == "nt", "Win32 Git config lookup")
    def test_git_trace_does_not_turn_absent_worktree_into_an_error(self):
        repo = self.root / "plain"
        self.init_repo(repo)
        for trace in ("GIT_TRACE", "GIT_TRACE2", "GIT_TRACE_PERFORMANCE"):
            with self.subTest(trace=trace):
                out = self.relay(repo, "read", env={**self.env, trace: "1"})
                self.assertEqual(json.loads(out)["revision"], "missing")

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
