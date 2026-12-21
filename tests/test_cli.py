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
        self.assertIn("可能过期，执行前后指纹不同，结束指纹与当前匹配", output)

    def test_two_successful_commands_can_have_different_freshness_facts(self):
        from relay.ui import render

        self.save()
        for command in (("git", "diff", "--quiet"), ("git", "checkout", "-q", "--detach", "HEAD")):
            result = self.relay("record", "--", *command)
            self.assertEqual(result.returncode, 0, result.stderr)

        report = json.loads(self.relay("resume", "--json").stdout)
        self.assertEqual(report["git"]["changed_files"], [])
        before, during = report["records"]
        for rec in (before, during):
            self.assertEqual(rec["exit_code"], 0)
            self.assertIs(rec["current"], False)
        self.assertIs(before["changed_during_run"], False)
        self.assertIs(before["fingerprint_matches"], False)
        self.assertIs(during["changed_during_run"], True)
        self.assertIs(during["fingerprint_matches"], True)
        for view in (self.relay("resume").stdout, render(self.root, "test")):
            self.assertIn("执行前后指纹一致，结束指纹与当前不匹配", view)
            self.assertIn("执行前后指纹不同，结束指纹与当前匹配", view)
            self.assertNotIn("执行期间文件变化", view)

        (self.root / "app.py").write_text("changed later", encoding="utf-8")
        self.assertEqual(self.relay("save", "--next", "继续").returncode, 0)
        report = json.loads(self.relay("resume", "--json").stdout)
        self.assertIs(report["git"]["drifted"], False)
        self.assertIs(report["records"][1]["changed_during_run"], True)
        self.assertIs(report["records"][1]["fingerprint_matches"], False)
        self.assertIs(report["records"][1]["current"], False)
        for view in (self.relay("resume").stdout, render(self.root, "test")):
            self.assertIn("执行前后指纹不同，结束指纹与当前不匹配", view)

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
        self.assertIs(data["records"][0]["fingerprint_matches"], True)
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
                self.assertIs(record["fingerprint_matches"], True)
                self.assertEqual(record["exit_code"], 0)

                text = self.relay("resume")
                self.assertEqual(text.returncode, 0, text.stderr)
                for view, output in (("text", text.stdout), ("web", render(self.root, "test"))):
                    with self.subTest(view=view):
                        self.assertIn("退出码 0", output)
                        self.assertEqual("对应当前快照" in output, current)
                        self.assertEqual("可能过期" in output, not current)
                        if flag in (None, "missing"):
                            self.assertIn("执行前后是否变化未知，结束指纹与当前匹配", output)
                self.assertEqual(path.read_text(encoding="utf-8"), checkpoint)

        # Numeric zero is equal to False in Python but is not a boolean marker.
        saved["changed_during_run"] = 0
        path.write_text(json.dumps(data), encoding="utf-8")
        invalid = self.relay("resume", "--json")
        self.assertEqual(invalid.returncode, 2)
        self.assertEqual(invalid.stdout, "")
        for output in (self.relay("resume").stdout, render(self.root, "test")):
            self.assertNotIn("对应当前快照", output)

    def test_missing_or_invalid_fingerprints_are_unknown_without_rewriting_history(self):
        from relay.ui import render

        self.save()
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        rec = {"command": ["git", "diff"], "exit_code": 7, "recorded_at": data["saved_at"],
               "changed_during_run": False}
        data["records"] = [rec] + [dict(rec, fingerprint=value) for value in (None, [], "abc", "g" * 64)]
        checkpoint = json.dumps(data).encode()
        path.write_bytes(checkpoint)

        records = json.loads(self.relay("resume", "--json").stdout)["records"]
        self.assertEqual(len(records), len(data["records"]))
        for record in records:
            self.assertIsNone(record["fingerprint_matches"])
            self.assertIs(record["changed_during_run"], False)
            self.assertIs(record["current"], False)
            self.assertEqual(record["exit_code"], 7)
        for view in (self.relay("resume").stdout, render(self.root, "test")):
            self.assertEqual(view.count("执行前后指纹一致，缺少有效指纹，无法与当前比较"), len(records))
            self.assertNotIn("对应当前快照", view)
        self.assertEqual(path.read_bytes(), checkpoint)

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
