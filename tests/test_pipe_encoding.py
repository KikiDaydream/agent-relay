from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from relay import cli

PROJECT = Path(__file__).resolve().parents[1]


class PipeEncodingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="中文 仓库-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / ".agent-relay" / "checkpoint.json"
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Relay Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "initial"], cwd=self.root, check=True)

    def check_pipe(self, setting):
        env = dict(os.environ, PYTHONPATH=str(PROJECT), PYTHONIOENCODING=setting)

        def display(text):
            return text.encode(setting.partition(":")[0], "backslashreplace")

        def relay(*args, status=0, stderr=b""):
            result = subprocess.run([sys.executable, "-B", "-m", "relay", *args],
                                    cwd=self.root, env=env, capture_output=True)
            self.assertEqual(result.returncode, status, result.stderr)
            self.assertEqual(result.stderr, stderr)
            return result.stdout

        self.assertIn(display("任务目标"), relay("save", "--help"))
        missing = display(f"relay: 没有交接记录，请先运行 relay save。{os.linesep}")
        self.assertEqual(relay("resume", status=2, stderr=missing), b"")
        goal = "检查 café € 🚀"
        saved = relay("save", "--goal", goal, "--next", "复核")
        self.assertEqual(saved, display(f"交接已保存：{self.path}{os.linesep}"))

        # The child inherits its encoding and may write arbitrary bytes to either pipe.
        command = (
            "import os, sys\n"
            "with open('次数.txt', 'a', encoding='ascii') as f: f.write(sys.argv[1])\n"
            "sys.stdout.buffer.write(os.environ['PYTHONIOENCODING'].encode('ascii') + b'\\xff')\n"
            "sys.stderr.buffer.write(b'\\xfe')\n"
            "sys.exit(int(sys.argv[1]))"
        )
        for code, status in ((0, 0), (7, 1)):
            out = relay("record", "--", sys.executable, "-c", command, str(code), "参数 🚀",
                        status=status, stderr=b"\xfe")
            self.assertEqual(out, setting.encode("ascii") + b"\xff" + display(f"已记录退出码 {code}。{os.linesep}"))

        before = self.path.read_bytes()
        data = json.loads(before.decode("utf-8"))
        self.assertEqual(data["goal"], goal)
        self.assertEqual([r["exit_code"] for r in data["records"]], [0, 7])
        resumed = relay("resume")
        for text in (goal, "文件变化：次数.txt", "参数 🚀", "通过（退出码 0", "失败（退出码 7"):
            self.assertIn(display(text), resumed)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual((self.root / "次数.txt").read_bytes(), b"07")

    def test_cp1252_pipe(self):
        self.check_pipe("cp1252:strict")

    def test_ascii_pipe(self):
        self.check_pipe("ascii")

    def test_gbk_pipe(self):
        self.check_pipe("gbk:strict")

    def test_utf8_pipe(self):
        self.check_pipe("utf-8")

    def test_narrow_confirmation_pipes_keep_one_execution_and_one_status(self):
        args = cli.parser().parse_args(["save", "--goal", "任务", "--next", "继续"])
        with redirect_stdout(io.StringIO()):
            cli.save(self.root, args)
        runs = self.path.parent / "runs"
        command = [sys.executable, "-B", "-c", "import sys; open(sys.argv[1], 'ab').write(b'x'); sys.exit(7)",
                   str(runs)]
        history = []
        for encoding, flags in (("ascii", []), ("cp1252", ["-u"])):
            env = dict(os.environ, PYTHONPATH=str(PROJECT), PYTHONIOENCODING=encoding + ":strict")
            env.pop("PYTHONUNBUFFERED", None)
            argv = [sys.executable, "-B", *flags, "-m", "relay", "record", "--", *command]
            for broken in (False, True):
                with self.subTest(encoding=encoding, broken=broken):
                    if broken:
                        reader, writer = os.pipe()
                        os.close(reader)
                        with os.fdopen(writer, "wb") as pipe:
                            result = subprocess.run(argv, cwd=self.root, env=env, stdout=pipe,
                                                    stderr=subprocess.PIPE, timeout=30)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                        for detail in ("命令已执行（退出码 7）", "结果已记录"):
                            self.assertEqual(result.stderr.count(detail.encode(encoding, "backslashreplace")), 1)
                        self.assertNotIn("未记录".encode(encoding, "backslashreplace"), result.stderr)
                    else:
                        result = subprocess.run(argv, cwd=self.root, env=env, capture_output=True, timeout=30)
                        self.assertEqual((result.returncode, result.stderr), (1, b""))
                        line = ("已记录退出码 7。" + os.linesep).encode(encoding, "backslashreplace")
                        self.assertEqual(result.stdout, line)
                    records = json.loads(self.path.read_bytes())["records"]
                    self.assertEqual(records[:-1], history)
                    self.assertEqual((records[-1]["command"], records[-1]["exit_code"]), (command, 7))
                    self.assertEqual(runs.read_bytes(), b"x" * len(records))
                    history = records

    def test_embedded_strict_confirmation_and_interrupt_preserve_streams(self):
        args = cli.parser().parse_args(["save", "--goal", "任务", "--next", "继续"])
        with redirect_stdout(io.StringIO()):
            cli.save(self.root, args)
        before = self.path.read_bytes()
        interrupt = KeyboardInterrupt()
        with (io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict") as out,
              io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict") as err,
              redirect_stdout(out), redirect_stderr(err)):
            with patch.object(out, "write", wraps=out.write) as write:
                cli._confirm_record(7)
                write.assert_called_once()
            self.assertEqual(out.buffer.getvalue(), ("已记录退出码 7。" + os.linesep).encode("ascii", "backslashreplace"))
            args = cli.parser().parse_args(["record", "--", "never-started"])
            with patch.object(cli, "snapshot"), patch.object(subprocess, "Popen", side_effect=interrupt) as launch:
                with self.assertRaises(KeyboardInterrupt) as caught:
                    cli.record(self.root, args)
            self.assertIs(caught.exception, interrupt)
            launch.assert_called_once()
            err.flush()
            for detail in ("操作中断", "无法确认命令是否已启动，退出码未知", "未记录结果"):
                self.assertEqual(err.buffer.getvalue().count(detail.encode("cp1252", "backslashreplace")), 1)
            self.assertIs(sys.stdout, out)
            self.assertIs(sys.stderr, err)
            self.assertEqual((out.errors, err.errors), ("strict", "strict"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_embedded_save_writes_once_and_preserves_streams(self):
        args = cli.parser().parse_args(["save", "--goal", "任务", "--next", "复核"])
        with io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict") as out:
            with redirect_stdout(out), patch.object(os, "replace", wraps=os.replace) as replace:
                self.assertEqual(cli.save(self.root, args), 0)
            replace.assert_called_once()
            self.assertEqual((out.encoding, out.errors), ("ascii", "strict"))
            out.flush()
            self.assertIn(b"checkpoint.json", out.buffer.getvalue())
        with redirect_stdout(io.StringIO()) as captured:
            self.assertEqual(cli.resume(self.root), 0)
        self.assertIn("任务", captured.getvalue())

    def test_broken_pipe_reports_error_without_retry(self):
        with (
            io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict") as err,
            redirect_stderr(err),
            redirect_stdout(io.StringIO()) as out,
            patch.object(out, "write", side_effect=BrokenPipeError("pipe")),
            patch.object(cli, "repo_root", return_value=self.root),
            patch.object(os, "replace", wraps=os.replace) as replace,
        ):
            self.assertEqual(cli.main(["save", "--goal", "任务", "--next", "复核"]), 2)
            replace.assert_called_once()
            self.assertEqual((err.encoding, err.errors), ("ascii", "strict"))
            err.flush()
            self.assertIn(b"relay: ", err.buffer.getvalue())
            self.assertIn(b"pipe", err.buffer.getvalue())
            replace.assert_called_once()
