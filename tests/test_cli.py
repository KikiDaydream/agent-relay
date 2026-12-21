from contextlib import redirect_stderr, redirect_stdout
import errno
import io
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
if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT))

from relay import cli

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

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    def relay(self, *args):
        return subprocess.run([sys.executable, "-m", "relay", *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, encoding="utf-8")

    def save(self):
        p = self.relay("save", "--goal", "完成任务", "--next", "修复失败", "--done", "已修改代码", "--blocker", "测试失败")
        self.assertEqual(p.returncode, 0, p.stderr)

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

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_launcher_works_from_another_repository(self):
        p = subprocess.run(["cmd.exe", "/d", "/c", str(PROJECT / "relay.cmd"), "save", "--goal", "demo", "--next", "continue"],
                           cwd=self.root, env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())


if __name__ == "__main__":
    unittest.main()
