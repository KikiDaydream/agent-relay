from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay import checks, cli
from relay.checks import latest_checks
from relay.cli import RelayError


class LatestChecksTests(unittest.TestCase):
    def setUp(self):
        self.current = {"fingerprint": "a" * 64}
        self.record = {"command": ["run", "a b"], "exit_code": 0, "recorded_at": "2026-12-21T08:00:00+00:00",
                       "fingerprint": self.current["fingerprint"], "changed_during_run": False}

    def test_groups_use_argv_and_historical_cwd_in_last_append_order(self):
        # No directory lookup: these need not exist on the reading machine.
        pkg = "已删除的项目 A/tests"
        records = [
            self.record,
            dict(self.record, cwd=pkg),
            dict(self.record, command=["run", "a", "b"]),
            dict(self.record, command=["run", "a b", ""]),
            dict(self.record, cwd=".", exit_code=7),  # same second as legacy root
            dict(self.record, cwd=pkg, exit_code=3, recorded_at="2026-12-21T07:59:59+00:00"),
        ]
        latest = latest_checks(records, self.current)
        self.assertEqual([(r["command"], r["cwd"], r["exit_code"]) for r in latest], [
            (["run", "a b"], pkg, 3),
            (["run", "a b"], ".", 7),
            (["run", "a b", ""], ".", 0),
            (["run", "a", "b"], ".", 0),
        ])
        self.assertNotIn("cwd", self.record)

    def test_latest_stale_or_unknown_evidence_never_revives_older_success(self):
        failed = dict(self.record, exit_code=1)
        for field in ("fingerprint", "changed_during_run"):
            missing = failed.copy()
            del missing[field]
            check, = latest_checks([self.record, missing], self.current)
            self.assertEqual(check["exit_code"], 1)
            self.assertIs(check["current"], False)
        for change in ({"changed_during_run": None}, {"changed_during_run": True},
                       {"fingerprint": "b" * 64}, {"fingerprint": None}):
            with self.subTest(change=change):
                check, = latest_checks([self.record, dict(failed, **change)], self.current)
                self.assertEqual(check["exit_code"], 1)
                self.assertIs(check["current"], False)
        for invalid in (None, "", "bad", "g" * 64):
            check, = latest_checks([dict(self.record, fingerprint=invalid)], {"fingerprint": invalid})
            self.assertIs(check["current"], False)

    def test_invalid_entries_report_original_position_even_if_superseded(self):
        invalid = {
            "cwd": [None, "", [], 0, "/outside", r"\outside", r"C:\outside", "c:/outside",
                    r"\\server\share", "//server/share", r"\\?\C:\dir", "..", "pkg/../x",
                    r"..\outside", r"pkg\..\x", r"pkg\../x", r"pkg/..\x", r"pkg\..",
                    "pkg/.", "./pkg", "pkg//x", "pkg/", "pkg\0", "\ud800"],
            "command": [None, "run", [], [""], ["run", 1], ["run", "\0"], ["run", "\ud800"]],
            "exit_code": [None, True, False, 0.0, "0", float("inf")],
            "changed_during_run": [0, 1, "false"],
            "recorded_at": [None, "", " ", 1, "\n"],
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(RelayError, "第 2 条"):
                    bad = dict(self.record, **{field: value})
                    latest_checks([self.record, bad, self.record], self.current)
        with self.assertRaisesRegex(RelayError, "第 2 条"):
            latest_checks([self.record, None], self.current)

    def test_all_records_validate_before_only_the_last_appends_are_evaluated(self):
        old = self.record
        failed = dict(old, cwd=".", exit_code=7, changed_during_run=True, recorded_at="earlier")
        other = dict(old, cwd="pkg", exit_code=3)
        with patch.object(checks, "record_freshness", wraps=cli.record_freshness) as freshness:
            with self.assertRaisesRegex(RelayError, "第 2 条命令记录的执行期间变化标记无效"):
                latest_checks([old, dict(old, changed_during_run=0), None, other, failed], self.current)
            freshness.assert_not_called()
            latest = latest_checks([old, other, failed], self.current)
            self.assertEqual(freshness.call_args_list, [call(failed, self.current), call(other, self.current)])
        self.assertEqual([entry["exit_code"] for entry in latest], [7, 3])
        self.assertIs(latest[0]["current"], False)
        self.assertIs(latest[1]["current"], True)
        self.assertNotIn("cwd", old)


if __name__ == "__main__":
    unittest.main()
