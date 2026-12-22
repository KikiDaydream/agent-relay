from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import errno
import hashlib
import io
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT))

from relay import cli, ui

COUNTING_COMMAND = [sys.executable, "-B", "-c", "with open('runs', 'ab') as f: f.write(b'x')\nraise SystemExit(7)"]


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

    def git(self, *args, check=True, input=None):
        return subprocess.run(["git", "-C", str(self.root), *args], check=check, input=input, capture_output=True)

    def relay(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-B", "-m", "relay", *args], cwd=cwd or self.root, env=self.env,
                              capture_output=True, text=True, encoding=self.env["PYTHONIOENCODING"])

    def save(self):
        p = self.relay("save", "--goal", "完成任务", "--next", "修复失败", "--done", "已修改代码", "--blocker", "测试失败")
        self.assertEqual(p.returncode, 0, p.stderr)

    def assert_doctor(self, checkpoint, git="ok", cwd=None):
        path = (cwd or self.root) / ".agent-relay" / "checkpoint.json"
        if path.is_file():
            before = path.read_bytes(), path.stat().st_mtime_ns
        else:
            before = None
        result = self.relay("doctor", "--json", cwd=cwd)
        if before is not None:
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        healthy = git == "ok" and checkpoint != "error"
        self.assertEqual(result.returncode, 0 if healthy else 1, report)
        self.assertIs(report["healthy"], healthy)
        self.assertEqual([(c["name"], c["status"]) for c in report["checks"]],
                         [("git", git), ("checkpoint", checkpoint)])
        if checkpoint == "skipped":
            self.assertIsNone(report["repository"])
        else:
            self.assertEqual(Path(report["repository"]), self.root.resolve())

    def check_data(self, data, expected="error"):
        path = self.root / ".agent-relay" / "checkpoint.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assert_doctor(expected)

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
        # Even a matching digest cannot make an invalid full ref valid for doctor.
        identity = {k: saved[k] for k in ("branch_ref", "head", "index", "files")}
        saved["fingerprint"] = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.check_data(data)
        text, page = self.views()
        self.assertIn("相对保存时：无法确认", text)
        self.assertIn("无法确认快照", page)
        self.git("commit", "--allow-empty", "-qm", "next")
        changes = json.loads(self.relay("resume", "--json").stdout)["git"]
        self.assertIsNone(changes["branch_changed"])
        self.assertIs(changes["head_changed"], True)
        self.assertIs(changes["drifted"], True)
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
        self.assertEqual(set(saved), {"branch", "head", "index", "files", "fingerprint"})
        self.check_data(data, "ok")
        report = json.loads(self.relay("resume", "--json").stdout)
        self.assertIsNone(report["git"]["branch_changed"])
        self.assertIs(report["git"]["index_changed"], False)
        self.assertIsNone(report["git"]["drifted"])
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
        self.check_data(data)
        invalid = self.relay("resume", "--json")
        self.assertEqual(invalid.returncode, 2)
        self.assertEqual(invalid.stdout, "")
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

    def read_for_edit(self):
        result = self.relay("read")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout, parse_constant=self.fail)

    def test_concurrent_cli_conditional_saves_and_versioned_clear(self):
        self.save()
        run = self.relay("record", "--", sys.executable, "-B", "-c", "raise SystemExit(7)")
        self.assertEqual(run.returncode, 1, run.stderr)
        path = cli.path_for(self.root)
        original = json.loads(path.read_bytes())
        self.assertEqual([r["exit_code"] for r in original["records"]], [7])
        revision = self.read_for_edit()["revision"]
        self.assertEqual(revision, hashlib.sha256(path.read_bytes()).hexdigest())
        start = threading.Barrier(2, timeout=10)

        def edit(goal):
            start.wait()
            return subprocess.run(
                [sys.executable, "-B", "-m", "relay", "save", "--if-revision", revision, "--goal", goal],
                cwd=self.root, env=dict(self.env, PYTHONIOENCODING="ascii:strict"),
                capture_output=True, text=True, encoding="ascii", timeout=30)

        with ThreadPoolExecutor(max_workers=2) as pool:
            clients = {goal: pool.submit(edit, goal) for goal in ("甲", "乙")}
            results = {goal: job.result(timeout=45) for goal, job in clients.items()}
        self.assertCountEqual([p.returncode for p in results.values()], [0, 3], results)
        winner, = [goal for goal, p in results.items() if p.returncode == 0]
        conflict, = [p for p in results.values() if p.returncode == 3]
        self.assertIn("checkpoint.json", results[winner].stdout)
        self.assertEqual(results[winner].stderr, "")
        self.assertEqual(conflict.stdout, "")
        self.assertIn("relay read", conflict.stderr)
        self.assertIn(r"\u672a\u4fdd\u5b58", conflict.stderr)
        self.assertNotIn("Traceback", conflict.stderr)

        def check_bytes(expected):
            raw = path.read_bytes()
            expected = dict(expected, saved_at=json.loads(raw)["saved_at"])
            self.assertEqual(raw, (json.dumps(expected, indent=2, ensure_ascii=False) + "\n").encode())
            token = self.read_for_edit()["revision"]
            self.assertEqual(token, hashlib.sha256(raw).hexdigest())
            return token

        expected = dict(original, goal=winner)
        current = check_bytes(expected)
        self.assertNotEqual(current, revision)
        before = path.read_bytes(), path.stat().st_mtime_ns
        stale = self.relay("save", "--if-revision", revision, "--clear-done", "--clear-blockers")
        self.assertEqual((stale.returncode, stale.stdout), (3, ""))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        for option, field in (("--clear-done", "done_claims"), ("--clear-blockers", "blockers")):
            result = self.relay("save", option, "--if-revision", current)
            self.assertEqual(result.returncode, 0, result.stderr)
            expected[field] = []
            current = check_bytes(expected)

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
        self.env.pop("PYTHONUNBUFFERED", None)
        (self.root / "app.py").write_text("value = 2\n", encoding="utf-8")
        (self.root / "新文件.txt").write_text("保留", encoding="utf-8")
        self.save()
        result = self.relay("record", "--", sys.executable, "-c", "import sys; sys.exit(7)")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "已记录退出码 7。\n")
        self.assertEqual(result.stderr, "")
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
        self.assert_doctor("ok")

    def test_command_mutating_file_does_not_become_fresh_evidence(self):
        self.save()
        result = self.relay("record", "--", sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('changed')")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.relay("resume").stdout
        self.assertIn("文件变化：app.py", output)
        self.assertIn("可能过期，执行前后指纹不同，结束指纹与当前匹配", output)
        self.assert_doctor("ok")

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
        for folder, options, directory, code in ((self.root, [], ".（仓库根目录）", 0), (pkg, ["--here"], "'pkg'", 1)):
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
        self.assertIn("退出码 0；对应当前快照，执行前后指纹一致，结束指纹与当前匹配；执行目录：.（仓库根目录）", result.stdout)
        self.assertIn("退出码 1；对应当前快照，执行前后指纹一致，结束指纹与当前匹配；执行目录：'pkg'", result.stdout)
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
        self.assertTrue(Path(output[0]).samefile(folder), (output[0], folder))
        self.assertEqual(output[1:], command[4:])
        data = json.loads((self.root / ".agent-relay" / "checkpoint.json").read_bytes())
        record, = data["records"]
        self.assertEqual(record["command"], command)
        self.assertEqual(record["cwd"], "项目 A/a & b's")
        self.assertEqual(record["exit_code"], 7)
        self.assertTrue(record["changed_during_run"])
        result = self.relay("resume")
        self.assertIn("文件变化：app.py", result.stdout)
        self.assertIn("执行目录：\"项目 A/a & b's\"", result.stdout)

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
        labels = (".（仓库根目录）", ".（旧版固定在仓库根目录执行）")
        for label in labels:
            folder = self.root / label
            folder.mkdir()
            result = self.relay("record", "--here", "--", *command, cwd=folder)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr.strip(), f"执行目录：'{label}'")
        before = checkpoint.read_bytes()
        self.assertEqual([r.get("cwd") for r in json.loads(before)["records"]], [None, ".", *labels])
        result = self.relay("resume", cwd=pkg)
        self.assertEqual(result.returncode, 0, result.stderr)
        for label in labels:
            self.assertIn(f"执行目录：{label}；", result.stdout)
            self.assertIn(f"执行目录：'{label}'；", result.stdout)
        self.assertNotIn("执行目录：'viewer'", result.stdout)
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertEqual(runs.read_text(), "xxxx")

    def test_gbk_pipe_escapes_only_unencodable_cwd_characters_and_keeps_history(self):
        folder = self.root / "项目 🧪"
        folder.mkdir()
        self.save()
        self.env["PYTHONIOENCODING"] = "gbk"
        command = [sys.executable, "-B", "-c", "pass"]
        result = self.relay("record", "--here", "--", *command, cwd=folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        escaped = r"执行目录：'项目 \U0001f9ea'"
        self.assertIn(escaped, result.stderr)
        later = self.relay("record", "--", *command)
        self.assertEqual(later.returncode, 0, later.stderr)
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        before = checkpoint.read_bytes()
        self.assertIn(folder.name.encode("utf-8"), before)
        self.assertEqual([r["cwd"] for r in json.loads(before)["records"]], [folder.name, "."])
        result = self.relay("resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(escaped, result.stdout)
        self.assertIn("执行目录：.（仓库根目录）", result.stdout)
        self.env["PYTHONIOENCODING"] = "utf-8"
        self.assertIn("执行目录：'项目 🧪'", self.relay("resume", cwd=folder).stdout)
        self.assertEqual(checkpoint.read_bytes(), before)

    @unittest.skipUnless(sys.platform == "linux", "Linux C locale with ASCII filesystem encoding")
    def test_here_rejects_unwritable_cwd_before_launch(self):
        folder = self.root / "中文"
        folder.mkdir()
        self.save()
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        runs = checkpoint.parent / "runs"
        command = [sys.executable, "-B", "-c", "import sys; open(sys.argv[1], 'a').write('x')", str(runs)]
        self.env.update(LC_ALL="C", PYTHONCOERCECLOCALE="0", PYTHONUTF8="0")
        default = self.relay("record", "--", *command, cwd=folder)
        self.assertEqual(default.returncode, 0, default.stderr)
        before = checkpoint.read_bytes()
        result = self.relay("record", "--here", "--", *command, cwd=folder)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("执行目录无法以 UTF-8 写入", result.stderr)
        self.assertEqual(runs.read_text(), "x")
        self.assertEqual(checkpoint.read_bytes(), before)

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

    def assert_move_rejected(self, caller, move, *, at_launch=False):
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        before = checkpoint.read_bytes()
        command = [sys.executable, "-B", "-c", "from pathlib import Path; Path('ran').touch()"]
        real_snapshot, real_popen = cli.snapshot, subprocess.Popen
        launches = []

        def snapshot(root):
            result = real_snapshot(root)
            if not at_launch and not launches:
                move()
            return result

        def launch(argv, **kwargs):
            if argv == command:
                launches.append(argv)
                if at_launch:
                    move()
            return real_popen(argv, **kwargs)

        previous = Path.cwd()
        errors = io.StringIO()
        try:
            os.chdir(caller)
            with patch.object(cli, "snapshot", snapshot), patch.object(subprocess, "Popen", launch), redirect_stderr(errors):
                code = cli.main(["record", "--here", "--", *command])
        finally:
            os.chdir(previous)
        self.assertEqual(code, 2, errors.getvalue())
        self.assertIn("命令已执行（退出码 0）" if at_launch else "未启动命令", errors.getvalue())
        self.assertEqual(launches, [command] if at_launch else [])
        self.assertEqual(checkpoint.read_bytes(), before)

    def test_here_checks_both_directory_identities_even_when_names_match(self):
        job = self.root / "job"
        job.mkdir()
        self.save()
        with tempfile.TemporaryDirectory() as backup:
            def replace_caller():
                os.chdir(backup)
                job.rename(Path(backup) / "old-job")
                job.mkdir()
                os.chdir(job)

            def replace_root():
                os.chdir(backup)
                old = self.root.rename(Path(backup) / "old-root")
                self.root.mkdir()
                for entry in list(old.iterdir()):
                    entry.rename(self.root / entry.name)
                os.chdir(job)

            self.assert_move_rejected(job, replace_caller)
            self.assert_move_rejected(job, replace_root)

    def test_here_reports_execution_when_root_moves_during_final_snapshot(self):
        job = self.root / "job"
        job.mkdir()
        self.save()
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        before = checkpoint.read_bytes()
        previous = Path.cwd()
        real_snapshot = cli.snapshot
        for phase in ("first", "final", "final_return"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                moved = Path(folder) / "moved"
                runs = Path(folder) / "runs"
                command = [sys.executable, "-B", "-c",
                           "import sys; open(sys.argv[1], 'a').write('x'); sys.exit(7)", str(runs)]
                calls = 0
                failures = []

                def snapshot(root):
                    nonlocal calls
                    calls += 1
                    if calls != (1 if phase == "first" else 2):
                        return real_snapshot(root)
                    if phase == "final_return":
                        result = real_snapshot(root)
                    # Windows holds the current directory open during a rename.
                    if os.name == "nt":
                        os.chdir(folder)
                    self.root.rename(moved)
                    if os.name == "nt":
                        os.chdir(moved / "job")
                    if phase == "final_return":
                        return result
                    try:
                        return real_snapshot(root)
                    except cli.RelayError as exc:
                        failures.append(str(exc))
                        raise

                errors = io.StringIO()
                try:
                    os.chdir(job)
                    with patch.object(cli, "snapshot", snapshot), redirect_stderr(errors):
                        code = cli.main(["record", "--here", "--", *command])
                finally:
                    os.chdir(previous)
                    if moved.exists():
                        moved.rename(self.root)
                message = errors.getvalue()
                self.assertEqual(code, 2, message)
                self.assertEqual(checkpoint.read_bytes(), before)
                if phase != "final_return":
                    self.assertEqual(len(failures), 1, message)
                    self.assertIn(failures[0], message)
                if phase == "first":
                    self.assertFalse(runs.exists())
                    self.assertNotIn("命令已执行", message)
                else:
                    self.assertEqual(runs.read_bytes(), b"x")
                    self.assertEqual(message.count("命令已执行（退出码 7）"), 1, message)
                    for text in ("仓库根目录已变化", "未记录结果", "勿直接重跑"):
                        self.assertIn(text, message)

    @unittest.skipUnless(os.name == "posix", "Rename the process working directory")
    def test_here_resolves_internal_alias_and_never_reenters_swapped_path(self):
        job = self.root / "pkg" / "job"
        job.mkdir(parents=True)
        alias = self.root / "alias"
        alias.symlink_to(job, target_is_directory=True)
        self.save()
        result = self.relay("record", "--here", "--", sys.executable, "-B", "-c",
                            "from pathlib import Path; print(Path.cwd())", cwd=alias)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.splitlines()[0]), job.resolve())
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        self.assertEqual(json.loads(checkpoint.read_bytes())["records"][0]["cwd"], "pkg/job")
        old = job.with_name("old")
        with tempfile.TemporaryDirectory() as outside:
            moved = Path(outside) / "moved"
            self.assert_move_rejected(alias, lambda: job.rename(moved))
            self.assertFalse((moved / "ran").exists())
            moved.rename(job)

            def swap():
                job.rename(old)
                job.symlink_to(outside, target_is_directory=True)

            self.assert_move_rejected(alias, swap)
            self.assertFalse((old / "ran").exists())
            self.assertFalse((Path(outside) / "ran").exists())
            job.unlink()
            old.rename(job)
            # After the final check, inheritance still keeps the child in the original directory.
            self.assert_move_rejected(alias, swap, at_launch=True)
            self.assertTrue((old / "ran").exists())
            self.assertFalse((Path(outside) / "ran").exists())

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

    def test_return_to_intent_and_stage_during_record(self):
        (self.root / "empty").touch()
        self.git("add", "--", "empty")
        self.save()
        self.git("reset", "-q", "--", "empty")
        self.git("add", "-N", "--", "empty")
        self.assertIn("暂存区已变化", self.relay("resume").stdout)
        result = self.relay("record", "--", "git", "add", "--", "empty")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.relay("resume").stdout
        self.assertIn("未发现变化", output)
        self.assertIn("退出码 0；可能过期", output)
        self.assertNotIn("对应当前快照", output)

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

    def test_staging_between_index_read_and_comparison_cannot_recreate_intent(self):
        (self.root / "empty").touch()
        self.git("add", "-N", "--", "empty")
        self.save()
        check = ("diff", "--cached", "--quiet", "--", "empty")
        self.assertEqual(self.relay("record", "--", "git", *check).returncode, 0)
        path = cli.path_for(self.root)
        original = path.read_bytes()
        intent = json.loads(original)["snapshot"]["index"]
        git = cli.git

        for split in (False, True):
            with self.subTest(split=split):
                self.git("reset", "-q", "--", "empty")
                if split:
                    self.git("update-index", "--split-index")
                before = cli.snapshot(self.root)["index"]
                self.assertNotEqual(before, intent)
                reads = []

                def interleave(root, *args, **kwargs):
                    result = git(root, *args, **kwargs)
                    if "ls-files" in args:
                        reads.append(args)
                        self.git("add", "--", "empty")
                        if split:
                            self.git("reset", "-q", "--", "empty")
                    return result

                output = io.StringIO()
                with patch.object(cli, "git", interleave), redirect_stdout(output):
                    self.assertEqual(cli.resume(self.root), 0)
                self.assertEqual(len(reads), 1)
                self.assertIn("暂存区已变化", output.getvalue())
                self.assertIn("退出码 0；可能过期", output.getvalue())
                self.assertNotIn("对应当前快照", output.getvalue())
                after = cli.snapshot(self.root)["index"]
                self.assertNotEqual(after, intent)
                self.assertEqual(before == after, split)
                self.assertEqual(self.git(*check, check=False).returncode, 0 if split else 1)
                self.assertEqual(path.read_bytes(), original)

    def check_isolated_save(self, reader, writer, scratch):
        # A fresh interpreter must not probe the default temp directory. On
        # older Relay versions the first pause catches CPython deleting 'blat'.
        child = """
import sys, tempfile
assert tempfile.tempdir is None
def pause(event, args):
    if event == 'os.remove' or (event == 'subprocess.Popen' and '--others' in args[1]):
        print(event, flush=True)
        assert sys.stdin.readline().strip() == 'go'
sys.addaudithook(pause)
from relay.cli import main
rc = main(['save', '--goal', 'demo', '--next', 'verify'])
assert tempfile.tempdir is None
sys.exit(rc)
"""
        env = dict(self.env, TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch))
        clean = cli.snapshot(reader)
        with subprocess.Popen([sys.executable, "-B", "-c", child], cwd=reader, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                event = proc.stdout.readline().strip()
                # Run real Git while the first snapshot is paused, before it
                # has a chance to clean up any probe or index copy.
                other = cli.snapshot(reader)
                visible = cli.git(writer, "ls-files", "--others", "-z")
                cli.git(writer, "add", "-A")
                staged = cli.git(writer, "diff", "--cached", "--name-only", "-z")
            finally:
                _, error = proc.communicate(b"go\ngo\n", timeout=60)
        self.assertEqual(staged, b"")
        self.assertEqual(visible, b"")
        self.assertEqual(event, b"subprocess.Popen", error)
        self.assertEqual(proc.returncode, 0, error)
        self.assertEqual(other, clean)
        self.assertEqual(json.loads(cli.path_for(reader).read_bytes())["snapshot"], clean)
        self.assertEqual(cli.git(writer, "diff", "--cached", "--name-only", "-z"), b"")
        self.assertFalse(list(scratch.iterdir()))

    def test_index_copy_and_first_temp_probe_are_invisible_to_git_add(self):
        scratch = self.root / "local-temp"
        scratch.mkdir()
        self.check_isolated_save(self.root, self.root, scratch)

    def check_alias(self, outbound, use_target=False):
        with tempfile.TemporaryDirectory() as outside, ExitStack() as cleanup:
            scratch = self.root / "local-temp"
            alias, target = (scratch, Path(outside)) if outbound else (Path(outside) / "redirected", scratch)
            target.mkdir(exist_ok=True)
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(target), str(alias))
                cleanup.callback(alias.rmdir)
            else:
                alias.symlink_to(target, target_is_directory=True)
                cleanup.callback(alias.unlink)
                if outbound:
                    self.git("add", "--", alias.name)
                    self.git("commit", "-qm", "track the symlink itself")
            self.assertTrue(alias.samefile(target))
            folder = target if use_target else alias
            self.check_isolated_save(self.root, self.root, folder)
            self.env.update(TMPDIR=str(folder), TMP=str(folder), TEMP=str(folder))
            before = self.relay("resume")
            self.assertEqual(before.returncode, 0, before.stderr)
            self.assertIn("未发现变化", before.stdout)
            self.assertEqual(self.relay("resume").stdout, before.stdout)
            result = self.relay("record", "--", "git", "diff", "--cached", "--quiet", "--", "empty")
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(cli.path_for(self.root).read_bytes())["records"][0]
            self.assertEqual(record["exit_code"], 0)
            self.assertIs(record["changed_during_run"], False)

    def test_index_copy_external_alias_to_worktree(self):
        self.check_alias(outbound=False)

    def test_index_copy_worktree_alias_to_external_directory(self):
        self.check_alias(outbound=True)

    def test_index_copy_external_target_of_worktree_alias(self):
        self.check_alias(outbound=True, use_target=True)

    def check_other_worktree(self, read_linked):
        with tempfile.TemporaryDirectory() as parent:
            linked = Path(parent) / "linked"
            self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
            self.assertTrue((linked / ".git").is_file())
            reader, writer = (linked, self.root) if read_linked else (self.root, linked)
            scratch = writer / "local-temp"
            scratch.mkdir()
            self.check_isolated_save(reader, writer, scratch)

    def test_index_copy_from_linked_worktree_is_invisible_to_main(self):
        self.check_other_worktree(read_linked=True)

    def test_index_copy_from_main_is_invisible_to_linked_worktree(self):
        self.check_other_worktree(read_linked=False)

    def test_index_copy_not_needed_for_alternate_split_index(self):
        with tempfile.TemporaryDirectory() as parent:
            linked = Path(parent) / "linked"
            self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
            alternate = Path(parent) / "alternate index"
            with patch.dict(os.environ, GIT_INDEX_FILE=str(alternate)):
                cli.git(linked, "read-tree", "HEAD")
                cli.git(linked, "update-index", "--split-index")
                (linked / "empty").touch()
                cli.git(linked, "add", "-N", "--", "empty")
                original = alternate.read_bytes()
                intent = cli.snapshot(linked)
                self.assertEqual(alternate.read_bytes(), original)
                cli.git(linked, "add", "--", "empty")
                self.assertNotEqual(cli.snapshot(linked)["index"], intent["index"])

    def test_index_copy_not_needed_even_with_visible_or_read_only_admin(self):
        nested = self.root / "nested"
        nested.mkdir()
        admin = nested / "metadata"
        cli.git(nested, "init", "-q", "--separate-git-dir", str(admin))
        self.assertIn(b"metadata/HEAD", cli.git(nested, "ls-files", "--others", "-z").split(b"\0"))
        original = (self.root / ".git" / "index").read_bytes()
        clean = cli.snapshot(self.root)
        with patch.object(tempfile, "gettempdir", side_effect=AssertionError("unexpected probe")), \
             patch.object(tempfile, "TemporaryDirectory", side_effect=PermissionError("read-only")):
            self.assertEqual(cli.snapshot(self.root), clean)
            self.assertIn("metadata/HEAD", cli.read_index(nested)[0])
        self.assertEqual((self.root / ".git" / "index").read_bytes(), original)

    def test_stage_mode_object_gitlink_and_raw_paths_are_distinct(self):
        name = "-中文 空格" if os.name == "nt" else "-中文 空格\t换\n行"
        (self.root / name).touch()
        self.git("add", "-N", "--", name)
        indexes = [cli.snapshot(self.root)["index"]]
        self.git("add", "--", name)
        indexes.append(cli.snapshot(self.root)["index"])
        self.git("update-index", "--chmod=+x", "--", name)
        indexes.append(cli.snapshot(self.root)["index"])
        blob = self.git("rev-parse", "HEAD:app.py").stdout.strip()
        self.git("update-index", "--cacheinfo", "100755", blob.decode(), name)
        indexes.append(cli.snapshot(self.root)["index"])
        for stage in (1, 2, 3):
            self.git("update-index", "--force-remove", "--", name)
            entry = b"100644 " + blob + b" %d\t" % stage + os.fsencode(name) + b"\0"
            self.git("update-index", "-z", "--index-info", input=entry)
            indexes.append(cli.snapshot(self.root)["index"])
        head = self.git("rev-parse", "HEAD").stdout.strip().decode()
        self.git("update-index", "--add", "--cacheinfo", "160000", head, "module")
        indexes.append(cli.snapshot(self.root)["index"])
        self.assertEqual(len(indexes), len(set(indexes)))

    def test_snapshot_errors_preserve_checkpoint_and_do_not_run_unverified_commands(self):
        self.save()
        path = cli.path_for(self.root)
        original = path.read_bytes()
        marker = self.root / "ran"
        command = ["record", "--", sys.executable, "-B", "-c", "open('ran', 'w').close()"]
        run = subprocess.run
        for argv, fail_at in [(["save"], 1), (["resume"], 1), (command, 1), (command, 2)]:
            with self.subTest(action=argv[0], fail_at=fail_at):
                calls = 0

                def unsupported(args, **kwargs):
                    nonlocal calls
                    if "--debug" in args:
                        calls += 1
                        if calls == fail_at:
                            args = ["--unsupported-option" if a == "--debug" else a for a in args]
                    return run(args, **kwargs)

                error = io.StringIO()
                with patch.object(cli, "repo_root", return_value=self.root), patch.object(subprocess, "run", unsupported):
                    with redirect_stderr(error):
                        self.assertEqual(cli.main(argv), 2)
                self.assertIn("ls-files", error.getvalue())
                self.assertIn("--debug", error.getvalue())
                self.assertEqual(calls, fail_at)
                self.assertEqual(marker.exists(), fail_at == 2)
                self.assertEqual(path.read_bytes(), original)

    def test_index_debug_format_errors_never_save_partial_or_stage_only_results(self):
        self.save()
        path = cli.path_for(self.root)
        original = path.read_bytes()
        index = self.root / ".git" / "index"
        contents = index.read_bytes()
        raw = self.git("ls-files", "--stage", "-t", "-z", "--debug").stdout
        for broken in (raw[:-1], raw.split(b"\0")[0] + b"\0", raw.replace(b"flags:", b"flags: ?"), raw + b"? extra"):
            with self.subTest(broken=broken), patch.object(cli, "git", return_value=broken):
                with patch.object(cli, "repo_root", return_value=self.root), redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(cli.main(["save", "--next", "新任务"]), 2)
                self.assertIn("--debug", error.getvalue())
                self.assertEqual(index.read_bytes(), contents)
                self.assertEqual(path.read_bytes(), original)

    def test_index_matches_previous_digest_for_intent_conflicts_and_untracked_names(self):
        (self.root / "empty").touch()
        self.git("add", "-N", "--", "empty")
        name = "H name" if os.name == "nt" else "H 100644 a 0\tfile\n  size: 0\tflags: 20000000\n"
        (self.root / name).touch()
        blob = self.git("rev-parse", "HEAD:app.py").stdout.strip()
        entries = b"".join(b"100644 " + blob + b" %d\tconflict\0" % stage for stage in (1, 2, 3))
        self.git("update-index", "-z", "--index-info", input=entries)
        for intent in (True, False):
            if not intent:
                self.git("add", "--", "empty")
            staged = self.git("ls-files", "--stage", "-z").stdout.split(b"\0")[:-1]
            expected = hashlib.sha256(b"index-v2\0")
            for entry in staged:
                expected.update(b"-" if intent and entry.endswith(b"\tempty") else b"+")
                expected.update(entry + b"\0")
            files, index, legacy = cli.read_index(self.root)
            self.assertEqual(files, sorted(["app.py", "empty", "conflict", name]))
            self.assertEqual(index, expected.hexdigest())
            self.assertEqual(legacy, hashlib.sha256(b"\0".join(staged)).hexdigest())

    def test_legacy_empty_file_evidence_is_readable_but_ambiguous(self):
        (self.root / "empty.txt").touch()
        self.git("add", "-N", "--", "empty.txt")
        self.save()
        self.assertEqual(self.relay("record", "--", "git", "diff", "--cached", "--quiet").returncode, 0)
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        # Reproduce the original stage-only digest, which was identical after git add.
        saved = data["snapshot"]
        del saved["branch_ref"], saved["fingerprint"]
        self.assertEqual(set(saved), {"branch", "head", "index", "files"})
        entries = self.git("ls-files", "--stage", "-z").stdout.rstrip(b"\0")
        saved["index"] = hashlib.sha256(entries).hexdigest()
        payload = json.dumps(saved, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
        saved["fingerprint"] = data["records"][0]["fingerprint"] = hashlib.sha256(payload).hexdigest()
        path.write_text(json.dumps(data), encoding="utf-8")

        self.assert_doctor("ok")
        self.git("add", "--", "empty.txt")
        result = self.relay("resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("完成任务", result.stdout)
        report = json.loads(self.relay("resume", "--json").stdout)
        self.assertIsNone(report["git"]["branch_changed"])
        self.assertIsNone(report["git"]["index_changed"])
        self.assertIsNone(report["git"]["drifted"])
        self.assertIs(report["git"]["head_changed"], False)
        self.assertIs(report["records"][0]["current"], False)
        self.assertIn("git diff --cached --quiet: 通过（退出码 0；可能过期", result.stdout)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)

    def test_full_branch_ref_with_stage_only_index_preserves_uncertainty(self):
        # PR 11 recorded the full ref but still hashed the original stage-only output.
        (self.root / "empty").touch()
        self.git("add", "-N", "--", "empty")
        ref = self.git("symbolic-ref", "HEAD").stdout.strip().decode()
        stage = self.git("ls-files", "--stage", "-z").stdout.rstrip(b"\0")
        saved = {"branch_ref": ref, "head": self.git("rev-parse", "HEAD").stdout.strip().decode(),
                 "index": hashlib.sha256(stage).hexdigest(), "files": cli.snapshot(self.root)["files"]}
        raw = json.dumps(saved, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
        saved["fingerprint"] = hashlib.sha256(raw).hexdigest()
        saved["branch"] = ref.removeprefix("refs/heads/")
        path = cli.path_for(self.root)
        path.parent.mkdir()
        record = {"command": [sys.executable, "-B", "-c", "open('.agent-relay/ran', 'w').close()"],
                  "exit_code": 0, "recorded_at": "2026-01-01", "changed_during_run": False,
                  "fingerprint": saved["fingerprint"]}
        self.check_data({"schema_version": 1, "goal": "任务", "next_action": "继续",
                         "snapshot": saved, "records": [record]}, "ok")
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.git("add", "--", "empty")
        self.assertEqual(self.git("ls-files", "--stage", "-z").stdout.rstrip(b"\0"), stage)
        for changed in (False, True):
            if changed:
                self.git("branch", "-m", saved["branch"] + "-renamed")
            result = self.relay("resume", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertIs(report["git"]["branch_changed"], changed)
            self.assertIs(report["git"]["head_changed"], False)
            self.assertIsNone(report["git"]["index_changed"])
            self.assertIs(report["git"]["drifted"], True if changed else None)
            self.assertIs(report["records"][0]["current"], False)
            for view in self.views():
                self.assertIn("旧格式无法确认暂存区", view)
                self.assertNotIn("无法确认保存时的分支身份", view)
                self.assertEqual("分支已变化" in view, changed)
                self.assertNotIn("对应当前快照", view)
                self.assertIn("退出码 0", view)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertFalse(path.with_suffix(".lock").exists())
        self.assertFalse((path.parent / "ran").exists())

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

    def test_interrupted_wait_preserves_observed_exit_and_propagates_interrupt(self):
        self.save()
        checkpoint = cli.path_for(self.root)
        original = checkpoint.read_bytes()
        args = cli.parser().parse_args(["record", "--", *COUNTING_COMMAND])
        wait = subprocess.Popen.wait

        def interrupt_at_exit(proc, *args, **kwargs):
            code = wait(proc, *args, **kwargs)
            if proc.args == COUNTING_COMMAND:
                # Reproduce Ctrl+C after the exit was observed without signalling the test runner.
                raise KeyboardInterrupt
            return code

        errors = io.StringIO()
        with patch.object(subprocess.Popen, "wait", interrupt_at_exit), redirect_stderr(errors):
            with self.assertRaises(KeyboardInterrupt):
                cli.record(self.root, args)
        self.assertIn("命令已执行（退出码 7）", errors.getvalue())
        self.assertIn("未记录结果", errors.getvalue())
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        self.assertEqual(checkpoint.read_bytes(), original)

    def test_cleanup_wait_failure_preserves_original_interrupt(self):
        self.save()
        checkpoint = cli.path_for(self.root)
        original = checkpoint.read_bytes()
        args = cli.parser().parse_args(["record", "--", *COUNTING_COMMAND])
        interrupt = KeyboardInterrupt()
        errors = io.StringIO()
        with patch.object(cli, "snapshot"), patch.object(subprocess, "Popen") as launch, redirect_stderr(errors):
            child = launch.return_value
            child.returncode = None
            child.wait.side_effect = [interrupt, OSError("cleanup wait failed")]
            child.__exit__.side_effect = OSError("context cleanup failed")
            with self.assertRaises(KeyboardInterrupt) as caught:
                cli.record(self.root, args)
        self.assertIs(caught.exception, interrupt)
        launch.assert_called_once()
        child.kill.assert_called_once_with()
        self.assertEqual(child.wait.call_count, 2)
        self.assertTrue(0 < child.wait.call_args.kwargs["timeout"] <= 1)
        self.assertIn("退出码未知", errors.getvalue())
        self.assertIn("未记录结果", errors.getvalue())
        self.assertEqual(checkpoint.read_bytes(), original)

    def test_interrupt_inside_replace_does_not_guess_write_outcome(self):
        self.save()
        args = cli.parser().parse_args(["record", "--", *COUNTING_COMMAND])
        replace = os.replace

        def interrupt_after_replace(src, dst):
            replace(src, dst)
            raise KeyboardInterrupt

        errors = io.StringIO()
        with patch.object(os, "replace", interrupt_after_replace), redirect_stderr(errors):
            with self.assertRaises(KeyboardInterrupt):
                cli.record(self.root, args)
        self.assertIn("退出码 7", errors.getvalue())
        self.assertIn("无法确认结果是否已写入", errors.getvalue())
        self.assertNotIn("未记录结果", errors.getvalue())
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        self.assertEqual([r["exit_code"] for r in cli.load(self.root)["records"]], [7])

    def test_lock_close_error_does_not_mask_interrupt_after_real_replace(self):
        from types import SimpleNamespace

        self.save()
        path = cli.path_for(self.root)
        args = cli.parser().parse_args(["record", "--", *COUNTING_COMMAND])
        interrupt = KeyboardInterrupt("after replace")
        failure = OSError("simulated lock close failure")
        live = set()
        closed = []

        def open_lock(name, *args):
            self.assertEqual(Path(name), path.with_suffix(".lock"))
            fd = os.open(name, *args)
            live.add(fd)
            return fd

        def close_lock(fd):
            # The OS may reuse an integer descriptor between lock acquisitions.
            self.assertIn(fd, live)
            live.remove(fd)
            os.close(fd)
            closed.append(fd)
            if len(closed) >= 2:
                raise failure

        def replace_then_interrupt(src, dst):
            os.replace(src, dst)
            raise interrupt

        # Scope the probe to Relay's locks, leaving subprocess and tempfile alone.
        probe = SimpleNamespace(**vars(os))
        probe.open, probe.close, probe.replace = open_lock, close_lock, replace_then_interrupt
        errors = io.StringIO()
        try:
            with patch.object(cli, "os", probe), redirect_stderr(errors):
                with self.assertRaises((KeyboardInterrupt, cli.RelayError)) as caught:
                    cli.record(self.root, args)
                self.assertEqual(len(closed), 2)
                self.assertFalse(live)
                # A close failure with no active exception must still reach the caller.
                with self.assertRaises(OSError) as normal:
                    cli.load(self.root)
                self.assertIs(normal.exception, failure)
                self.assertEqual(len(closed), 3)
                self.assertFalse(live)
        finally:
            for fd in live:
                os.close(fd)

        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        entry, = json.loads(path.read_bytes())["records"]
        self.assertEqual((entry["command"], entry["exit_code"]), (COUNTING_COMMAND, 7))
        self.assertIs(caught.exception, interrupt)
        message = errors.getvalue()
        self.assertEqual(message.count("命令已执行（退出码 7）"), 1, message)
        self.assertEqual(message.count("无法确认结果是否已写入"), 1, message)
        self.assertNotIn("未记录结果", message)
        self.assertNotIn("结果已记录", message)

    def test_failed_temp_cleanup_preserves_replace_interrupt(self):
        self.save()
        checkpoint = cli.path_for(self.root)
        original = checkpoint.read_bytes()
        args = cli.parser().parse_args(["record", "--", *COUNTING_COMMAND])
        interrupt = KeyboardInterrupt()
        errors = io.StringIO()
        with (patch.object(os, "replace", side_effect=interrupt) as replace,
              patch.object(os, "unlink", side_effect=PermissionError) as unlink,
              redirect_stderr(errors)):
            with self.assertRaises(KeyboardInterrupt) as caught:
                cli.record(self.root, args)
        self.assertIs(caught.exception, interrupt)
        replace.assert_called_once()
        pending = replace.call_args.args[0]
        unlink.assert_called_once_with(pending)
        self.assertEqual(list(checkpoint.parent.glob(".relay-*.tmp")), [Path(pending)])
        self.assertIn("退出码 7", errors.getvalue())
        self.assertIn("无法确认结果是否已写入", errors.getvalue())
        self.assertNotIn("未记录结果", errors.getvalue())
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        self.assertEqual(checkpoint.read_bytes(), original)

    def test_broken_confirmation_pipe_reports_committed_result(self):
        self.check_broken_confirmation_pipe("-u")

    def test_buffered_broken_confirmation_pipe_reports_committed_result(self):
        self.check_broken_confirmation_pipe()

    def check_broken_confirmation_pipe(self, *python_flags):
        self.env.pop("PYTHONUNBUFFERED", None)
        self.save()
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as output:
            result = subprocess.run(
                [sys.executable, "-B", *python_flags, "-m", "relay", "record", "--", *COUNTING_COMMAND],
                cwd=self.root, env=self.env, stdout=output, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", timeout=30,
            )
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        records = cli.load(self.root)["records"]
        self.assertEqual([(r["command"], r["exit_code"]) for r in records], [(COUNTING_COMMAND, 7)])
        self.assertEqual(result.stderr.count("命令已执行（退出码 7）"), 1, result.stderr)
        self.assertEqual(result.stderr.count("结果已记录"), 1, result.stderr)
        self.assertNotIn("未记录", result.stderr)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)

    def test_confirmation_flush_error_preserves_custom_stream_and_history(self):
        self.save()
        previous = self.relay("record", "--", sys.executable, "-c", "pass")
        self.assertEqual(previous.returncode, 0, previous.stderr)
        self.assertEqual(previous.stdout, "已记录退出码 0。\n")
        history = cli.load(self.root)["records"]
        args = cli.parser().parse_args(["record", "--", *COUNTING_COMMAND])
        output = io.StringIO()
        failure = OSError(errno.EINVAL, "invalid argument")
        with redirect_stdout(output), patch.object(output, "flush", side_effect=failure):
            with self.assertRaises(cli.RelayError) as caught:
                cli.record(self.root, args)
            self.assertIs(sys.stdout, output)
        self.assertIs(caught.exception.__cause__, failure)
        self.assertEqual(str(caught.exception).count("结果已记录"), 1)
        self.assertEqual(output.getvalue(), "已记录退出码 7。\n")
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        records = cli.load(self.root)["records"]
        self.assertEqual(records[:-1], history)
        self.assertEqual([r["exit_code"] for r in records], [0, 7])

    def test_confirmation_rejects_short_write_without_buffering_a_retry(self):
        output = io.StringIO()
        with redirect_stdout(output), patch.object(output, "write", return_value=1) as write:
            with self.assertRaises(OSError):
                cli._confirm_record(7)
            write.assert_called_once_with("已记录退出码 7。\n")
            self.assertFalse(output.closed)

        raw = io.BytesIO()
        with io.TextIOWrapper(io.BufferedWriter(raw), encoding="ascii", errors="backslashreplace") as out:
            with (patch.object(cli, "sys", stdout=out, __stdout__=out),
                  patch.object(raw, "write", return_value=1) as write):
                with self.assertRaises(OSError):
                    cli._confirm_record(7)
                out.flush()
                write.assert_called_once_with(("已记录退出码 7。" + os.linesep).encode("ascii", "backslashreplace"))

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

    def test_resume_json_and_doctor_preserve_optional_record_cwd(self):
        folder = self.root / "项目 🧪"
        folder.mkdir()
        self.save()
        checkpoint = cli.path_for(self.root)
        runs = checkpoint.parent / "runs"
        command = [sys.executable, "-B", "-c", "import sys; open(sys.argv[1], 'a').write('x')", str(runs)]
        result = self.relay("record", "--here", "--", *command, cwd=folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(checkpoint.read_bytes())
        entry, = data["records"]
        self.assertEqual(entry["cwd"], folder.name)
        legacy = entry.copy()
        del legacy["cwd"]
        data["records"] = [legacy, entry, dict(entry, cwd=".")]
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
        before = checkpoint.read_bytes(), checkpoint.stat().st_mtime_ns
        self.assert_doctor("ok")
        result = self.relay("resume", "--json", cwd=folder)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        old, here, root = json.loads(result.stdout)["records"]
        self.assertNotIn("cwd", old)
        self.assertEqual(here, dict(old, cwd=folder.name))
        self.assertEqual(root, dict(old, cwd="."))
        self.assertIs(here["current"], True)
        self.assertEqual((checkpoint.read_bytes(), checkpoint.stat().st_mtime_ns), before)
        self.assertEqual(runs.read_bytes(), b"x")

    def test_resume_json_rejects_damaged_history_atomically(self):
        self.save()
        path = cli.path_for(self.root)
        data = json.loads(path.read_bytes())
        marker = self.root / "unexpected-rerun"
        command = [sys.executable, "-c", "from pathlib import Path; Path('unexpected-rerun').touch()"]
        first = {"command": [*command, "first"], "recorded_at": "2026-01-01", "exit_code": 0,
                 "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        last = dict(first, command=[*command, "last"], exit_code=7, changed_during_run=None)
        legacy = dict(first, command=[*command, ""])
        del legacy["changed_during_run"]
        for case, middle, reason in (
            ("valid", legacy, None),
            ("null", None, "对象"),
            ("command", dict(first, command="invalid"), "参数"),
            ("recorded_at", dict(first, recorded_at=[]), "时间"),
            ("exit_code", dict(first, exit_code=False), "退出码"),
        ):
            with self.subTest(case=case):
                data["records"] = [first, middle, last]
                path.write_text(json.dumps(data), encoding="utf-8")
                before = path.read_bytes(), path.stat().st_mtime_ns
                result = self.relay("resume", "--json")
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                self.assertFalse(marker.exists())
                self.assertNotIn("Traceback", result.stderr)
                if reason is not None:
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("第 2 条命令记录", result.stderr)
                    self.assertIn(reason, result.stderr)
                    continue
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                records = json.loads(result.stdout)["records"]
                self.assertEqual([r["command"] for r in records], [r["command"] for r in data["records"]])
                self.assertEqual([r["exit_code"] for r in records], [0, 0, 7])
                for rec, current, flag in zip(records, (True, False, False), (False, None, None)):
                    self.assertIs(rec["current"], current)
                    self.assertIs(rec["changed_during_run"], flag)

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

    def test_doctor_reports_missing_and_corrupt_checkpoint_without_modification(self):
        self.assert_doctor("not_created")
        self.assertFalse((self.root / ".agent-relay").exists())
        folder = self.root / ".agent-relay"
        folder.mkdir()
        self.assert_doctor("not_created")
        self.assertEqual(list(folder.iterdir()), [])
        self.save()
        self.assert_doctor("ok")
        for content in ("invalid", "[" * 3500 + "]" * 3500):
            with self.subTest(length=len(content)):
                (folder / "checkpoint.json").write_text(content, encoding="utf-8")
                self.assert_doctor("error")

    def test_doctor_checks_command_evidence(self):
        self.save()
        result = self.relay("record", "--", sys.executable, "-c", "pass", "")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_doctor("ok")
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(checkpoint.read_bytes())
        record = data["records"][0]
        for key in ("changed_during_run", "fingerprint", "exit_code", "command", "recorded_at"):
            with self.subTest(missing=key):
                incomplete = record.copy()
                del incomplete[key]
                self.check_data(dict(data, records=[incomplete]))
        for key, values in {
            "exit_code": [False, True, 0.0, "0"],
            "changed_during_run": [0, None, "false"],
            "fingerprint": ["", "0" * 63, "g" * 64],
            "command": [[], [""], ["python", 123], "python"],
            "recorded_at": [None, ""],
            "duration_seconds": [False, -1, "0"],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.check_data(dict(data, records=[record, {**record, key: value}]))
        del record["duration_seconds"]
        self.check_data(data, "ok")

    def test_doctor_and_resume_agree_on_isolated_record_surrogates(self):
        self.save()
        path = cli.path_for(self.root)
        data = json.loads(path.read_bytes())
        command = [sys.executable, "-B", "-c", "open('ran', 'w').close()", "参数🚀"]
        valid = {"command": command, "recorded_at": "时间🌏", "exit_code": 0,
                 "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        cases = [("valid", "", valid)]
        for ch in ("\ud800", "\udc80"):
            cases.append(("command", ascii(ch), dict(valid, command=[*command[:-1], "bad" + ch])))
            cases.append(("recorded_at", ascii(ch), dict(valid, recorded_at="bad" + ch)))
        for field, code, entry in cases:
            with self.subTest(field=field, code=code):
                path.write_bytes(json.dumps(dict(data, records=[entry]), ensure_ascii=True).encode("ascii"))
                before = path.read_bytes(), path.stat().st_mtime_ns
                result = self.relay("resume", "--json")
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                if field == "valid":
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    record, = json.loads(result.stdout)["records"]
                    self.assertEqual(record["command"], command)
                    self.assertEqual(record["recorded_at"], valid["recorded_at"])
                else:
                    self.assertEqual((result.returncode, result.stdout), (2, ""))
                    self.assertIn("第 1 条命令记录", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                self.assert_doctor("ok" if field == "valid" else "error")
        path.write_bytes(json.dumps(dict(data, records=[entry for _, _, entry in cases])).encode("ascii"))
        for view in self.views():
            self.assertIn("参数🚀", view)
            self.assertIn("时间🌏", view)
            self.assertEqual(view.count("对应当前快照"), 1)
            for number, (field, _, _) in enumerate(cases[1:], start=2):
                reason = "参数" if field == "command" else "时间"
                self.assertIn(f"第 {number} 条命令记录的{reason}无效", view)
        self.assertFalse((self.root / "ran").exists())

    def test_doctor_checks_optional_handoff_fields(self):
        self.save()
        data = json.loads((self.root / ".agent-relay" / "checkpoint.json").read_bytes())
        for key in ("done_claims", "blockers"):
            for value in (None, "text", [123], ["ok", None]):
                with self.subTest(key=key, value=value):
                    self.check_data({**data, key: value})
        self.check_data(dict(data, done_claims=[], blockers=[]), "ok")
        self.check_data(dict(data, done_claims=[""], blockers=["first", "second"]), "ok")
        self.check_data(dict(data, saved_at=None))
        for key in ("done_claims", "blockers", "saved_at"):
            del data[key]
        self.check_data(data, "ok")
        for version in (True, 1.0):
            with self.subTest(version=version):
                self.check_data(dict(data, schema_version=version))

    def test_doctor_validates_saved_snapshot_independently_of_worktree(self):
        self.git("checkout", "-q", "--detach")
        self.git("init", "-q", "nested")
        (self.root / "app.py").unlink()
        self.save()
        data = json.loads((self.root / ".agent-relay" / "checkpoint.json").read_bytes())
        saved = data["snapshot"]
        self.assertEqual(saved["files"]["app.py"]["type"], "missing")
        self.assertEqual(saved["files"]["nested/"]["type"], "other")
        (self.root / "app.py").write_text("restored", encoding="utf-8")
        self.assert_doctor("ok")
        for key, values in {"branch": ["", None], "head": ["", "z" * 40],
                            "index": ["", "z" * 64], "fingerprint": ["", "z" * 64]}.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.check_data(dict(data, snapshot={**saved, key: value}))
        self.check_data(dict(data, snapshot=dict(saved, index="0" * 64)))

    def test_doctor_checks_file_entries_even_with_matching_fingerprint(self):
        self.save()
        data = json.loads((self.root / ".agent-relay" / "checkpoint.json").read_bytes())
        saved = data["snapshot"]
        file = saved["files"]["app.py"]

        for entry in (None, dict(file, sha256=""), dict(file, sha256="0" * 64)):
            with self.subTest(damaged_entry=entry):
                files = {**saved["files"], "app.py": entry}
                self.check_data(dict(data, snapshot=dict(saved, files=files)))

        def check_files(files, expected="error"):
            state = dict(saved, files=files, head="a" * 64)
            del state["fingerprint"]
            identity = {k: state[k] for k in ("branch_ref", "head", "index", "files")}
            payload = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            state["fingerprint"] = hashlib.sha256(payload).hexdigest()
            self.check_data(dict(data, snapshot=state), expected)

        link = {"type": "symlink", "target_hash": "a" * 64}
        check_files({}, "ok")
        check_files({"sub/链接": link, "app.py": file}, "ok")
        for entry in (None, {}, {"type": "unknown"}, dict(file, sha256=""), dict(file, executable=1),
                      {"type": "file", "sha256": "0" * 64}, dict(link, target_hash="x" * 64), {"type": "symlink"}):
            with self.subTest(entry=entry):
                check_files({"app.py": entry})
        names = ["", "/abs", "../app", "dir/../app", "./app", "a//b", "a\0b", ".agent-relay/x"]
        if os.name == "nt":
            names.extend(["C:/abs", r"..\app"])
        for name in names:
            with self.subTest(name=name):
                check_files({name: file})

    def test_doctor_reports_obstructed_paths(self):
        folder = self.root / ".agent-relay"
        folder.write_bytes(b"occupied")
        mtime = folder.stat().st_mtime_ns
        self.assert_doctor("error")
        self.assertEqual((folder.read_bytes(), folder.stat().st_mtime_ns), (b"occupied", mtime))
        folder.unlink()
        checkpoint = folder / "checkpoint.json"
        checkpoint.mkdir(parents=True)
        self.assert_doctor("error")
        self.assertEqual(list(checkpoint.iterdir()), [])

    def test_doctor_reports_unborn_repository(self):
        self.git("checkout", "-q", "--orphan", "unborn")
        self.assert_doctor("not_created", git="error")
        result = self.relay("doctor")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("git: error", result.stdout)
        self.assertIn("checkpoint: not_created", result.stdout)
        self.assertFalse((self.root / ".agent-relay").exists())

    def test_doctor_reports_unavailable_repository_in_both_formats(self):
        with tempfile.TemporaryDirectory() as outside:
            self.env["GIT_CEILING_DIRECTORIES"] = str(Path(outside).parent)
            for cwd in (Path(outside), self.root):
                with self.subTest(cwd=cwd):
                    if cwd == self.root:
                        self.env["PATH"] = str(self.root)
                    self.assert_doctor("skipped", git="error", cwd=cwd)
                    result = self.relay("doctor", cwd=cwd)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("git: error", result.stdout)
                    self.assertIn("checkpoint: skipped", result.stdout)
                    self.assertFalse((cwd / ".agent-relay").exists())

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
        required = self.relay("checks", "--require", "--", *command)
        self.assertEqual(required.returncode, 1, required.stderr)
        self.assertIn("退出码 7", required.stdout)
        history = json.loads(self.relay("resume", "--json").stdout)["records"]
        self.assertEqual([record["exit_code"] for record in history], [0, 7])
        self.assertEqual(counter.read_bytes(), b"xx")
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertEqual(checkpoint.stat().st_mtime_ns, mtime)

    def test_checks_require_matches_exact_argv_and_directory_without_running(self):
        self.save()
        sub = self.root / "pkg"
        sub.mkdir()
        path = cli.path_for(self.root)
        marker = path.parent / "runs"
        script = "import sys; open(sys.argv[1], 'ab').write(b'x')"
        prefix = [sys.executable, "-B", "-c", script, str(marker)]
        suffix = ["--json", "--", ""]
        command = [*prefix, "a b", *suffix]
        original = self.relay("record", "--here", "--", *command, cwd=sub)
        self.assertEqual(original.returncode, 0, original.stderr)
        before = path.read_bytes(), path.stat().st_mtime_ns
        # Same argv at the root, or the same words in separate arguments, does not match.
        options = ["checks", "--json", "--require"]
        root = self.relay(*options, "--", *command, cwd=sub)
        self.assertEqual(root.returncode, 1, root.stderr)
        self.assertEqual(json.loads(root.stdout)["latest_checks"], [])
        missing = self.relay(*options, "--here", "--", *prefix, "a", "b", *suffix, cwd=sub)
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertEqual(json.loads(missing.stdout)["latest_checks"], [])
        match = self.relay(*options, "--here", "--", *command, cwd=sub)
        self.assertEqual(match.returncode, 0, match.stderr)
        entry, = json.loads(match.stdout)["latest_checks"]
        self.assertEqual((entry["command"], entry["cwd"]), (command, "pkg"))
        self.assertIs(entry["current"], True)
        (self.root / "app.py").write_text("value = 2\n", encoding="utf-8")
        stale = self.relay(*options, "--here", "--", *command, cwd=sub)
        self.assertEqual(stale.returncode, 1, stale.stderr)
        entry, = json.loads(stale.stdout)["latest_checks"]
        self.assertIs(entry["current"], False)
        self.assertEqual(entry["exit_code"], 0)
        self.assertEqual(marker.read_bytes(), b"x")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_checks_require_ignores_other_failures_and_never_assumes_unknown_is_current(self):
        self.save()
        path = cli.path_for(self.root)
        data = json.loads(path.read_bytes())
        # A legacy record with no cwd belongs to the root.
        good = {"command": ["run"], "exit_code": 0, "recorded_at": data["saved_at"],
                "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        data["records"] = [good, dict(good, command=["other"], exit_code=7)]
        path.write_text(json.dumps(data), encoding="utf-8")
        options = ["checks", "--require", "--json", "--", "run"]
        result = self.relay(*options)
        self.assertEqual(result.returncode, 0, result.stderr)
        entry, = json.loads(result.stdout)["latest_checks"]
        self.assertEqual((entry["command"], entry["cwd"]), (["run"], "."))
        data["records"].append(dict(good, changed_during_run=None))
        path.write_text(json.dumps(data), encoding="utf-8")
        unknown = self.relay(*options)
        self.assertEqual(unknown.returncode, 1, unknown.stderr)
        entry, = json.loads(unknown.stdout)["latest_checks"]
        self.assertIs(entry["current"], False)

    def test_checks_require_rejects_usage_errors_and_invalid_history(self):
        self.save()
        for args in (["--require"], ["--require", "--"], ["--require", "run"],
                     ["--require", "--", ""], ["--here"], ["--", "run"]):
            with self.subTest(args=args):
                invalid = self.relay("checks", "--json", *args)
                self.assertEqual(invalid.returncode, 2, invalid.stderr)
                self.assertEqual(invalid.stdout, "")
        missing = self.relay("checks", "--require", "--", "run")
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertIn("未找到", missing.stdout)
        path = cli.path_for(self.root)
        data = json.loads(path.read_bytes())
        data["records"].append(None)
        path.write_text(json.dumps(data), encoding="utf-8")
        broken = self.relay("checks", "--json", "--require", "--", "run")
        self.assertEqual(broken.returncode, 2)
        self.assertEqual(broken.stdout, "")
        self.assertIn("第 1 条", broken.stderr)

    def test_checks_require_reports_unreadable_checkpoints_as_errors(self):
        self.save()
        path = cli.path_for(self.root)
        data = json.loads(path.read_bytes())
        data["records"].append({"command": ["run"], "exit_code": 0, "recorded_at": data["saved_at"],
                                "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False})
        deep = json.dumps(data["records"])[:-1] + "," + "[" * 3000 + "]" * 3000 + "]"
        for name, raw in (
            ("deep", json.dumps(dict(data, records=None)).replace('"records": null', '"records": ' + deep)),
            ("bool", json.dumps(dict(data, schema_version=True))),
            ("float", json.dumps(dict(data, schema_version=1.0))),
        ):
            with self.subTest(name=name):
                path.write_bytes(raw.encode())
                result = self.relay("checks", "--json", "--require", "--", "run")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
                if name == "deep":
                    # Some decoders reach record validation before hitting a recursion limit.
                    self.assertIn(result.stderr.strip(), (
                        "relay: 交接记录嵌套过深，无法读取。",
                        "relay: 第 2 条命令记录无效，应为对象。",
                    ))
                else:
                    self.assertIn("不支持的格式或版本", result.stderr)
                self.assertEqual(path.read_bytes(), raw.encode())

    def test_checks_require_reports_decoder_recursion_as_a_read_error(self):
        self.save()
        out, err = StringIO(), StringIO()
        with patch.object(cli, "repo_root", return_value=self.root), redirect_stdout(out), redirect_stderr(err):
            with patch.object(cli.json, "loads", side_effect=RecursionError):
                status = cli.main(["checks", "--json", "--require", "--", "run"])
        self.assertEqual(status, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue().strip(), "relay: 交接记录嵌套过深，无法读取。")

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

    def test_checks_reject_null_while_resume_preserves_directory_values(self):
        self.save()
        path = cli.path_for(self.root)
        data = json.loads(path.read_bytes())
        marker = path.parent / "do-not-run"
        command = [sys.executable, "-B", "-c", "import sys; open(sys.argv[1], 'w').close()", str(marker)]
        old = {"command": command, "recorded_at": "2026-01-01", "exit_code": 0,
               "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        root = dict(old, cwd=".", exit_code=7, changed_during_run=True, recorded_at="2025-01-01")
        child = dict(old, cwd="项目🚀", exit_code=3)
        self.env["PYTHONIOENCODING"] = "ascii"
        path.write_bytes(json.dumps(dict(data, records=[old, child, root])).encode("ascii"))
        before = path.read_bytes(), path.stat().st_mtime_ns
        result = self.relay("checks")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn(repr(child["cwd"]).encode("ascii", "backslashreplace").decode("ascii"), result.stdout)
        latest = json.loads(self.relay("checks", "--json").stdout)["latest_checks"]
        self.assertEqual([(r["cwd"], r["exit_code"]) for r in latest], [(".", 7), ("项目🚀", 3)])
        self.assertIs(latest[0]["current"], False)
        self.assertIs(latest[1]["current"], True)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

        self.env["PYTHONIOENCODING"] = "utf-8"
        path.write_bytes(json.dumps(dict(data, records=[old, dict(old, cwd=None), child, root])).encode("ascii"))
        before = path.read_bytes(), path.stat().st_mtime_ns
        for options in ((), ("--json",)):
            result = self.relay("checks", *options)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertIn("第 2 条命令记录的执行目录 cwd 无效", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
        legacy, unknown, subdir, explicit = json.loads(self.relay("resume", "--json").stdout)["records"]
        self.assertNotIn("cwd", legacy)
        self.assertIsNone(unknown["cwd"])
        self.assertEqual((subdir["cwd"], explicit["cwd"]), (child["cwd"], "."))
        for view in self.views():
            self.assertEqual(view.count("旧版固定在仓库根目录执行"), 1)
            self.assertEqual(view.count("未知（记录中的 cwd 为 null）"), 1)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX permits literal backslashes, colons and line feeds")
    def test_checks_preserve_real_record_here_directories_even_after_removal(self):
        self.save()
        path = cli.path_for(self.root)
        marker = path.parent / "runs"
        lower = self.root / "c:dir"
        lower.mkdir()
        upper = self.root / "C:dir"
        if upper.exists() and upper.samefile(lower):
            upper = self.root / "C:other"
        names = [r"a\b", "a/b", lower.name, upper.name, r"a\b/pkg", "pkg/..\n", r"a/b\pkg"]
        command = [sys.executable, "-B", "-c",
                   "import os, sys; from pathlib import Path; "
                   "p = Path.cwd().relative_to(Path(sys.argv[1]).resolve()).as_posix(); "
                   "open(sys.argv[2], 'ab').write(os.fsencode(p) + b'\\0')",
                   str(self.root), str(marker), "a b", "", r"x\y"]
        for name in names:
            folder = self.root / name
            folder.mkdir(parents=True, exist_ok=True)
            result = self.relay("record", "--here", "--", *command, cwd=folder)
            self.assertEqual(result.returncode, 0, result.stderr)
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual([r["cwd"] for r in json.loads(before[0])["records"]], names)
        observed = b"".join(os.fsencode(name) + b"\0" for name in names)
        self.assertEqual(marker.read_bytes(), observed)
        for removed in (False, True):
            if removed:
                for name in reversed(names):
                    (self.root / name).rmdir()
            with self.subTest(removed=removed):
                result = self.relay("checks", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                latest = json.loads(result.stdout)["latest_checks"]
                self.assertEqual([item["cwd"] for item in latest], names[::-1])
                self.assertTrue(all(item["command"] == command for item in latest))
                text = self.relay("checks")
                self.assertEqual(text.returncode, 0, text.stderr)
                lines = text.stdout.splitlines()
                self.assertEqual(len(lines), len(names) + 1)
                for line, name in zip(lines[1:], reversed(names)):
                    self.assertIn(f"执行目录 {name!r}；退出码 0", line)
                self.assertEqual(marker.read_bytes(), observed)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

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
