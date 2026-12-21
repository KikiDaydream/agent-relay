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
        data_path = self.root / ".agent-relay" / "checkpoint.json"
        self.assertEqual(json.loads(data_path.read_text(encoding="utf-8"))["records"], [])
        data_path.write_text("not json", encoding="utf-8")
        self.assertEqual(self.relay("save", "--goal", "x", "--next", "y").returncode, 2)
        self.assertEqual(data_path.read_text(encoding="utf-8"), "not json")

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

    def test_checks_keep_latest_failure_without_replaying_or_rewriting(self):
        self.save()
        folder = self.root / ".agent-relay"
        checkpoint = folder / "checkpoint.json"
        counter = folder / "runs"
        script = ("from pathlib import Path; import sys; p = Path('.agent-relay/runs'); "
                  "n = p.write_bytes((p.read_bytes() if p.exists() else b'') + b'x'); "
                  "sys.exit(0 if n == 1 else 7)")
        command = [sys.executable, "-B", "-c", script]
        for code in (0, 1):
            proc = self.relay("record", "--", *command)
            self.assertEqual(proc.returncode, code, proc.stderr)
        before = checkpoint.read_bytes()
        mtime = checkpoint.stat().st_mtime_ns
        result = self.relay("checks", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        check, = json.loads(result.stdout)["latest_checks"]
        self.assertEqual((check["command"], check["cwd"], check["exit_code"]), (command, ".", 7))
        self.assertIs(check["current"], True)
        text = self.relay("checks")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("退出码 7", text.stdout)
        self.assertNotIn("退出码 0", text.stdout)
        history = json.loads(self.relay("resume", "--json").stdout)["records"]
        self.assertEqual([record["exit_code"] for record in history], [0, 7])
        self.assertEqual(counter.read_bytes(), b"xx")
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertEqual(checkpoint.stat().st_mtime_ns, mtime)

    def test_checks_keep_literal_directory_names_and_argv(self):
        self.save()
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        command = ["run", "a b", "", r"x\y"]
        record = {"command": command, "exit_code": 0, "recorded_at": data["saved_at"]}
        names = [r"a\b", "a/b", "c:dir", "C:dir", r"a\b/pkg", r"a/b\pkg"]
        data["records"] = [dict(record, cwd=name) for name in names]
        data["records"].append(dict(record, cwd=r"a\b", exit_code=7))
        path.write_text(json.dumps(data), encoding="utf-8")
        result = self.relay("checks", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        latest = json.loads(result.stdout)["latest_checks"]
        self.assertEqual([item["cwd"] for item in latest], [names[0], *reversed(names[1:])])
        self.assertEqual([item["exit_code"] for item in latest], [7, 0, 0, 0, 0, 0])
        self.assertTrue(all(item["command"] == command for item in latest))

        # A malformed older row must not leave partial output from later groups.
        data["records"][1]["cwd"] = r"pkg/..\outside"
        path.write_text(json.dumps(data), encoding="utf-8")
        rejected = self.relay("checks", "--json")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("第 2 条命令记录", rejected.stderr)
        self.assertEqual(rejected.stdout, "")

    def test_checks_distinguish_final_line_feed_from_parent_component(self):
        self.save()
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        cwd = "pkg/..\n"
        record = {"command": ["run"], "cwd": cwd, "exit_code": 7, "recorded_at": data["saved_at"]}
        data["records"] = [record]
        path.write_text(json.dumps(data), encoding="utf-8")

        result = self.relay("checks", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        check, = json.loads(result.stdout)["latest_checks"]
        self.assertEqual(check["cwd"], cwd)
        text = self.relay("checks")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertEqual(len(text.stdout.splitlines()), 2)
        self.assertIn(r"'pkg/..\n'", text.stdout)

        for invalid in ("pkg/..", r"pkg\..", r"pkg/..\n"):
            with self.subTest(cwd=invalid):
                record["cwd"] = invalid
                path.write_text(json.dumps(data), encoding="utf-8")
                rejected = self.relay("checks", "--json")
                self.assertEqual(rejected.returncode, 2)
                self.assertIn("第 1 条命令记录", rejected.stderr)
                self.assertEqual(rejected.stdout, "")

    def test_checks_empty_history_and_invalid_directory(self):
        self.save()
        self.assertIn("测试状态未知", self.relay("checks").stdout)
        self.assertEqual(json.loads(self.relay("checks", "--json").stdout)["latest_checks"], [])
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        record = {"command": ["check"], "exit_code": 0, "recorded_at": data["saved_at"]}
        data["records"] = [record, dict(record, cwd=None, exit_code=1), dict(record, cwd="pkg")]
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_bytes()
        for options in ((), ("--json",)):
            result = self.relay("checks", *options)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("第 2 条命令记录", result.stderr)
            self.assertIn("cwd", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_launcher_works_from_another_repository(self):
        p = subprocess.run(["cmd.exe", "/d", "/c", str(PROJECT / "relay.cmd"), "save", "--goal", "demo", "--next", "continue"],
                           cwd=self.root, env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())


if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT))
    unittest.main()
