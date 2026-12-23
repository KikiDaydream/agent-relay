import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class SourceLauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = root / "交接 工具"
        (self.source / "relay").mkdir(parents=True)
        for path in (PROJECT / "relay").glob("*.py"):
            shutil.copyfile(path, self.source / "relay" / path.name)
        for name in ("run_relay.py", "relay.cmd"):
            shutil.copyfile(PROJECT / name, self.source / name)

        self.repo = root / "目标 仓库"
        self.cwd = self.repo / "子 目录"
        self.cwd.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)

        other = self.cwd / "relay"
        other.mkdir()
        (other / "__init__.py").touch()
        (other / "cli.py").write_text("def main():\n    raise SystemExit('wrong relay')\n", encoding="utf-8")
        self.env.update(PYTHONPATH=str(self.cwd), PYTHONSAFEPATH="1")

    def check_read(self, command):
        result = subprocess.run(command, cwd=self.cwd, env=self.env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"revision": "missing", "self_reported": None})
        self.assertFalse((self.repo / ".agent-relay").exists())

    def test_isolated_interpreter_loads_only_the_sibling_package(self):
        # Adding the entire script directory to sys.path would shadow the stdlib.
        (self.source / "argparse.py").write_text("raise SystemExit('wrong argparse')\n", encoding="utf-8")
        self.check_read([sys.executable, "-B", "-I", "-S", self.source / "run_relay.py", "read"])

    def test_safe_path_ignores_another_relay_on_pythonpath(self):
        self.check_read([sys.executable, "-B", self.source / "run_relay.py", "read"])

    def test_an_already_imported_cli_does_not_override_the_launcher(self):
        del self.env["PYTHONSAFEPATH"]
        (self.cwd / "sitecustomize.py").write_text("import relay.cli\n", encoding="utf-8")
        self.check_read([sys.executable, "-B", self.source / "run_relay.py", "read"])

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_launcher_with_safe_path(self):
        self.env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + self.env["PATH"]
        launcher = self.source / "relay.cmd"
        self.check_read(f'cmd.exe /d /s /c ""{launcher}" read"')


if __name__ == "__main__":
    unittest.main()
