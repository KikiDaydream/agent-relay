"""Interrupted record attempts must not certify a previous run in a new session."""

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

TESTS = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(TESTS.parent))

from relay import cli
from relay.checks import latest_checks


def child_env():
    return dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (TESTS.parent, TESTS))), PYTHONIOENCODING="utf-8")


def try_busy_locks():
    def mark():
        print(cli.mark_interruption(Path.cwd(), sys.argv[1], ["run", "a b", ""], ".", None, None))

    with cli._checkpoint_mutex:
        mark()
    mark()


def interrupt_at_exit():
    # Interrupt only this child's wait after observing the command's real exit.
    wait = subprocess.Popen.wait

    def interrupt(proc, *args, **kwargs):
        code = wait(proc, *args, **kwargs)
        if proc.args == sys.argv[1:]:
            raise KeyboardInterrupt
        return code

    with patch.object(subprocess.Popen, "wait", interrupt):
        try:
            cli.main(["record", "--here", "--", *sys.argv[1:]])
        except KeyboardInterrupt:
            return
    raise AssertionError("lost interrupt")


class InterruptionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)
        self.snapshot = {"fingerprint": "a" * 64}
        self.command = ["run", "a b", ""]
        self.args = cli.parser().parse_args(["record", "--", *self.command])
        self.entry = dict(self.snapshot, command=self.command, recorded_at="before", exit_code=0,
                          changed_during_run=False)  # Legacy root without cwd.
        self.original = {"schema_version": 1, "snapshot": self.snapshot, "records": [self.entry]}
        self.path.parent.mkdir()
        self.path.write_text(json.dumps(self.original), encoding="utf-8")
        self.interrupt = KeyboardInterrupt("original")

    def run_interrupted(self, child, *, launch_error=None):
        errors = io.StringIO()
        with (patch.object(cli, "snapshot", return_value=self.snapshot),
              patch.object(subprocess, "Popen", return_value=child, side_effect=launch_error) as launch,
              redirect_stderr(errors), self.assertRaises(KeyboardInterrupt) as caught):
            cli.record(self.root, self.args)
        launch.assert_called_once()
        self.assertIs(caught.exception, self.interrupt)
        return errors.getvalue()

    def test_unknown_and_observed_zero_do_not_become_completed_runs(self):
        child = Mock(returncode=None)
        child.wait.side_effect = [self.interrupt, subprocess.TimeoutExpired(self.command, 0.25)]
        child.kill.side_effect = OSError("kill failed")
        errors = self.run_interrupted(child)
        self.assertIn("可能仍在运行，退出码未知", errors)
        child.kill.assert_called_once_with()
        self.assertEqual(child.wait.call_count, 2)
        child.wait.assert_called_with(timeout=0.25)
        child.poll.assert_called_once_with()
        check, = latest_checks(cli.load(self.root)["records"], self.snapshot)
        self.assertIsNone(check["interruptions"][0]["observed_exit_code"])
        self.assertFalse(check["current"])

        exited = Mock(returncode=0)
        exited.wait.side_effect = self.interrupt
        self.run_interrupted(exited)
        exited.kill.assert_not_called()
        record, = cli.load(self.root)["records"]
        self.assertEqual([item["observed_exit_code"] for item in record.pop("interruptions")], [None, 0])
        self.assertEqual(record, self.entry)
        check, = latest_checks(cli.load(self.root)["records"], self.snapshot)
        self.assertFalse(check["current"])

    def test_launch_uncertain_or_no_previous_match_leaves_checkpoint_alone(self):
        before = self.path.read_bytes()
        errors = self.run_interrupted(None, launch_error=self.interrupt)
        self.assertIn("无法确认命令是否已启动", errors)
        with (patch.object(cli, "snapshot", return_value=self.snapshot),
              patch.object(subprocess, "Popen", side_effect=FileNotFoundError("missing")),
              redirect_stderr(io.StringIO()), self.assertRaisesRegex(cli.RelayError, "命令未能启动")):
            cli.record(self.root, self.args)
        self.assertEqual(self.path.read_bytes(), before)
        self.args.command = ["--", "run", "a", "b", ""]
        child = Mock(returncode=7)
        child.wait.side_effect = self.interrupt
        self.run_interrupted(child)
        self.assertEqual(self.path.read_bytes(), before)

    def test_interruption_before_replace_marks_old_record_only(self):
        replace = os.replace

        def before_replace(src, dst):
            if len(json.loads(Path(src).read_bytes())["records"]) == 2:
                raise self.interrupt
            replace(src, dst)

        with patch.object(os, "replace", before_replace):
            errors = self.run_interrupted(Mock(returncode=7))
        self.assertIn("无法确认结果是否已写入", errors)
        record, = cli.load(self.root)["records"]
        self.assertEqual(record["interruptions"][0]["observed_exit_code"], 7)
        self.assertEqual(record["exit_code"], 0)
        self.assertFalse(list(self.path.parent.glob(".relay-*.tmp")))

    def test_interruption_after_replace_or_during_confirmation_keeps_new_result(self):
        replace = os.replace

        def after_replace(src, dst):
            replace(src, dst)
            raise self.interrupt

        with patch.object(os, "replace", after_replace):
            errors = self.run_interrupted(Mock(returncode=7))
        self.assertIn("无法确认结果是否已写入", errors)
        with patch.object(cli, "_confirm_record", side_effect=self.interrupt):
            errors = self.run_interrupted(Mock(returncode=0))
        self.assertIn("结果已记录", errors)
        records = cli.load(self.root)["records"]
        self.assertEqual([item["exit_code"] for item in records], [0, 7, 0])
        self.assertFalse(any("interruptions" in item for item in records))
        self.assertTrue(latest_checks(records, self.snapshot)[0]["current"])

    def test_empty_preflight_rechecks_for_a_concurrent_first_success(self):
        empty = dict(self.original, records=[])
        for cwd in (".", "pkg"):
            with self.subTest(cwd=cwd):
                self.path.write_text(json.dumps(empty), encoding="utf-8")
                winner = dict(self.original, records=[dict(self.entry, cwd=cwd)])

                def write_first_result():
                    with cli._locked_checkpoint(self.root) as (data, _):
                        self.assertEqual(data["records"], [])
                        cli._write_checkpoint(self.root, winner)
                    raise self.interrupt

                child = Mock(returncode=7)
                child.wait.side_effect = write_first_result
                errors = self.run_interrupted(child)
                self.assertIn("退出码 7", errors)
                self.assertIn("交接版本已变化", errors)
                self.assertIn("另一次运行的成功", errors)
                self.assertIn("请勿沿用旧结果", errors)
                self.assertIn("确认安全后再决定是否重录", errors)
                self.assertEqual(cli.load(self.root), winner)

    def test_concurrent_checkpoint_wins_and_write_errors_do_not_mask_interrupt(self):
        newer = dict(self.original, goal="concurrent save")
        raw = json.dumps(newer).encode()

        def update():
            with cli._locked_checkpoint(self.root):
                self.path.write_bytes(raw)
            raise self.interrupt

        child = Mock(returncode=7)
        child.wait.side_effect = update
        self.assertIn("交接版本已变化", self.run_interrupted(child))
        self.assertEqual(self.path.read_bytes(), raw)
        child.wait.side_effect = self.interrupt
        for error in (OSError("disk full"), KeyboardInterrupt("again")):
            with patch.object(cli, "_write_checkpoint", side_effect=error):
                errors = self.run_interrupted(child)
            self.assertIn("无法确认中断标记是否已写入", errors)
            self.assertIn("请勿沿用旧结果", errors)
            self.assertIn("确认安全后再决定是否重录", errors)
            self.assertIn(str(error), errors)
            self.assertEqual(self.path.read_bytes(), raw)

    def test_busy_process_and_file_locks_do_not_stall_interrupt_handling(self):
        # Bound both checks even if a regression would otherwise deadlock.
        before = self.path.read_bytes()
        with cli._locked_checkpoint(self.root) as (_, revision):
            code = "from test_record_interruptions import try_busy_locks; try_busy_locks()"
            result = subprocess.run([sys.executable, "-B", "-c", code, revision], cwd=self.root, env=child_env(),
                                    capture_output=True, text=True, encoding="utf-8", timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("无法确认中断标记是否已写入"), 2)
        self.assertEqual(result.stdout.count("请勿沿用旧结果"), 2)
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_annotations_fail_even_when_superseded(self):
        for items in (None, [], [None], [{}], [{"interrupted_at": "\n", "observed_exit_code": None}],
                      [{"interrupted_at": "now", "observed_exit_code": False}]):
            bad = dict(self.entry, interruptions=items)
            with self.subTest(items=items), self.assertRaisesRegex(cli.RelayError, "第 1 条命令记录的中断标记"):
                latest_checks([bad, self.entry], self.snapshot)
            self.assertIn("中断标记", cli.record_warning(bad, 1))


