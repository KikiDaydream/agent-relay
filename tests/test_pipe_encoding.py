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
