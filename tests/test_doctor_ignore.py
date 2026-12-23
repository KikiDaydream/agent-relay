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

    def test_index_aliases_are_tracked_on_case_insensitive_git(self):
        self.git("config", "core.ignoreCase", "true")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        blob = self.git("hash-object", "-w", CHECKPOINT).strip().decode("ascii")
        for alias in (".agent-relay/CHECKPOINT.JSON", ".Agent-Relay/checkpoint.json"):
            with self.subTest(alias=alias):
                self.git("read-tree", "--empty")
                self.git("update-index", "--add", "--cacheinfo", "100644", blob, alias)
                self.check_ignore("tracked")
                if (self.root / alias).exists():
                    self.relay("save", "--next", alias)
                    self.assertIn(alias.encode(), self.git("add", "-n", "-A"))

    def test_distinct_case_on_case_sensitive_filesystem(self):
        self.relay("save", "--goal", "private-goal", "--next", "review")
        alias = ".agent-relay/CHECKPOINT.JSON"
        if (self.root / alias).exists():
            self.skipTest("case-insensitive filesystem")
        self.git("config", "core.ignoreCase", "false")
        (self.root / alias).write_text("other", encoding="utf-8")
        self.git("add", "-f", "--", alias)
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        self.check_ignore("ignored")

    def test_tracked_descendant_is_not_the_checkpoint(self):
        path = self.root / CHECKPOINT
        path.mkdir(parents=True)
        (path / "inside").write_text("fixture", encoding="utf-8")
        self.git("add", "--", CHECKPOINT + "/inside")
        (path / "inside").unlink()
        path.rmdir()
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        self.check_ignore("ignored")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        self.check_ignore("ignored")
        self.git("add", "-A")
        self.assertNotIn(CHECKPOINT.encode(), self.git("ls-files", "-z").split(b"\0"))

    def test_git_error_is_not_evidence_of_exclusion(self):
        failure = subprocess.CompletedProcess([], 128, b"", b"")
        success = subprocess.CompletedProcess([], 0, b"", b"")
        for sequence in ([failure], [success, failure]):
            with patch.object(doctor.subprocess, "run", side_effect=sequence):
                check = doctor._check_ignore(self.root)
            self.assertEqual((check["status"], check["state"]), ("error", "unknown"))

    def test_sparse_checkout_uses_the_index_ignore_rules(self):
        (self.root / ".gitignore").write_text("!/.agent-relay/checkpoint.json\n", encoding="utf-8")
        (self.root / "visible").touch()
        self.git("add", ".gitignore", "visible")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "rules")
        (self.root / ".git/info").mkdir(exist_ok=True)
        (self.root / ".git/info/exclude").write_text("/.agent-relay/*\n", encoding="utf-8")
        self.git("sparse-checkout", "set", "--no-cone", "/visible", "/.agent-relay/")
        self.assertFalse((self.root / ".gitignore").exists())
        self.check_ignore("not_ignored")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        self.check_ignore("not_ignored")
        self.git("add", "-A")
        self.assertIn(CHECKPOINT.encode(), self.git("ls-files", "-z").split(b"\0"))

    def test_directory_spelling_when_git_and_disk_disagree(self):
        (self.root / ".Agent-Relay").mkdir()
        if not (self.root / ".agent-relay").exists():
            self.skipTest("case-sensitive filesystem")
        self.git("config", "core.ignoreCase", "false")
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        self.check_ignore("not_ignored")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        self.check_ignore("not_ignored")
        self.git("add", "-A")
        self.assertIn(b".Agent-Relay/checkpoint.json", self.git("ls-files", "-z").split(b"\0"))

    def test_missing_index_alias_does_not_get_an_all_clear(self):
        (self.root / ".agent-relay").mkdir()
        upper = self.root / ".agent-relay/CHECKPOINT.JSON"
        upper.write_text("old", encoding="utf-8")
        if not (self.root / CHECKPOINT).exists():
            self.skipTest("case-sensitive filesystem")
        self.git("config", "core.ignoreCase", "false")
        self.git("add", "-f", "--", ".agent-relay/CHECKPOINT.JSON")
        upper.unlink()
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        self.check_ignore("unknown")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        self.check_ignore("tracked")

    def check_short_alias(self, alias):
        old = self.root / alias
        old.parent.mkdir()
        old.write_text("old", encoding="utf-8")
        self.git("add", "--", alias)
        self.assertIn(alias.encode(), self.git("ls-files", "-z").split(b"\0"))
        old.unlink()
        old.parent.rmdir()
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        with self.subTest(stage="before first save"):
            self.check_ignore("unknown")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        if not old.exists():
            self.skipTest("volume did not generate this short name")
        self.assertTrue(old.samefile(self.root / CHECKPOINT))
        with self.subTest(stage="after save"):
            self.check_ignore("tracked")
        self.git("add", "-A")
        self.assertIn(b"private-goal", self.git("show", ":" + alias))

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 filenames")
    def test_indexed_short_filename(self):
        self.check_short_alias(".agent-relay/CHECKP~1.JSO")

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 directories")
    def test_indexed_short_directory(self):
        self.check_short_alias("AGENT-~1/checkpoint.json")

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 directories")
    def test_unrelated_backup_names_do_not_block_first_save(self):
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        paths = []
        for name in ("backup~1", "backup~20261223", "AGENT-~12"):
            path = self.root / name / "checkpoint.json"
            path.parent.mkdir()
            path.write_text("backup", encoding="utf-8")
            paths.append(path)
        self.git("add", "-A")
        with self.subTest(stage="files present"):
            self.check_ignore("ignored")
        for path in paths:
            path.unlink()
        with self.subTest(stage="index only"):
            self.check_ignore("ignored")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        self.check_ignore("ignored")
        self.git("add", "-A")
        self.assertEqual(self.git("ls-files", "-z").split(b"\0"), [b".gitignore", b""])

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 directories")
    def test_confirmed_alias_wins_over_missing_candidate(self):
        aliases = ("AGENT-~1/checkpoint.json", "AGENT-~2/checkpoint.json")
        for name in aliases:
            path = self.root / name
            path.parent.mkdir()
            path.write_text("old", encoding="utf-8")
            self.git("add", "--", name)
            path.unlink()
            path.parent.rmdir()
        (self.root / ".agent-reserved").mkdir()
        (self.root / ".gitignore").write_text("/.agent-relay/\n", encoding="utf-8")
        self.relay("save", "--goal", "private-goal", "--next", "review")
        second = self.root / aliases[1]
        if not second.exists():
            self.skipTest("volume did not generate a second short name")
        self.assertFalse((self.root / aliases[0]).exists())
        self.assertTrue(second.samefile(self.root / CHECKPOINT))
        self.check_ignore("tracked")
        self.git("add", "-A")
        self.assertIn(b"private-goal", self.git("show", ":" + aliases[1]))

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
