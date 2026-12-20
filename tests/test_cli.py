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
