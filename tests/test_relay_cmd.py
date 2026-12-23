import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv


PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt", "Windows batch launcher")
class RelayCmdTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cwd = self.root / "调用 目录"
        self.cwd.mkdir()
        self.checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSAFEPATH", "VIRTUAL_ENV",
                     "NODEFAULTCURRENTDIRECTORYINEXEPATH", "ERRORLEVEL"):
            self.env.pop(name, None)
        python_dir = Path(sys.executable).parent
        self.git_dir = Path(shutil.which("git.exe")).parent
        self.env.update(PATH=f"{python_dir};{self.git_dir}",
                        PATHEXT=".COM;.EXE;.BAT;.CMD", PYTHONIOENCODING="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, env=self.env, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "initial"], cwd=self.root, env=self.env, check=True)

    def launch(self, *args, direct=False):
        if direct:
            command = [sys.executable, PROJECT / "run_relay.py", *args]
        else:
            launcher = PROJECT / "relay.cmd"
            command = f'cmd.exe /d /v:off /s /c ""{launcher}" {subprocess.list2cmdline(args)}"'
        return subprocess.run(command, cwd=self.cwd, env=self.env, capture_output=True, timeout=30)

    def test_local_python_cmd_cannot_report_a_save_that_never_ran(self):
        (self.cwd / "python.cmd").write_text("@echo local>called.txt\n@exit /b 0\n", encoding="ascii")
        result = self.launch("save", "--goal", "目标 & 进度", "--next", "继续")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.cwd / "called.txt").exists())
        self.assertEqual(json.loads(self.checkpoint.read_bytes())["goal"], "目标 & 进度")

    def check_save_and_read(self):
        with self.subTest(command="invalid save"):
            error = self.launch("save", "--goal")
            self.assertFalse(self.checkpoint.exists())
            self.assertEqual(error.returncode, 2, error.stderr)
        saved = self.launch("save", "--goal", "目标", "--next", "继续")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertTrue(self.checkpoint.is_file())
        result = self.launch("read")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)["self_reported"]
        self.assertEqual((data["goal"], data["next_action"]), ("目标", "继续"))

    def test_quoted_path_prefix_is_not_a_search_directory(self):
        env = self.root / "my env"
        venv.EnvBuilder(with_pip=False).create(env)
        (env / "python.cmd").write_text("@exit /b 0\n", encoding="ascii")
        # No fallback Python. The quoted prefix and unquoted suffix form one entry.
        self.env["PATH"] = f'"{env}"\\Scripts;{self.git_dir}'
        self.check_save_and_read()

    def test_quoted_pathext_does_not_enable_a_wrapper(self):
        wrapper = self.root / "wrapper"
        wrapper.mkdir()
        (wrapper / "python.cmd").write_text("@echo wrapper>called.txt\n@exit /b 0\n", encoding="ascii")
        self.env["PATH"] = f'{wrapper};{self.env["PATH"]}'
        self.env["PATHEXT"] = '.COM;.EXE;.BAT;".CMD"'
        self.check_save_and_read()
        self.assertFalse((self.cwd / "called.txt").exists())

    def test_wrapper_in_quoted_directory_containing_semicolon(self):
        wrapper = self.root / "前缀; wrapper"
        wrapper.mkdir()
        (wrapper / "python.cmd").write_text('@echo wrapper>called.txt\n@"%REAL_PYTHON%" %*\n', encoding="ascii")
        self.env["PATH"] = f'"{wrapper}";{self.env["PATH"]}'
        self.env["REAL_PYTHON"] = sys.executable
        self.check_save_and_read()
        self.assertTrue((self.cwd / "called.txt").exists())

    def test_uses_first_python_on_path_even_with_another_exe_in_cwd(self):
        env = self.root / "虚拟 环境"
        venv.EnvBuilder(with_pip=False).create(env)
        self.cwd = env / "Scripts"
        (env / "Lib/site-packages/sitecustomize.py").write_text("print('venv')\n", encoding="ascii")
        self.env["VIRTUAL_ENV"] = str(env)
        path = self.env["PATH"]
        # The first quoted directory does not exist. Splitting inside it
        # would put the local python.exe ahead of the real PATH entries.
        for first, search in [(False, f'"{self.cwd};other";;{path};{self.cwd}'),
                              (True, f'"{self.cwd}";{path}')]:
            with self.subTest(venv_first=first):
                self.env["PATH"] = search
                result = self.launch("--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.startswith(b"venv"), first)

    def test_missing_interpreter_is_a_failure(self):
        self.env.update(PATH=str(self.root), ERRORLEVEL="0")
        (self.cwd / "python.cmd").write_text("@exit /b 0\n", encoding="ascii")
        result = self.launch("--help")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"python", result.stderr.lower())

    def test_inherited_errorlevel_does_not_replace_cli_status(self):
        self.env["ERRORLEVEL"] = "0"
        error = self.launch("save", "--goal", direct=True)
        self.assertEqual(error.returncode, 2)
        result = self.launch("save", "--goal")
        self.assertEqual(result.stderr, error.stderr)
        self.assertEqual(result.returncode, error.returncode)

        self.env["ERRORLEVEL"] = "9"
        saved = self.launch("save", "--goal", "test", "--next", "verify")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        conflict = self.launch("save", "--if-revision", "missing", "--next", "stale")
        self.assertEqual(conflict.returncode, 3, conflict.stderr)

        command = [sys.executable, "-c", "import sys; sys.exit(7)", "", "--", "中文 & (a)", "尾部 空格\\"]
        recorded = self.launch("record", "--here", "--", *command)
        self.assertEqual(recorded.returncode, 1, recorded.stderr)
        record, = json.loads(self.checkpoint.read_bytes())["records"]
        self.assertEqual((record["command"], record["cwd"], record["exit_code"]), (command, self.cwd.name, 7))


if __name__ == "__main__":
    unittest.main()
