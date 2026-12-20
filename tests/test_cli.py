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

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    def relay(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-B", "-m", "relay", *args], cwd=cwd or self.root, env=self.env,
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

    def test_same_unittest_command_at_root_and_here(self):
        pkg = self.root / "pkg"
        pkg.mkdir()
        for folder, case, passed in ((self.root, "ok", True), (pkg, "fail", False)):
            (folder / f"test_{case}.py").write_text(
                "import unittest\nclass Check(unittest.TestCase):\n"
                f"    def test_{case}(self):\n        self.assertTrue({passed})\n", encoding="utf-8")
        self.git("add", "test_ok.py", "pkg/test_fail.py")
        self.git("commit", "-qm", "two test suites")
        self.save()
        command = [sys.executable, "-B", "-m", "unittest"]
        for folder, options, directory, code in ((self.root, [], ".", 0), (pkg, ["--here"], "pkg", 1)):
            direct = subprocess.run(command, cwd=folder, env=self.env, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(direct.returncode, code, direct.stderr)
            self.assertIn("Ran 1 test", direct.stderr)
            result = self.relay("record", *options, "--", *command, cwd=pkg)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertIn("Ran 1 test", result.stderr)
            self.assertTrue(result.stderr.startswith(f"执行目录：{directory}"), result.stderr)
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        before = checkpoint.read_bytes()
        records = json.loads(before)["records"]
        self.assertEqual([(r["command"], r["cwd"], r["exit_code"]) for r in records],
                         [(command, ".", 0), (command, "pkg", 1)])
        self.assertFalse((pkg / ".agent-relay").exists())
        result = self.relay("resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("退出码 0；对应当前快照；执行目录：.（仓库根目录）", result.stdout)
        self.assertIn("退出码 1；对应当前快照；执行目录：pkg", result.stdout)
        self.assertEqual(checkpoint.read_bytes(), before)

    def test_here_preserves_arguments_and_checks_changes_outside_cwd(self):
        folder = self.root / "项目 A" / "a & b's"
        folder.mkdir(parents=True)
        self.save()
        command = [sys.executable, "-B", "-c",
                   "import sys, json; from pathlib import Path; "
                   "print(json.dumps([str(Path.cwd()), *sys.argv[1:]])); "
                   "Path(sys.argv[1]).write_text('changed'); sys.exit(7)",
                   str(self.root / "app.py"), "--here", "--", "中文 参数", "*"]
        result = self.relay("record", "--here", "--", *command, cwd=folder)
        self.assertEqual(result.returncode, 1, result.stderr)
        output = json.loads(result.stdout.splitlines()[0])
        self.assertEqual(Path(output[0]), folder.resolve())
        self.assertEqual(output[1:], command[4:])
        data = json.loads((self.root / ".agent-relay" / "checkpoint.json").read_bytes())
        record, = data["records"]
        self.assertEqual(record["command"], command)
        self.assertEqual(record["cwd"], "项目 A/a & b's")
        self.assertEqual(record["exit_code"], 7)
        self.assertTrue(record["changed_during_run"])
        result = self.relay("resume")
        self.assertIn("文件变化：app.py", result.stdout)
        self.assertIn("执行目录：项目 A/a & b's", result.stdout)

    def test_root_and_legacy_records_are_read_only_from_subdirectory(self):
        pkg = self.root / "viewer"
        pkg.mkdir()
        self.save()
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        runs = checkpoint.parent / "runs"
        command = [sys.executable, "-B", "-c",
                   "import sys; from pathlib import Path; Path(sys.argv[1]).open('a').write('x')", str(runs), "--here"]
        for folder, options in ((pkg, []), (self.root, ["--here"])):
            result = self.relay("record", *options, "--", *command, cwd=folder)
            self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(checkpoint.read_bytes())
        self.assertEqual([rec["cwd"] for rec in data["records"]], [".", "."])
        del data["records"][0]["cwd"]
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
        before = checkpoint.read_bytes()
        result = self.relay("resume", cwd=pkg)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("执行目录：.（旧版固定在仓库根目录执行）", result.stdout)
        self.assertIn("执行目录：.（仓库根目录）", result.stdout)
        self.assertNotIn("执行目录：viewer", result.stdout)
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertEqual(runs.read_text(), "xx")

    def test_here_rejects_path_argument_and_caller_outside_work_tree(self):
        self.save()
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        before = checkpoint.read_bytes()
        marker = self.root / "ran"
        command = [sys.executable, "-B", "-c", "import sys; from pathlib import Path; Path(sys.argv[1]).touch()", str(marker)]
        self.assertEqual(self.relay("record", "--here=..", "--", *command).returncode, 2)
        self.env.update(GIT_DIR=str(self.root / ".git"), GIT_WORK_TREE=str(self.root))
        with tempfile.TemporaryDirectory() as outside:
            result = self.relay("record", "--here", "--", *command, cwd=outside)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--here 只能在当前 Git 仓库内使用", result.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(checkpoint.read_bytes(), before)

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
