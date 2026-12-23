from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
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


class RetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)
        self.current = {"fingerprint": "a" * 64}
        self.passed = {"command": ["run", "a b", ""], "exit_code": 0, "recorded_at": "12:00",
                       "changed_during_run": False, **self.current}
        self.failed = dict(self.passed, exit_code=7)

    def query(self, records, *, text=False, error=None, version=1):
        data = {"schema_version": version, "snapshot": {}, "records": records}
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(data), encoding="utf-8")
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        out, err = StringIO(), StringIO()
        with patch.object(cli, "repo_root", return_value=self.root), \
                patch("relay.retries.snapshot", return_value=self.current) as snapshot, \
                redirect_stdout(out), redirect_stderr(err):
            status = cli.main(["retries"] if text else ["retries", "--json"])
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        if error:
            self.assertEqual(status, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertIn(error, err.getvalue())
            return
        self.assertEqual(status, 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        snapshot.assert_called_once_with(self.root)
        if text:
            return out.getvalue()
        report = json.loads(out.getvalue())
        self.assertEqual(report["schema_version"], 1)
        return report["checks"]

    def test_exact_groups_and_original_numbers_survive_ties_and_clock_rollback(self):
        records = [self.failed, dict(self.passed, cwd="Gone"), dict(self.passed, cwd="gone"),
                   dict(self.passed, command=["run", "a", "b", ""]),
                   dict(self.passed, command=["run", "a b"]),
                   dict(self.failed, cwd=".", exit_code=-2),
                   dict(self.passed, recorded_at="11:59")]
        root, *others = self.query(records)
        self.assertEqual((root["cwd"], root["command"], root["status"]), (".", self.passed["command"], "recovered"))
        self.assertEqual([(r["number"], r["exit_code"], r["retry_of"], r["recorded_at"]) for r in root["attempts"]],
                         [(1, 7, None, "12:00"), (6, -2, 1, "12:00"), (7, 0, 6, "11:59")])
        self.assertEqual([(r["cwd"], r["command"]) for r in others],
                         [(r.get("cwd", "."), r["command"]) for r in records[1:5]])
        self.assertEqual([(r["status"], r["attempts"]) for r in others], [("no_failure", [])] * 4)

    def test_success_stops_a_chain_and_a_later_failure_starts_another(self):
        records = [self.passed, self.failed, self.passed, self.passed, self.failed, self.failed]
        group, = self.query(records)
        self.assertEqual(group["status"], "unrecovered")
        self.assertEqual([(r["number"], r["retry_of"]) for r in group["attempts"]],
                         [(2, None), (3, 2), (5, None), (6, 5)])
        self.assertIn("未恢复", self.query(records, text=True))

    def test_stale_evidence_on_either_side_breaks_the_chain(self):
        for change in ({"fingerprint": "b" * 64}, {"fingerprint": None}, {"fingerprint": "bad"},
                       {"changed_during_run": True}, {"changed_during_run": None}):
            for side in (0, 1):
                with self.subTest(change=change, side=side):
                    records = [self.failed, self.passed, self.passed]
                    records[side] = dict(records[side], **change)
                    group, = self.query(records)
                    self.assertEqual(group["status"], "unconfirmed")
                    self.assertEqual([r["retry_of"] for r in group["attempts"]], [None, None])
                    self.assertIs(group["attempts"][side]["current"], False)
        stale = dict(self.failed)
        del stale["changed_during_run"]
        group, = self.query([self.failed, stale, self.failed, self.passed])
        self.assertEqual(group["status"], "recovered")
        self.assertEqual([r["retry_of"] for r in group["attempts"]], [None, None, None, 3])
        self.assertIn("无法确认", self.query([stale], text=True))

    def test_no_history_and_success_only_are_distinct_and_text_escapes_paths(self):
        self.assertEqual(self.query([]), [])
        self.assertIn("未记录", self.query([], text=True))
        output = self.query([dict(self.passed, cwd="旧目录\n", command=["run", "\n"])], text=True)
        self.assertIn("无失败记录", output)
        self.assertIn(r"旧目录\n", output)
        self.assertIn(r"['run', '\n']", output)

    def test_invalid_history_including_skipped_success_is_rejected_before_output(self):
        for bad in (None, dict(self.passed, cwd=None), dict(self.passed, command=[""]),
                    dict(self.passed, exit_code=False), dict(self.passed, changed_during_run=0)):
            self.query([self.failed, bad, self.passed], error="第 2 条命令记录")
        for version in (True, 1.0):
            self.query([self.failed], version=version, error="版本")


class RetryIntegrationTests(unittest.TestCase):
    def test_actual_failures_and_retry_in_deleted_directory_are_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sub = root / "pkg"
            sub.mkdir()
            env = dict(os.environ, PYTHONPATH=str(PROJECT), PYTHONIOENCODING="utf-8")

            def relay(*args, cwd=root, expected=0):
                result = subprocess.run([sys.executable, "-B", "-m", "relay", *args], cwd=cwd, env=env,
                                        capture_output=True, encoding="utf-8")
                self.assertEqual(result.returncode, expected, result.stderr)
                return result.stdout

            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.name=Relay Test", "-c",
                            "user.email=relay-test@example.invalid", "commit", "-qm", "initial", "--allow-empty"],
                           check=True)
            state = cli.path_for(root).parent
            self.assertEqual(relay("retries", "--json", expected=2), "")
            self.assertFalse(state.exists())
            relay("save", "--goal", "test", "--next", "review")
            counter = state / "runs"
            script = ("import pathlib, sys\np = pathlib.Path(sys.argv[1])\n"
                      "with p.open('ab') as f: f.write(b'x')\n"
                      "sys.exit(7 if p.stat().st_size == 1 else 0)")
            command = [sys.executable, "-B", "-c", script, str(counter), "a b", ""]
            relay("record", "--here", "--", *command, cwd=sub, expected=1)
            relay("record", "--", *command)
            relay("record", "--here", "--", *command, cwd=sub)
            sub.rmdir()

            def files():
                return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.iterdir()}

            before = files()
            self.assertIn("已恢复", relay("retries"))
            pkg, repo = json.loads(relay("retries", "--json"))["checks"]
            self.assertEqual((pkg["cwd"], pkg["command"], pkg["status"]), ("pkg", command, "recovered"))
            self.assertEqual([(r["number"], r["retry_of"]) for r in pkg["attempts"]], [(1, None), (3, 1)])
            self.assertEqual((repo["cwd"], repo["status"]), (".", "no_failure"))
            (root / "app.py").write_text("changed\n", encoding="utf-8")
            stale = json.loads(relay("retries", "--json"))["checks"][0]
            self.assertEqual(stale["status"], "unconfirmed")
            self.assertIsNone(stale["attempts"][1]["retry_of"])
            self.assertEqual(counter.read_bytes(), b"xxx")
            self.assertEqual(files(), before)


if __name__ == "__main__":
    unittest.main()
