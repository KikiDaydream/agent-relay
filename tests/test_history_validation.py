"""Exercise the handoff history boundary without launching Git or a recorded command."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay import cli, doctor


class HistoryValidationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.path = cli.path_for(root)
        state = {"branch": "main", "head": "a" * 40, "index": "b" * 64, "files": {}}
        state["fingerprint"] = cli.snapshot_fingerprint(state)
        for module in (cli, doctor):
            self.mock(module, "repo_root").return_value = root
            self.mock(module, "snapshot").return_value = state
        self.launch = self.mock(cli.subprocess, "Popen")
        self.launch.return_value.returncode = 0
        self.invoke("save", "--history", "keep", "--goal", "old", "--next", "later")
        self.invoke("save", "--goal", "current")
        self.data = json.loads(self.path.read_bytes())
        self.data["records"] = [{"command": ["PRIVATE_ARGV"], "exit_code": 7,
                                 "recorded_at": self.data["saved_at"], "changed_during_run": False,
                                 "fingerprint": state["fingerprint"]}]

    def mock(self, target, name):
        active = patch.object(target, name)
        self.addCleanup(active.stop)
        return active.start()

    def invoke(self, *args, expected=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(args), expected, err.getvalue())
        if expected in (2, 3):
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(err.getvalue())
        self.assertNotIn("PRIVATE_", out.getvalue() + err.getvalue())
        return out.getvalue()

    def write(self, **changes):
        raw = json.dumps(dict(self.data, **changes), ensure_ascii=True).encode()
        self.path.write_bytes(raw)
        return raw

    def assert_rejected(self, raw):
        mtime = self.path.stat().st_mtime_ns
        report = json.loads(self.invoke("doctor", "--json", expected=1))
        self.assertFalse(report["healthy"])
        self.assertEqual([item["status"] for item in report["checks"]], ["ok", "error"])
        for args in (("history", "--json"), ("save", "--next", "changed"),
                     ("save", "--history", "keep"), ("record", "--", "mock-only")):
            self.invoke(*args, expected=2)
            self.launch.assert_not_called()
            self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (raw, mtime))

    def test_damaged_history_blocks_record_before_launch_and_fails_doctor(self):
        entry, = self.data["handoff_history"]
        cases = {"null": None, "object": {}, "duplicate": [entry, entry], "overflow": [entry] * 21,
                 "modified": [dict(entry, self_reported=dict(entry["self_reported"], goal="PRIVATE_EDIT"))],
                 "surrogate": [dict(entry, self_reported=dict(entry["self_reported"], goal="\ud800"))]}
        for name, bad in cases.items():
            with self.subTest(history=name):
                self.assert_rejected(self.write(handoff_history=bad))

    def test_duplicate_history_field_cannot_hide_or_discard_a_retained_version(self):
        original = self.write()
        version = self.data["handoff_history"][0]["version"]
        old = json.loads(self.invoke("history", version, "--json"))
        self.assertEqual(old["self_reported"]["goal"], "old")

        # A last-key-wins decoder would show an empty list, then silently lose
        # the retained handoff on the next ordinary partial save.
        raw = original[:-1] + b', "handoff_history": []}'
        for args in (("history", "--json"), ("history", version, "--json"),
                     ("save", "--next", "changed"), ("save", "--history", "clear")):
            with self.subTest(args=args):
                self.path.write_bytes(raw)
                mtime = self.path.stat().st_mtime_ns
                self.invoke(*args, expected=2)
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (raw, mtime))

    def test_clear_repairs_only_after_matching_the_damaged_file_revision(self):
        stale = cli.sha(self.write())
        raw = self.write(handoff_history=[{"PRIVATE_FIELD": "\ud800"}])
        self.invoke("save", "--history", "clear", "--if-revision", stale, expected=3)
        self.assertEqual(self.path.read_bytes(), raw)
        self.invoke("save", "--history", "clear", "--if-revision", cli.sha(raw))
        repaired = json.loads(self.path.read_bytes())
        self.assertNotIn("handoff_history", repaired)
        for key in ("goal", "next_action", "done_claims", "blockers", "records"):
            self.assertEqual(repaired[key], self.data[key])
        self.assertTrue(json.loads(self.invoke("doctor", "--json"))["healthy"])
        self.launch.assert_not_called()

    def test_clear_checks_the_merged_fields_after_the_revision(self):
        version = self.data["handoff_history"][0]["version"]
        for inherited, args in (({}, ["--next", "\u3000"]), ({}, ["--goal", " \t"]),
                                ({"next_action": ["PRIVATE_BAD"]}, []), ({"goal": " "}, []),
                                ({"done_claims": "PRIVATE_BAD"}, []), ({"blockers": [1]}, []),
                                ({"done_claims": ["\ud800"]}, []), ({"blockers": ["\0"]}, [])):
            raw = self.write(**inherited)
            mtime = self.path.stat().st_mtime_ns
            for revision, code in ((cli.sha(b"stale"), 3), (cli.sha(raw), 2)):
                with (self.subTest(inherited=inherited, args=args, code=code),
                      patch.object(cli, "_write_checkpoint", wraps=cli._write_checkpoint) as write):
                    self.invoke("save", "--history", "clear", *args, "--if-revision", revision, expected=code)
                    write.assert_not_called()
                    self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (raw, mtime))
                    old = json.loads(self.invoke("history", version, "--json"))
                    self.assertEqual(old["self_reported"]["goal"], "old")

    def test_clear_accepts_explicit_repairs_and_empty_lists(self):
        raw = self.write(goal=["bad"], next_action="\u3000", done_claims="bad", blockers=[1])
        self.invoke("save", "--history", "clear", "--if-revision", cli.sha(raw),
                    "--goal", " fixed ", "--next", "review", "--clear-done", "--clear-blockers")
        saved = json.loads(self.path.read_bytes())
        self.assertNotIn("handoff_history", saved)
        self.assertEqual(saved["records"], self.data["records"])
        self.assertEqual(json.loads(self.invoke("read"))["self_reported"],
                         {"goal": " fixed ", "next_action": "review", "done": [], "blockers": []})

    def test_history_replace_failure_leaves_the_original_without_confirmation(self):
        raw = self.write()
        mtime = self.path.stat().st_mtime_ns
        for mode in ("keep", "clear"):
            err, out = StringIO(), StringIO()
            with (self.subTest(mode=mode), redirect_stdout(out), redirect_stderr(err),
                  patch.object(cli.os, "replace", side_effect=OSError("PRIVATE_FAILURE")) as replace):
                self.assertEqual(cli.main(["save", "--history", mode, "--next", "PRIVATE_NEXT"]), 2)
                replace.assert_called_once()
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (raw, mtime))
                self.assertEqual(out.getvalue(), "")
                self.assertIn("未保存", err.getvalue())
                self.assertNotIn("PRIVATE_", err.getvalue())

    def test_history_confirmation_failure_reports_exactly_one_committed_change(self):
        self.write()
        for i in range(19):
            self.invoke("save", "--history", "keep", "--next", str(i))
        full = self.path.read_bytes()
        entries = json.loads(full)["handoff_history"]
        self.assertEqual(len(entries), 20)
        for mode in ("keep", "clear"):
            args = ["save", "--history", mode, "--next", "PRIVATE_NEXT", "--if-revision", cli.sha(full)]
            for operation in ("write", "flush"):
                with self.subTest(mode=mode, operation=operation):
                    self.path.write_bytes(full)
                    err, out = StringIO(), StringIO()
                    with (redirect_stdout(out), redirect_stderr(err),
                          patch.object(out, operation, side_effect=OSError("PRIVATE_FAILURE")) as failed,
                          patch.object(cli.os, "replace", wraps=cli.os.replace) as replace):
                        self.assertEqual(cli.main(args), 2)
                        replace.assert_called_once()
                        failed.assert_called_once()
                    self.assertIn("已保存", err.getvalue())
                    self.assertIn("核对", err.getvalue())
                    self.assertIn("relay history", err.getvalue())
                    self.assertNotIn("PRIVATE_", out.getvalue() + err.getvalue())
                    committed = self.path.read_bytes()
                    saved = json.loads(committed)
                    self.assertEqual(saved["next_action"], "PRIVATE_NEXT")
                    self.assertEqual(saved["records"], self.data["records"])
                    if mode == "keep":
                        kept = saved["handoff_history"]
                        self.assertEqual(kept[:-1], entries[1:])
                        self.assertEqual(kept[-1]["self_reported"]["next_action"], "PRIVATE_NEXT")
                    else:
                        self.assertNotIn("handoff_history", saved)
                    self.invoke(*args, expected=3)
                    self.assertEqual(self.path.read_bytes(), committed)

    def test_clear_cannot_coerce_an_unsupported_file_version(self):
        for version in (True, 1.0, "1", 2):
            with self.subTest(version=version):
                raw = self.write(schema_version=version)
                self.assert_rejected(raw)
                self.invoke("save", "--history", "clear", "--if-revision", cli.sha(raw), expected=2)
                self.assertEqual(self.path.read_bytes(), raw)
        del self.data["handoff_history"]
        for version in (True, 1.0):
            raw = self.write(schema_version=version)
            self.invoke("save", "--history", "clear", expected=2)
            self.assertEqual(self.path.read_bytes(), raw)

    def test_legacy_and_valid_history_allow_one_append_preserving_earlier_evidence(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    for key in ("handoff_history", "saved_at", "done_claims", "blockers"):
                        del self.data[key]
                self.write()
                self.launch.reset_mock()
                self.assertTrue(json.loads(self.invoke("doctor", "--json"))["healthy"])
                self.invoke("record", "--", "mock-only")
                self.launch.assert_called_once_with(["mock-only"], cwd=self.path.parent.parent)
                result = json.loads(self.path.read_bytes())
                self.assertEqual(result["records"][:-1], self.data["records"])
                self.assertEqual(result["records"][-1]["command"], ["mock-only"])
                if legacy:
                    self.assertNotIn("handoff_history", result)
                else:
                    self.assertEqual(result["handoff_history"], self.data["handoff_history"])

    def test_even_clear_respects_a_shared_decoder_rejection(self):
        raw = self.write()[:-1] + b', "broken":'
        self.path.write_bytes(raw)
        self.assert_rejected(raw)
        with patch.object(cli, "_read_checkpoint", wraps=cli._read_checkpoint) as read:
            self.invoke("save", "--history", "clear", expected=2)
            read.assert_called_once_with(self.path.parent.parent)
        self.assertEqual(self.path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
