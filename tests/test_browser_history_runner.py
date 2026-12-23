"""Exercise the CI entry point without installing Playwright or starting a browser."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


RUNNER = Path(__file__).with_name("run_browser_history.py")


class BrowserHistoryRunnerTests(unittest.TestCase):
    def run_suite(self, source):
        with tempfile.TemporaryDirectory() as folder:
            tests = Path(folder) / "tests"
            tests.mkdir()
            shutil.copyfile(RUNNER, tests / RUNNER.name)
            (tests / "browser_history.py").write_text(source, encoding="utf-8")
            return subprocess.run(
                [sys.executable, "-B", "-S", "tests/run_browser_history.py"],
                cwd=folder, capture_output=True, text=True, timeout=15,
            )

    def test_empty_or_unimportable_suite_fails(self):
        for source, message in (
            ("", "Ran 0 tests"),
            ("raise ImportError('missing dependency')", "missing dependency"),
        ):
            with self.subTest(source=source):
                result = self.run_suite(source)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_required_cases_must_each_pass(self):
        from run_browser_history import REQUIRED

        methods = [test_id.rsplit(".", 1)[1] for test_id in sorted(REQUIRED)]
        self.assertEqual(len(methods), 6)
        source = "import unittest\nclass HistoryTests(unittest.TestCase):\n"
        source += "".join(f"    def {method}(self): pass\n" for method in methods)
        result = self.run_suite(source)
        self.assertEqual(result.returncode, 0, result.stderr)

        for changed, reported in (
            (source.replace("pass", "self.skipTest('all')"), methods[0]),
            (source.replace("pass", "self.skipTest('one')", 1), methods[0]),
            (source.replace(methods[0], "test_unrelated"), methods[0]),
            (source + "    def test_extra(self): self.fail()\n", "test_extra"),
        ):
            with self.subTest(source=changed):
                result = self.run_suite(changed)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn(reported, result.stderr)