class NewSessionTests(unittest.TestCase):
    def test_doctor_checks_interruptions_even_after_another_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            def run(*args, status=0):
                proc = subprocess.run(args, cwd=tmp, env=child_env(), capture_output=True, text=True,
                                      encoding="utf-8", timeout=15)
                self.assertEqual(proc.returncode, status, (proc.stdout, proc.stderr))
                return proc.stdout

            run("git", "init", "-q")
            run("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "--allow-empty", "-qm", "initial")
            relay = [sys.executable, "-B", "-m", "relay"]
            record = [*relay, "record", "--", sys.executable, "-B", "-c", "pass"]
            run(*relay, "save", "--goal", "test", "--next", "check")
            run(*record)
            path = cli.path_for(Path(tmp))
            data = json.loads(path.read_bytes())
            data["records"][0]["interruptions"] = []
            path.write_text(json.dumps(data), encoding="utf-8")
            run(*record)
            before = path.read_bytes(), path.stat().st_mtime_ns
            report = json.loads(run(*relay, "doctor", "--json", status=1))
            self.assertFalse(report["healthy"])
            checkpoint = next(item for item in report["checks"] if item["name"] == "checkpoint")
            self.assertEqual(checkpoint["status"], "error")
            self.assertIn("第 1 条命令记录的中断标记无效", checkpoint["detail"])
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

            data = json.loads(path.read_bytes())
            data["records"][0]["interruptions"] = [{"interrupted_at": cli.now(), "observed_exit_code": None}]
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertTrue(json.loads(run(*relay, "doctor", "--json"))["healthy"])

    def test_real_same_argv_in_subdirectory_and_independent_readers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            pkg.mkdir()
            env = child_env()

            def run(*args):
                proc = subprocess.run(args, cwd=pkg, env=env, capture_output=True, text=True,
                                      encoding="utf-8", timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return proc

            def relay(*args):
                return run(sys.executable, "-B", "-m", "relay", *args).stdout

            run("git", "-C", root, "init", "-q")
            run("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "--allow-empty", "-qm", "initial")
            # Keep the invocation counter and the outcome switch outside the snapshot.
            (root / ".git/info/exclude").write_text("runs\nfail\n", encoding="utf-8")
            command = [sys.executable, "-B", "-c",
                       "from pathlib import Path\nwith open('runs', 'ab') as f: f.write(b'x')\n"
                       "raise SystemExit(7 if Path('fail').exists() else 0)", "a b", ""]
            near = command[:-2] + ["a", "b", ""]
            relay("save", "--goal", "test", "--next", "check")
            relay("record", "--here", "--", *command)
            relay("record", "--", *command)
            relay("record", "--here", "--", *near)
            path = cli.path_for(root)
            previous = json.loads(path.read_bytes())
            (pkg / "fail").touch()
            code = "from test_record_interruptions import interrupt_at_exit; interrupt_at_exit()"
            result = run(sys.executable, "-B", "-c", code, *command)
            self.assertIn("退出码 7", result.stderr)
            self.assertIn("未记录结果", result.stderr)
            data = json.loads(path.read_bytes())
            marker, = data["records"][0].pop("interruptions")
            self.assertEqual(marker["observed_exit_code"], 7)
            self.assertEqual(data, previous)
            relay("save", "--next", "hand off")
            before = path.read_bytes(), path.stat().st_mtime_ns
            rows = json.loads(relay("checks", "--json"))["latest_checks"]
            self.assertEqual([(r["command"], r["cwd"], r["current"]) for r in rows],
                             [(near, "pkg", True), (command, ".", True), (command, "pkg", False)])
            self.assertEqual(rows[-1]["interruptions"], [marker])
            self.assertIn("观察到退出码 7", relay("checks"))
            prior = json.loads(relay("resume", "--json"))["records"][0]
            self.assertEqual(prior["exit_code"], 0)
            self.assertIs(prior["fingerprint_matches"], True)
            self.assertIs(prior["current"], False)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            self.assertEqual((pkg / "runs").read_bytes(), b"xxx")
            self.assertEqual((root / "runs").read_bytes(), b"x")

            (pkg / "fail").unlink()
            relay("record", "--here", "--", *command)
            latest = json.loads(relay("checks", "--json"))["latest_checks"][0]
            self.assertTrue(latest["current"])
            self.assertNotIn("interruptions", latest)
            self.assertEqual(json.loads(path.read_bytes())["records"][0]["interruptions"], [marker])


if __name__ == "__main__":
    unittest.main()
