from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT))

from relay import unittest_evidence as evidence
from relay.checks import latest_checks


RUNNER = [sys.executable, "-B", "-m", "relay.unittest_runner"]
SAMPLE = r'''
import os, sys, unittest
from pathlib import Path

assert "_RELAY_UNITTEST_REPORT" not in os.environ
with Path("../.agent-relay/runs").open("ab") as counter:
    counter.write(b"x")

class Cases(unittest.TestCase):
    def test_pair_ok(self):
        print("private output", flush=True)
        if os.getenv("FAIL_RERUN"):
            self.fail("private failure")
        if os.getenv("FAKE_SUMMARY"):
            print("-" * 70 + "\nRan 1 test in 0.001s\n\nOK", file=sys.stderr, flush=True)
            os._exit(0)

    @unittest.skip("private reason")
    def test_pair_skip(self):
        pass

    def test_bad(self):
        self.fail("private failure")

    def test_subtest(self):
        with self.subTest():
            self.skipTest("private reason")

    @unittest.expectedFailure
    def test_expected(self):
        self.fail()
'''


INTERRUPT_READER = r'''
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from relay import cli, unittest_evidence

mode, *command = sys.argv[1:]
with ExitStack() as stack:
    def interrupt(report):
        global path
        path = Path(report.name)
        assert read_counts(report)["problems"] == 1
        if mode == "busy":
            stack.enter_context(cli._checkpoint_mutex)
        elif mode == "conflict":
            cli.save(cli.repo_root(), cli.parser().parse_args(["save", "--next", "concurrent change"]))
        elif mode == "write":
            stack.enter_context(patch.object(cli, "_write_checkpoint", side_effect=OSError("disk full")))
        raise KeyboardInterrupt

    read_counts = unittest_evidence.read_counts
    with patch.object(unittest_evidence, "read_counts", interrupt):
        try:
            cli.main(["record", "--here", "--", *command])
        except KeyboardInterrupt:
            assert not path.exists()
        else:
            raise AssertionError("interrupt lost")
'''


class UnittestEvidenceTests(unittest.TestCase):
    def test_only_a_single_complete_report_in_the_supported_format_counts(self):
        raw = evidence.REPORT.pack(evidence.MAGIC, 1, 1, 0, 0)
        for invalid in (b"", raw[:-1], raw + b"\n", raw * 2, b"old!" + raw[4:]):
            self.assertIsNone(evidence.read_counts(BytesIO(invalid)))
        with evidence.capture(RUNNER) as (options, report):
            path = Path(options["env"][evidence.REPORT_ENV])
            self.assertEqual(report.read(), b"")
        self.assertFalse(path.exists())
        for command in (["echo", "-m", "relay.unittest_runner"], ["python", "-m", "unittest"],
                        ["python", "-c", "pass", "-m", "relay.unittest_runner"]):
            with evidence.capture(command) as result:
                self.assertEqual(result, ({}, None))

    def test_ambiguous_interpreter_cannot_launch_or_certify_a_previous_run(self):
        current = {"fingerprint": "a" * 64}
        for prefix in (["python"], ["python3.12"], ["./python"], ["py", "-3.12"], ["py.exe"]):
            command = prefix + RUNNER[1:]
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "绝对路径"), evidence.capture(command):
                    self.fail("unsafe interpreter")
                old = dict(current, command=command, cwd=".", exit_code=0, recorded_at="now",
                           changed_during_run=False, unittest=dict(ran=1, passed=1, skipped=0, problems=0))
                row, = latest_checks([old], current)
                self.assertTrue(row["current"])
                self.assertEqual(row["unittest"], {"status": "unknown"})

    def test_unusable_latest_evidence_cannot_restore_an_older_pass(self):
        counts = dict(ran=1, passed=1, skipped=0, problems=0)
        current = {"fingerprint": "a" * 64}
        record = dict(current, command=RUNNER, cwd=".", exit_code=0, recorded_at="now",
                      changed_during_run=False, unittest=counts)
        missing = record.copy()
        del missing["unittest"]
        marked = dict(record, interruptions=[{"interrupted_at": "later", "observed_exit_code": 1}])
        bad = [missing, marked, dict(record, changed_during_run=True), dict(record, fingerprint="b" * 64),
               dict(record, exit_code=1), dict(record, command=["other"])]
        for value in (None, [], {}, dict(counts, passed=True), dict(counts, skipped=-1),
                      dict(counts, ran=2), dict(counts, ran=0), dict(counts, problems=1),
                      dict(counts, log="private"), dict(counts, ran=2**32, passed=2**32)):
            bad.append(dict(record, unittest=value))
        for latest in bad:
            with self.subTest(latest=latest):
                entry = latest_checks([record, latest], current)[0]
                self.assertEqual(entry["unittest"], {"status": "unknown"})
        zero = dict(ran=0, passed=0, skipped=0, problems=0)
        for code in (0, 5):
            entry, = latest_checks([dict(record, exit_code=code, unittest=zero)], current)
            self.assertEqual(entry["unittest"]["status"], "no_tests")


class UnittestRecordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.pkg = root / "pkg one"
        self.pkg.mkdir()
        (self.pkg / "test_sample.py").write_text(SAMPLE, encoding="utf-8")
        self.env = dict(os.environ, PYTHONPATH=str(PROJECT), PYTHONIOENCODING="utf-8")
        self.env.pop("FAKE_SUMMARY", None)
        self.env.pop("FAIL_RERUN", None)
        self.invoke("git", "init", "-q", str(root))
        self.invoke("git", "add", "test_sample.py")
        self.invoke("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial")
        self.relay("save", "--goal", "g", "--next", "n")
        self.path = root / ".agent-relay/checkpoint.json"
        self.counter = self.path.with_name("runs")

    def invoke(self, *args, code=0):
        p = subprocess.run(args, cwd=self.pkg, env=self.env, capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return p

    def relay(self, *args, **kwargs):
        return self.invoke(sys.executable, "-B", "-m", "relay", *args, **kwargs)

    def test_real_records_keep_native_exits_and_only_report_case_counts(self):
        zero = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-k", "absent"],
                              cwd=self.pkg, env=self.env, capture_output=True)
        self.assertIn(zero.returncode, (0, 5), zero.stderr)
        self.counter.write_bytes(b"")
        cases = [
            ("absent", "no_tests", "零用例", zero.returncode, (0, 0, 0, 0)),
            ("pair_skip", "all_skipped", "全部跳过", 0, (1, 0, 1, 0)),
            ("pair", "partial", "部分跳过", 0, (2, 1, 1, 0)),
            ("pair_ok", "passed", "通过", 0, (1, 1, 0, 0)),
            ("bad", "failed", "失败", 1, (1, 0, 0, 1)),
            ("subtest", "unknown", "结果未知", 0, None),
            ("expected", "unknown", "结果未知", 0, None),
        ]
        for name, _, label, code, _ in cases:
            p = self.relay("record", "--here", "--", *RUNNER, "discover", "-v", "-k", name, code=int(code != 0))
            self.assertIn("unittest " + label, p.stdout)
            if name == "pair":
                self.assertIn("private output", p.stdout)
                self.assertIn("private reason", p.stderr)

        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        text = self.relay("checks").stdout
        rows = json.loads(self.relay("checks", "--json").stdout)["latest_checks"]
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
        for secret in ("private reason", "private output", "private failure"):
            self.assertNotIn(secret.encode(), before[0])
            self.assertNotIn(secret, text)
        self.assertEqual(self.counter.read_bytes(), b"x" * len(cases))
        for row, (name, status, label, code, counts) in zip(rows, reversed(cases), strict=True):
            self.assertIn("unittest " + label, text)
            self.assertEqual(row["cwd"], "pkg one")
            self.assertEqual(row["command"], RUNNER + ["discover", "-v", "-k", name])
            self.assertEqual(row["exit_code"], code)
            self.assertIs(row["current"], True)
            expected = {"status": status}
            if counts:
                expected.update(zip(evidence.FIELDS, counts))
            self.assertEqual(row["unittest"], expected)

        command = [*RUNNER, "discover", "-v", "-k", "pair_ok"]
        self.env["FAKE_SUMMARY"] = "1"
        p = self.relay("record", "--here", "--", *command)
        self.assertIn("OK", p.stderr)
        self.assertIn("结果未知", p.stdout)
        latest = json.loads(self.relay("checks", "--json").stdout)["latest_checks"]
        self.assertEqual(len(latest), len(cases))
        self.assertEqual(latest[0]["unittest"], {"status": "unknown"})
        self.assertEqual(self.counter.read_bytes(), b"x" * (len(cases) + 1))

    def test_interrupted_report_read_after_a_real_failure(self):
        command = [*RUNNER, "discover", "-v", "-k", "pair_ok"]
        self.relay("record", "--here", "--", *command)
        self.assertIn("unittest 通过", self.relay("checks").stdout)
        self.env["FAIL_RERUN"] = "1"
        for mode, warning in (("busy", "交接锁正在使用"), ("conflict", "交接版本已变化"),
                              ("write", "disk full"), ("marked", "已在上次结果旁标明本次中断")):
            with self.subTest(mode=mode):
                old = self.path.read_bytes()
                p = self.invoke(sys.executable, "-B", "-c", INTERRUPT_READER, mode, *command)
                self.assertIn("退出码 1", p.stderr)
                self.assertIn(warning, p.stderr)
                if mode != "marked":
                    self.assertIn("请勿沿用旧结果", p.stderr)
                    if mode == "conflict":
                        updated = json.loads(self.path.read_bytes())
                        self.assertEqual(updated["next_action"], "concurrent change")
                        self.assertEqual(updated["records"], json.loads(old)["records"])
                    else:
                        self.assertEqual(self.path.read_bytes(), old)
        rows = json.loads(self.relay("checks", "--json").stdout)["latest_checks"]
        row, = [r for r in rows if r["command"] == command]
        self.assertEqual(row["exit_code"], 0)
        self.assertFalse(row["current"])
        self.assertEqual(row["unittest"], {"status": "unknown"})
        self.assertEqual(row["interruptions"][-1]["observed_exit_code"], 1)
        text = self.relay("checks").stdout
        self.assertIn("观察到退出码 1", text)
        self.assertNotIn("unittest 通过", text)
        self.assertEqual(self.counter.read_bytes(), b"x" * 5)
        self.assertIn("unittest 结果未知", text)
        self.assertNotIn(b"private failure", self.path.read_bytes())


if __name__ == "__main__":
    unittest.main()
