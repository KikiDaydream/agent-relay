import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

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

    def read_for_edit(self):
        result = self.relay("read")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout, parse_constant=self.fail)

    def test_two_clients_cannot_overwrite_a_newer_save_with_an_old_revision(self):
        self.save()
        path = self.root / ".agent-relay" / "checkpoint.json"
        first, second = self.read_for_edit(), self.read_for_edit()
        self.assertEqual(first, second)
        self.assertEqual(first["revision"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(first["self_reported"], {"goal": "完成任务", "next_action": "修复失败",
                                                  "done": ["已修改代码"], "blockers": ["测试失败"]})
        saved = self.relay("save", "--if-revision", first["revision"], "--goal", "新目标")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        winner = path.read_bytes()
        rejected = self.relay("save", "--if-revision", second["revision"], "--goal", "旧草稿")
        self.assertEqual(rejected.returncode, 3, rejected.stderr)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("relay read", rejected.stderr)
        self.assertEqual(path.read_bytes(), winner)
        current = self.read_for_edit()
        self.assertEqual(current["self_reported"]["goal"], "新目标")
        retry = self.relay("save", "--if-revision", current["revision"], "--next", "复查")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        expected = dict(first["self_reported"], goal="新目标", next_action="复查")
        self.assertEqual(self.read_for_edit()["self_reported"], expected)

    def test_missing_revision_only_creates_once_and_deleted_record_conflicts(self):
        folder = self.root / ".agent-relay"
        path = folder / "checkpoint.json"
        self.assertEqual(self.read_for_edit(), {"revision": "missing", "self_reported": None})
        self.assertEqual(self.relay("save", "--if-revision", "missing", "--goal", "A").returncode, 2)
        self.assertFalse(folder.exists())
        args = ("save", "--if-revision", "missing", "--next", "继续", "--goal")
        self.assertEqual(self.relay(*args, "A").returncode, 0)
        original = path.read_bytes()
        self.assertEqual(self.relay(*args, "B").returncode, 3)
        self.assertEqual(path.read_bytes(), original)
        revision = self.read_for_edit()["revision"]
        path.unlink()
        self.assertEqual(self.relay("save", "--if-revision", revision, "--next", "复查").returncode, 3)
        self.assertFalse(path.exists())

    def test_read_uses_one_version_even_when_another_client_saves_before_output(self):
        from relay import cli

        self.save()
        path = cli.path_for(self.root)
        path.with_suffix(".lock").unlink()
        original = b"  " + path.read_bytes()
        path.write_bytes(original)
        load = cli.load_versioned

        def update_after_read(*args, **kwargs):
            result = load(*args, **kwargs)
            self.assertFalse(path.with_suffix(".lock").exists())
            self.assertEqual(self.relay("save", "--goal", "新目标").returncode, 0)
            return result

        with (
            patch.object(cli, "load_versioned", side_effect=update_after_read) as read,
            patch("sys.stdout", new_callable=StringIO) as out,
        ):
            self.assertEqual(cli.read(self.root), 0)
        read.assert_called_once()
        result = json.loads(out.getvalue())
        self.assertEqual(result["self_reported"]["goal"], "完成任务")
        self.assertEqual(result["revision"], hashlib.sha256(original).hexdigest())
        self.assertEqual(self.read_for_edit()["self_reported"]["goal"], "新目标")

    def test_condition_is_rechecked_under_lock_after_record(self):
        from relay import cli

        self.save()
        revision = self.read_for_edit()["revision"]
        lock = cli._locked_checkpoint
        path = cli.path_for(self.root)
        recorded = None

        def record_before_lock(root, *, read_only=False):
            nonlocal recorded
            if not read_only and recorded is None:
                result = self.relay("record", "--", sys.executable, "-c", "raise SystemExit(3)")
                self.assertEqual(result.returncode, 1, result.stderr)
                recorded = path.read_bytes()
            return lock(root, read_only=read_only)

        with (
            patch.object(cli, "repo_root", return_value=self.root),
            patch.object(cli, "_locked_checkpoint", record_before_lock),
            patch("sys.stderr", new_callable=StringIO),
        ):
            self.assertEqual(cli.main(["save", "--if-revision", revision, "--goal", "旧草稿"]), 3)
        self.assertEqual(path.read_bytes(), recorded)
        self.assertEqual(json.loads(recorded)["records"][0]["exit_code"], 3)

    def test_invalid_revisions_and_damaged_records_produce_no_output_or_write(self):
        self.save()
        path = self.root / ".agent-relay" / "checkpoint.json"
        original = path.read_bytes()
        token = self.read_for_edit()["revision"]
        invalid = ([], [""], ["missing\n"], ["A" * 64], ["a" * 63], ["0" * 65], [token, "--if-revision", token])
        for values in invalid:
            with self.subTest(values=values):
                result = self.relay("save", "--goal", "错误", "--if-revision", *values)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertEqual(path.read_bytes(), original)
        data = json.loads(original)
        for raw in (b"not json", json.dumps(dict(data, goal=None)).encode(),
                    json.dumps(dict(data, blockers=[float("nan")])).encode()):
            with self.subTest(raw=raw[:80]):
                path.write_bytes(raw)
                result = self.relay("read")
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertEqual(path.read_bytes(), raw)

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

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_launcher_works_from_another_repository(self):
        p = subprocess.run(["cmd.exe", "/d", "/c", str(PROJECT / "relay.cmd"), "save", "--goal", "demo", "--next", "continue"],
                           cwd=self.root, env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())


if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT))
    unittest.main()
