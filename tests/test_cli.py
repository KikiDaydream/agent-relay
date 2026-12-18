import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]


class RelayIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(PROJECT)
        self.env["PYTHONIOENCODING"] = "utf-8"
        self.git("init", "-q")
        self.git("config", "user.email", "relay-test@example.invalid")
        self.git("config", "user.name", "Relay Test")
        self.git("config", "core.autocrlf", "false")
        (self.root / "app.py").write_text("value = 1\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-qm", "initial")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, check=True):
        return subprocess.run(["git", "-C", str(self.root), *args], check=check, capture_output=True)

    def relay(self, *args):
        return subprocess.run([sys.executable, "-m", "relay", *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, encoding="utf-8")

    def save(self):
        p = self.relay("save", "--goal", "完成任务", "--next", "修复失败", "--done", "已修改代码", "--blocker", "测试失败")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_failure_evidence_and_later_untracked_drift(self):
        (self.root / "app.py").write_text("value = 2\n", encoding="utf-8")
        (self.root / "新文件.txt").write_text("保留", encoding="utf-8")
        self.save()
        result = self.relay("record", "--", sys.executable, "-c", "import sys; sys.exit(7)")
        self.assertEqual(result.returncode, 1, result.stderr)
        before = self.relay("resume")
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertIn("未发现变化", before.stdout)
        self.assertIn("失败（退出码 7；对应当前快照", before.stdout)
        self.assertIn("已修改代码", before.stdout)
        (self.root / "新文件.txt").write_text("修改", encoding="utf-8")
        after = self.relay("resume")
        self.assertIn("文件变化：新文件.txt", after.stdout)
        self.assertIn("可能过期", after.stdout)
        self.assertEqual((self.root / "app.py").read_text(), "value = 2\n")

    def test_command_mutating_file_does_not_become_fresh_evidence(self):
        self.save()
        result = self.relay("record", "--", sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('changed')")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.relay("resume").stdout
        self.assertIn("文件变化：app.py", output)
        self.assertIn("执行期间文件变化", output)

    def test_staged_change_detected_and_save_preserves_existing_records(self):
        self.save()
        self.assertEqual(self.relay("record", "--", sys.executable, "-c", "pass").returncode, 0)
        self.git("add", "app.py")
        (self.root / "app.py").write_text("value = 3\n", encoding="utf-8")
        self.git("add", "app.py")
        self.assertIn("暂存区已变化", self.relay("resume").stdout)
        self.assertEqual(self.relay("save", "--next", "检查结果").returncode, 0)
        out = self.relay("resume").stdout
        self.assertIn("检查结果", out)
        self.assertIn("可能过期", out)

    def test_staging_empty_intent_to_add_invalidates_only_earlier_evidence(self):
        self.save()
        (self.root / "empty.txt").touch()
        self.git("add", "-N", "--", "empty.txt")
        check = ("diff", "--cached", "--quiet", "--", "empty.txt")
        staged = self.git("ls-files", "--stage", "-z").stdout
        result = self.relay("record", "--", "git", *check)
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.relay("resume").stdout
        self.assertIn("退出码 0；对应当前快照", before)
        self.assertEqual(self.relay("resume").stdout, before)

        self.git("add", "--", "empty.txt")
        self.assertEqual(self.git("ls-files", "--stage", "-z").stdout, staged)
        self.assertEqual(self.git(*check, check=False).returncode, 1)
        after = self.relay("resume").stdout
        self.assertIn("git diff --cached --quiet -- empty.txt: 通过（退出码 0；可能过期", after)
        self.assertNotIn("对应当前快照", after)

        self.assertEqual(self.relay("record", "--", "git", *check).returncode, 1)
        updated = self.relay("resume").stdout
        self.assertIn("退出码 0；可能过期", updated)
        self.assertIn("退出码 1；对应当前快照", updated)

    def test_index_refresh_preserves_evidence_but_staging_changed_content_does_not(self):
        app = self.root / "app.py"
        app.write_bytes(b"value = 2\n")
        self.save()
        self.assertEqual(self.relay("record", "--", "git", "diff", "--cached", "--quiet").returncode, 0)
        self.git("add", "--", "app.py")
        after = self.relay("resume").stdout
        self.assertIn("暂存区已变化", after)
        self.assertNotIn("文件变化：app.py", after)
        self.assertIn("退出码 0；可能过期", after)

        self.save()
        self.assertEqual(self.relay("record", "--", "git", "diff", "--quiet").returncode, 0)
        stat = app.stat()
        os.utime(app, (stat.st_atime, stat.st_mtime - 60))
        self.git("update-index", "--refresh")
        refreshed = self.relay("resume").stdout
        self.assertIn("未发现变化", refreshed)
        self.assertIn("退出码 0；对应当前快照", refreshed)

    def test_legacy_empty_file_evidence_is_readable_but_ambiguous(self):
        (self.root / "empty.txt").touch()
        self.git("add", "-N", "--", "empty.txt")
        self.save()
        self.assertEqual(self.relay("record", "--", "git", "diff", "--cached", "--quiet").returncode, 0)
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        # Reproduce the original stage-only digest, which was identical after git add.
        saved = data["snapshot"]
        del saved["fingerprint"]
        entries = self.git("ls-files", "--stage", "-z").stdout.rstrip(b"\0")
        saved["index"] = hashlib.sha256(entries).hexdigest()
        payload = json.dumps(saved, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
        saved["fingerprint"] = data["records"][0]["fingerprint"] = hashlib.sha256(payload).hexdigest()
        path.write_text(json.dumps(data), encoding="utf-8")

        self.git("add", "--", "empty.txt")
        result = self.relay("resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("完成任务", result.stdout)
        self.assertIn("git diff --cached --quiet: 通过（退出码 0；可能过期", result.stdout)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)

    def test_missing_command_and_invalid_checkpoint_are_not_overwritten(self):
        self.save()
        bad_command = self.relay("record", "--", "relay-this-command-does-not-exist")
        self.assertEqual(bad_command.returncode, 2)
        data_path = self.root / ".agent-relay" / "checkpoint.json"
        self.assertEqual(json.loads(data_path.read_text(encoding="utf-8"))["records"], [])
        data_path.write_text("not json", encoding="utf-8")
        self.assertEqual(self.relay("save", "--goal", "x", "--next", "y").returncode, 2)
        self.assertEqual(data_path.read_text(encoding="utf-8"), "not json")

    def test_first_save_requires_goal_and_next(self):
        self.assertEqual(self.relay("save", "--goal", "x").returncode, 2)
        self.assertFalse((self.root / ".agent-relay").exists())

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_launcher_works_from_another_repository(self):
        p = subprocess.run(["cmd.exe", "/d", "/c", str(PROJECT / "relay.cmd"), "save", "--goal", "demo", "--next", "continue"],
                           cwd=self.root, env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())


if __name__ == "__main__":
    unittest.main()
