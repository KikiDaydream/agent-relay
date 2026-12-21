from contextlib import redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT))

from relay import cli, ui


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

    def views(self):
        path = cli.path_for(self.root)
        before = path.read_bytes(), path.stat().st_mtime_ns
        result = self.relay("resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        page = ui.render(self.root, "token")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        return result.stdout, page

    def test_same_name_tag_does_not_change_branch_or_evidence(self):
        self.git("branch", "-M", "main")
        self.save()
        self.assertEqual(self.relay("record", "--", "git", "symbolic-ref", "--quiet", "HEAD").returncode, 0)
        self.assertEqual(self.relay("record", "--", "git", "tag", "main", "HEAD").returncode, 0)
        data = cli.load(self.root)
        saved = data["snapshot"]
        self.assertEqual(saved["branch_ref"], "refs/heads/main")
        self.assertEqual(cli.snapshot(self.root), saved)
        identity = {k: saved[k] for k in ("branch_ref", "head", "index", "files")}
        payload = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(saved["fingerprint"], hashlib.sha256(payload).hexdigest())
        self.assertIs(data["records"][1]["changed_during_run"], False)
        # Even a different label is not a change to the saved identity.
        self.assertIs(cli.compare_snapshot(self.root, dict(saved, branch="heads/main"))[-1], False)
        text, page = self.views()
        self.assertIn("相对保存时：未发现变化", text)
        self.assertIn("快照一致", page)
        for view in (text, page):
            self.assertNotIn("分支已变化", view)
            self.assertEqual(view.count("退出码 0"), 2)
            self.assertEqual(view.count("对应当前快照"), 2)

    def test_leaving_literal_detached_branch_then_staying_detached(self):
        self.git("switch", "-c", "(detached)")
        self.save()
        command = ("record", "--", "git", "symbolic-ref", "--quiet", "HEAD")
        self.assertEqual(self.relay(*command).returncode, 0)
        before = cli.load(self.root)
        self.assertEqual(before["snapshot"]["branch_ref"], "refs/heads/(detached)")
        self.git("switch", "--detach", "HEAD")
        current = cli.snapshot(self.root)
        self.assertIsNone(current["branch_ref"])
        self.assertEqual(before["snapshot"]["head"], current["head"])
        text, page = self.views()
        self.assertIn("相对保存时：已变化", text)
        self.assertIn("工作区已变化", page)
        for view in (text, page):
            self.assertIn("分支已变化", view)
            self.assertIn("退出码 0", view)
            self.assertIn("可能过期", view)
            self.assertNotIn("对应当前快照", view)

        self.save()
        self.assertEqual(self.relay(*command).returncode, 1)
        self.assertEqual(cli.load(self.root)["records"][0], before["records"][0])
        text, page = self.views()
        self.assertIn("相对保存时：未发现变化", text)
        self.assertIn("快照一致", page)
        for view in (text, page):
            self.assertNotIn("分支已变化", view)
            self.assertIn("退出码 1", view)
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertEqual(view.count("可能过期"), 1)

    def test_switching_branches_at_same_commit_during_record(self):
        self.git("branch", "-M", "start")
        self.save()
        self.assertEqual(self.relay("record", "--", "git", "rev-parse", "HEAD").returncode, 0)
        result = self.relay("record", "--", "git", "switch", "-c", "topic/a&b")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = cli.load(self.root)
        self.assertIs(data["records"][1]["changed_during_run"], True)
        text, page = self.views()
        for view in (text, page):
            self.assertIn("分支已变化", view)
            self.assertNotIn("提交已变化", view)
            self.assertIn("可能过期", view)
            self.assertNotIn("对应当前快照", view)
        self.assertIn("topic/a&b", text)
        self.assertIn("topic/a&amp;b", page)
        self.assertNotIn("topic/a&b", page)
        self.git("switch", "start")
        text, page = self.views()
        self.assertIn("相对保存时：未发现变化", text)
        self.assertIn("快照一致", page)
        for view in (text, page):
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertEqual(view.count("可能过期"), 1)

    def test_whitespace_only_branch_has_a_visible_label(self):
        for name, label in [("\u3000", r"\u3000"), ("\u3000topic\u3000", "\u3000topic\u3000")]:
            with self.subTest(name=name):
                self.git("switch", "-c", name)
                self.save()
                saved = cli.load(self.root)["snapshot"]
                self.assertEqual(saved["branch_ref"], "refs/heads/" + name)
                self.assertEqual(saved["branch"], label)
                text, page = self.views()
                self.assertIn(f"Git：{label} @", text)
                self.assertIn(label, page)
                self.assertIn("快照一致", page)

    def test_git_output_cannot_impersonate_an_encoded_ref(self):
        raw = b"refs/heads/\xff"
        encoded = "hex:" + raw.hex()
        with patch.object(cli, "read_branch_ref", return_value=raw):
            self.assertEqual(cli.snapshot(self.root)["branch_ref"], encoded)
        with patch.object(cli, "read_branch_ref", return_value=encoded.encode("ascii")):
            with self.assertRaisesRegex(cli.RelayError, "symbolic-ref"):
                cli.snapshot(self.root)

    @unittest.skipUnless(os.name == "posix", "raw Git ref bytes require POSIX")
    def test_non_utf8_branch_names_in_git(self):
        self.git("switch", "-c", b"raw-\xff")
        self.save()
        self.assertEqual(self.relay("record", "--", "git", "rev-parse", "HEAD").returncode, 0)
        first = cli.load(self.root)["snapshot"]
        self.assertEqual(first["branch_ref"], "hex:" + b"refs/heads/raw-\xff".hex())
        for view in self.views():
            self.assertIn(r"raw-\xff", view)
            self.assertIn("对应当前快照", view)
        self.git("switch", "-c", b"raw-\xfe")
        for view in self.views():
            self.assertIn(r"raw-\xfe", view)
            self.assertIn("分支已变化", view)
            self.assertIn("可能过期", view)
        self.assertNotEqual(cli.snapshot(self.root)["fingerprint"], first["fingerprint"])

    def test_invalid_branch_reference_is_unknown_unless_other_changes_are_proven(self):
        self.save()
        data = cli.load(self.root)
        saved = data["snapshot"]
        current = saved.copy()
        for ref in (7, False, [], "short", "refs/", "refs/heads/bad name", "refs/heads/.bad",
                    "refs/a/b.lock/c", "refs/a..b", "refs/a@{b", "refs/a//b", "refs/a.", "refs/a\\b",
                    "refs/a\0", "refs/a\udcff", "hex:ff", "hex:zz", "hex:" + b"refs/heads/main".hex()):
            with self.subTest(ref=ref):
                saved["branch_ref"] = ref
                self.assertIsNone(cli.branch_changed(saved, current))
        saved["branch_ref"] = "refs/heads/bad name"
        cli.write(self.root, data)
        text, page = self.views()
        self.assertIn("相对保存时：无法确认", text)
        self.assertIn("无法确认快照", page)
        self.git("commit", "--allow-empty", "-qm", "next")
        text, page = self.views()
        self.assertIn("相对保存时：已变化", text)
        self.assertIn("工作区已变化", page)
        for view in (text, page):
            self.assertIn("提交已变化", view)
            self.assertIn("无法确认保存时的分支身份", view)
            self.assertNotIn("分支已变化", view)

    def test_legacy_short_name_does_not_prove_a_match_or_a_change(self):
        self.git("switch", "--detach", "HEAD")
        self.save()
        self.assertEqual(self.relay("record", "--", sys.executable, "-c", "raise SystemExit(7)").returncode, 1)
        data = cli.load(self.root)
        saved = data["snapshot"]
        del saved["branch_ref"], saved["fingerprint"]
        saved["branch"] = "(detached)"
        payload = json.dumps(saved, sort_keys=True, separators=(",", ":")).encode()
        saved["fingerprint"] = data["records"][0]["fingerprint"] = hashlib.sha256(payload).hexdigest()
        cli.write(self.root, data)
        text, page = self.views()
        self.assertIn("相对保存时：无法确认", text)
        self.assertIn("无法确认快照", page)
        for view in (text, page):
            self.assertIn("无法确认保存时的分支身份", view)
            self.assertNotIn("分支已变化", view)
            self.assertIn("退出码 7", view)
            self.assertNotIn("对应当前快照", view)
        self.assertEqual(self.relay("record", "--", "git", "rev-parse", "HEAD").returncode, 0)
        appended = cli.load(self.root)
        self.assertEqual(appended["snapshot"], saved)
        self.assertEqual(appended["records"][:1], data["records"])
        for view in self.views():
            self.assertIn("无法确认保存时的分支身份", view)
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertEqual(view.count("可能过期"), 1)
        (self.root / "app.py").write_text("changed", encoding="utf-8")
        text, page = self.views()
        self.assertIn("相对保存时：已变化", text)
        self.assertIn("工作区已变化", page)
        self.save()
        self.assertEqual(cli.load(self.root)["records"], appended["records"])

    def test_only_explicit_false_allows_current_evidence(self):
        self.save()
        self.assertEqual(self.relay("record", "--", "git", "rev-parse", "HEAD").returncode, 0)
        data = cli.load(self.root)
        original = data["records"][0].copy()
        del original["changed_during_run"]
        data["records"].extend([original, dict(original, changed_during_run=None), dict(original, changed_during_run=0)])
        cli.write(self.root, data)
        for view in self.views():
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertEqual(view.count("可能过期"), 3)

    def test_unborn_branch_cannot_be_saved(self):
        self.git("init", "-q", "empty")
        self.root /= "empty"
        result = self.relay("save", "--goal", "x", "--next", "y")
        self.assertEqual(result.returncode, 2)
        self.assertIn("初始提交", result.stderr)
        self.assertFalse(cli.path_for(self.root).exists())

    def test_git_symbolic_ref_error_is_not_detachment(self):
        self.save()
        path = cli.path_for(self.root)
        marker = path.parent / "runs"
        command = ["record", "--", sys.executable, "-B", "-c",
                   "with open('.agent-relay/runs', 'a') as f: f.write('x')"]
        self.assertEqual(self.relay(*command).returncode, 0)
        before = path.read_bytes(), path.stat().st_mtime_ns
        run = subprocess.run

        def fail_symbolic_ref(args, **kwargs):
            nonlocal calls
            if "symbolic-ref" in args:
                calls += 1
                if calls == fail_at:
                    args = [*args, "--unsupported-option"]
            return run(args, **kwargs)

        for argv, fail_at in [(["save", "--next", "new"], 1), (["resume"], 1), (command, 1), (command, 2)]:
            with self.subTest(action=argv[0], fail_at=fail_at):
                calls = 0
                with patch.object(cli, "repo_root", return_value=self.root), patch.object(subprocess, "run", fail_symbolic_ref):
                    with redirect_stderr(io.StringIO()) as error:
                        self.assertEqual(cli.main(argv), 2)
                self.assertIn("symbolic-ref", error.getvalue())
                self.assertEqual(calls, fail_at)
                self.assertEqual(marker.read_bytes(), b"xx" if fail_at == 2 else b"x")
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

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

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_launcher_works_from_another_repository(self):
        p = subprocess.run(["cmd.exe", "/d", "/c", str(PROJECT / "relay.cmd"), "save", "--goal", "demo", "--next", "continue"],
                           cwd=self.root, env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())


if __name__ == "__main__":
    unittest.main()
