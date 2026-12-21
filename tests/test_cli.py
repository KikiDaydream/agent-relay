import json
import os
from pathlib import Path
import stat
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

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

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

    def test_missing_command_and_invalid_checkpoint_are_not_overwritten(self):
        self.save()
        bad_command = self.relay("record", "--", "relay-this-command-does-not-exist")
        self.assertEqual(bad_command.returncode, 2)
        self.assertIn("命令未能启动", bad_command.stderr)
        self.assertNotIn("命令已执行", bad_command.stderr)
        data_path = self.root / ".agent-relay" / "checkpoint.json"
        self.assertEqual(json.loads(data_path.read_text(encoding="utf-8"))["records"], [])
        data_path.write_text("not json", encoding="utf-8")
        self.assertEqual(self.relay("save", "--goal", "x", "--next", "y").returncode, 2)
        self.assertEqual(data_path.read_text(encoding="utf-8"), "not json")

    def test_record_requires_valid_checkpoint_and_write_lock_before_execution(self):
        marker = self.root / "runs"
        command = ["record", "--", sys.executable, "-c", "open('runs', 'a').write('x')"]
        folder = self.root / ".agent-relay"
        checkpoint = folder / "checkpoint.json"
        lock = folder / "checkpoint.lock"

        def rejected():
            before = checkpoint.read_bytes() if checkpoint.exists() else None
            result = self.relay(*command)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertNotIn("命令已执行", result.stderr)
            self.assertFalse(marker.exists())
            self.assertEqual(checkpoint.read_bytes() if checkpoint.exists() else None, before)

        rejected()
        self.assertFalse(folder.exists())
        self.save()
        mode = lock.stat().st_mode
        try:
            lock.chmod(stat.S_IREAD)
            if not os.access(lock, os.W_OK):
                rejected()
        finally:
            lock.chmod(mode)
        lock.unlink()
        mode = folder.stat().st_mode
        try:
            folder.chmod(0o555)
            if not os.access(folder, os.W_OK):
                rejected()
                self.assertFalse(lock.exists())
        finally:
            folder.chmod(mode)
        checkpoint.write_text("not json", encoding="utf-8")
        rejected()

    def test_record_reports_permission_loss_after_one_execution(self):
        self.save()
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        original = checkpoint.read_bytes()
        lock = checkpoint.with_suffix(".lock")
        if os.name != "nt" and os.geteuid() == 0:
            self.skipTest("root can still write a read-only lock")
        command = ("import os; open('runs', 'a').write('x'); "
                   "os.chmod('.agent-relay/checkpoint.lock', 0o400); raise SystemExit(7)")
        mode = lock.stat().st_mode
        try:
            result = self.relay("record", "--", sys.executable, "-c", command)
        finally:
            lock.chmod(mode)
        self.assertEqual(result.returncode, 2, result.stderr)
        for message in ("命令已执行", "退出码 7", "未记录"):
            self.assertIn(message, result.stderr)
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        self.assertEqual(checkpoint.read_bytes(), original)

    def test_first_save_requires_goal_and_next(self):
        self.assertEqual(self.relay("save", "--goal", "x").returncode, 2)
        self.assertFalse((self.root / ".agent-relay").exists())

    def test_resume_json_reports_self_reported_and_stale_evidence(self):
        self.save()
        self.assertEqual(self.relay("record", "--", sys.executable, "-c", "import sys; sys.exit(7)").returncode, 1)
        result = self.relay("resume", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["self_reported"]["goal"], "完成任务")
        self.assertEqual(data["records"][0]["exit_code"], 7)
        self.assertTrue(data["records"][0]["current"])
        self.assertFalse(data["git"]["drifted"])
        (self.root / "新文件.txt").write_text("变化", encoding="utf-8")
        data = json.loads(self.relay("resume", "--json").stdout)
        self.assertTrue(data["git"]["drifted"])
        self.assertEqual(data["git"]["changed_files"], ["新文件.txt"])
        self.assertFalse(data["records"][0]["current"])

    def test_matching_record_requires_explicit_false_in_all_views(self):
        from relay.ui import render

        self.save()
        self.assertEqual(self.relay("record", "--", sys.executable, "-c", "pass").returncode, 0)
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        saved = data["records"][0]
        for flag, current in ((False, True), (True, False), (None, False), ("missing", False)):
            with self.subTest(flag=flag):
                if flag == "missing":
                    saved.pop("changed_during_run")
                else:
                    saved["changed_during_run"] = flag
                checkpoint = json.dumps(data)
                path.write_text(checkpoint, encoding="utf-8")

                result = self.relay("resume", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                record = json.loads(result.stdout)["records"][0]
                self.assertIs(record["current"], current)
                self.assertIs(record["changed_during_run"], saved.get("changed_during_run"))
                self.assertEqual(record["exit_code"], 0)

                text = self.relay("resume")
                self.assertEqual(text.returncode, 0, text.stderr)
                for view, output in (("text", text.stdout), ("web", render(self.root, "test"))):
                    with self.subTest(view=view):
                        self.assertIn("退出码 0", output)
                        self.assertEqual("对应当前快照" in output, current)
                        self.assertEqual("可能过期" in output, not current)
                self.assertEqual(path.read_text(encoding="utf-8"), checkpoint)

    def test_resume_json_rejects_invalid_exit_code_and_reports_mutation(self):
        self.save()
        self.assertEqual(self.relay("record", "--", sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('x')").returncode, 0)
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertFalse(json.loads(self.relay("resume", "--json").stdout)["records"][0]["current"])
        for invalid in (float("inf"), False, "0"):
            data["records"][0]["exit_code"] = invalid
            path.write_text(json.dumps(data), encoding="utf-8")
            result = self.relay("resume", "--json")
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_launcher_works_from_another_repository(self):
        p = subprocess.run(["cmd.exe", "/d", "/c", str(PROJECT / "relay.cmd"), "save", "--goal", "demo", "--next", "continue"],
                           cwd=self.root, env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())


if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT))
    unittest.main()
