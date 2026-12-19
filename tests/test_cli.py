from contextlib import ExitStack, redirect_stderr, redirect_stdout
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

from relay import cli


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

    def relay(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "relay", *args], cwd=self.root, env=self.env,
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

    def test_staging_between_index_queries_cannot_recreate_intent(self):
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
                events = []

                def interleave(root, *args, **kwargs):
                    result = git(root, *args, **kwargs)
                    if "diff-index" in args:
                        self.git("add", "--", "empty")
                        events.append("add")
                    elif split and "--stage" in args:
                        # Restore the original state before any possible recheck.
                        self.git("reset", "-q", "--", "empty")
                        events.append("reset")
                    return result

                output = io.StringIO()
                with patch.object(cli, "git", interleave), redirect_stdout(output):
                    self.assertEqual(cli.resume(self.root), 0)
                self.assertEqual(events, ["add", "reset"] if split else ["add"])
                self.assertIn("暂存区已变化", output.getvalue())
                self.assertIn("退出码 0；可能过期", output.getvalue())
                self.assertNotIn("对应当前快照", output.getvalue())
                after = cli.snapshot(self.root)["index"]
                self.assertNotEqual(after, intent)
                self.assertEqual(before == after, split)
                self.assertEqual(self.git(*check, check=False).returncode, 0 if split else 1)
                self.assertEqual(path.read_bytes(), original)

    def test_index_copy_is_invisible_to_overlapping_snapshot_and_git_add(self):
        scratch = self.root / "local-temp"
        scratch.mkdir()
        clean = cli.snapshot(self.root)
        original = (self.root / ".git" / "index").read_bytes()
        git = cli.git
        copies = []

        def overlap(root, *args, **kwargs):
            if "--others" in args:
                copy = kwargs["index_file"]
                copies.append(copy)
                self.assertEqual(copy.read_bytes(), original)
                if len(copies) == 1:
                    # Pause the first snapshot after copying. Both the second
                    # reader and an independent Git writer run before cleanup.
                    self.assertEqual(cli.snapshot(root), clean)
                    self.assertTrue(copy.exists())
                    self.assertEqual(self.git("ls-files", "--others", "-z").stdout, b"")
                    self.git("add", "-A")
                    self.assertEqual(self.git("diff", "--cached", "--name-only", "-z").stdout, b"")
            return git(root, *args, **kwargs)

        with patch.object(tempfile, "tempdir", str(scratch)), patch.object(cli, "git", overlap):
            self.assertEqual(cli.snapshot(self.root), clean)
        self.assertEqual(len(copies), 2)
        self.assertTrue(all(not p.parent.exists() for p in copies))
        self.assertEqual(self.git("status", "--porcelain").stdout, b"")
        self.assertFalse(list(scratch.iterdir()))

        # A case-insensitive mount can preserve the caller's spelling on WSL.
        alias = self.root.with_name(self.root.name.upper())
        if alias.exists() and alias.samefile(self.root):
            with patch.object(tempfile, "tempdir", str(alias / scratch.name)):
                with cli.index_temp_directory(self.root) as folder:
                    self.assertTrue(Path(folder).parent.samefile(self.root / ".git"))

    def test_index_copy_resolves_external_temp_alias_before_record(self):
        scratch = self.root / "local-temp"
        scratch.mkdir()
        with tempfile.TemporaryDirectory() as outside, ExitStack() as cleanup:
            alias = Path(outside) / "redirected"
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(scratch), str(alias))
                cleanup.callback(alias.rmdir)
            else:
                alias.symlink_to(scratch, target_is_directory=True)
                cleanup.callback(alias.unlink)
            self.assertEqual(alias.resolve(), scratch.resolve())
            self.env.update(TMPDIR=str(alias), TMP=str(alias), TEMP=str(alias))
            self.save()
            before = self.relay("resume")
            self.assertEqual(before.returncode, 0, before.stderr)
            self.assertIn("未发现变化", before.stdout)
            self.assertEqual(self.relay("resume").stdout, before.stdout)
            result = self.relay("record", "--", "git", "diff", "--cached", "--quiet", "--", "empty")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(cli.path_for(self.root).read_bytes())
            self.assertEqual(list(data["snapshot"]["files"]), ["app.py"])
            self.assertEqual(data["records"][0]["exit_code"], 0)
            self.assertIs(data["records"][0]["changed_during_run"], False)
            self.assertFalse(list(scratch.iterdir()))

    def test_index_copy_uses_linked_worktree_admin_with_alternate_split_index(self):
        with tempfile.TemporaryDirectory() as parent:
            linked = Path(parent) / "linked"
            self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
            self.assertTrue((linked / ".git").is_file())
            admin = Path(os.fsdecode(cli.git(linked, "rev-parse", "--absolute-git-dir").strip())).resolve()
            alternate = Path(parent) / "alternate index"
            with patch.dict(os.environ, GIT_INDEX_FILE=str(alternate)):
                cli.git(linked, "read-tree", "HEAD")
                cli.git(linked, "update-index", "--split-index")
                (linked / "empty").touch()
                cli.git(linked, "add", "-N", "--", "empty")
                original = alternate.read_bytes()
                with patch.object(tempfile, "tempdir", str(linked)):
                    with cli.index_temp_directory(linked) as folder:
                        self.assertEqual(Path(folder).parent, admin)
                    intent = cli.snapshot(linked)
                    self.assertEqual(alternate.read_bytes(), original)
                    cli.git(linked, "add", "--", "empty")
                    self.assertNotEqual(cli.snapshot(linked)["index"], intent["index"])
            self.assertFalse(list(admin.glob("relay-index-*")))

    def test_index_copy_prefers_external_temp_and_fails_safely_if_admin_is_read_only(self):
        self.save()
        path = cli.path_for(self.root)
        original = path.read_bytes()
        index = self.root / ".git" / "index"
        contents = index.read_bytes()
        with tempfile.TemporaryDirectory() as outside:
            with patch.object(tempfile, "tempdir", outside), cli.index_temp_directory(self.root) as folder:
                self.assertEqual(Path(folder).parent, Path(outside).resolve())
        error = io.StringIO()
        with patch.object(tempfile, "tempdir", str(self.root)), patch.object(cli, "repo_root", return_value=self.root):
            with patch.object(tempfile, "TemporaryDirectory", side_effect=PermissionError("read-only")) as create:
                with redirect_stderr(error):
                    self.assertEqual(cli.main(["save", "--next", "新任务"]), 2)
                create.assert_called_once_with(prefix="relay-index-", dir=index.parent.resolve())
        self.assertIn("无法安全创建索引副本", error.getvalue())
        self.assertEqual(index.read_bytes(), contents)
        self.assertEqual(path.read_bytes(), original)

    def test_index_copy_rejects_a_git_directory_visible_in_the_worktree(self):
        nested = self.root / "nested"
        nested.mkdir()
        admin = nested / "metadata"
        cli.git(nested, "init", "-q", "--separate-git-dir", str(admin))
        self.assertIn(b"metadata/HEAD", cli.git(nested, "ls-files", "--others", "-z").split(b"\0"))
        with patch.object(tempfile, "tempdir", str(nested)), patch.object(tempfile, "TemporaryDirectory") as create:
            with self.assertRaisesRegex(cli.RelayError, "无法安全存放索引副本"):
                cli.read_index(nested)
            create.assert_not_called()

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
                copies = []

                def unsupported(args, **kwargs):
                    nonlocal calls
                    if "diff-index" in args:
                        calls += 1
                        copies.append(Path(kwargs["env"]["GIT_INDEX_FILE"]))
                        if calls == fail_at:
                            args = ["--unsupported-option" if a == "--ita-invisible-in-index" else a for a in args]
                    return run(args, **kwargs)

                error = io.StringIO()
                with patch.object(cli, "repo_root", return_value=self.root), patch.object(subprocess, "run", unsupported):
                    with redirect_stderr(error):
                        self.assertEqual(cli.main(argv), 2)
                self.assertIn("diff-index --cached --ita-invisible-in-index", error.getvalue())
                self.assertEqual(calls, fail_at)
                self.assertTrue(all(not p.parent.exists() for p in copies))
                self.assertEqual(marker.exists(), fail_at == 2)
                self.assertEqual(path.read_bytes(), original)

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
