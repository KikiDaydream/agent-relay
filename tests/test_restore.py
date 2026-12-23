import contextlib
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

from relay import cli, history


class RestoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)
        self.command = [sys.executable, "-B", str(PROJECT / "run_relay.py")]
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "initial", "--allow-empty")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, timeout=30)

    def relay(self, *args, expected=0, cwd=None):
        result = subprocess.run([*self.command, *args], cwd=cwd or self.root,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                                capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, expected, (result.stdout, result.stderr))
        if expected in (2, 3):
            self.assertTrue(result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(result.stdout, "")
        return result.stdout

    def invoke(self, *args, expected=0):
        out, err = StringIO(), StringIO()
        with (patch.object(cli, "repo_root", return_value=self.root),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            self.assertEqual(cli.main(args), expected, err.getvalue())
        if expected:
            self.assertTrue(err.getvalue())
            self.assertEqual(out.getvalue(), "")
        return out.getvalue()

    def keep(self):
        self.invoke("save", "--history", "keep", "--goal", "最初", "--next", "复现")
        return history.load_history(self.root)[-1]["version"]

    def files(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.path.parent.iterdir()}

    def revision(self):
        return cli.sha(self.path.read_bytes())

    def test_restore_exact_version_clears_lists_and_keeps_evidence_and_worktree(self):
        child = self.root / "sub"
        child.mkdir()
        self.relay("save", "--goal", " 最初 ", "--next", "复现\n\x1b[2J", "--history", "keep")
        first = json.loads(self.relay("read"))["self_reported"]
        self.relay("save", "--goal", "第二版", "--next", "继续", "--done", "", "--done", "重复",
                   "--done", "重复", "--blocker", "阻碍", "--history", "keep")
        second = json.loads(self.relay("read"))["self_reported"]
        new, old = json.loads(self.relay("history", "--json"))["versions"]
        self.relay("save", "--goal", "未选留的草稿", "--blocker", "新的阻碍")
        self.relay("record", "--", sys.executable, "-B", "-c",
                   "with open('runs','ab') as f: f.write(b'x')\nraise SystemExit(7)", "PRIVATE", expected=1)
        before, revision = cli.load_versioned(self.root)
        self.git("add", "runs")
        (child / "untracked").write_bytes(b"work")
        current = cli.snapshot(self.root)
        self.assertNotEqual(current["fingerprint"], before["records"][0]["fingerprint"])
        index = (self.root / ".git" / "index").read_bytes()
        files = self.files()
        preview = self.relay("restore", old["version"], cwd=child)
        for token in (old["version"], old["saved_at"], revision, "未验证", " 最初 ", r"复现\n\x1b[2J",
                      "已完成：[]", "阻碍：[]"):
            self.assertIn(token, preview)
        for secret in ("PRIVATE", "未选留的草稿", "\x1b", "第二版"):
            self.assertNotIn(secret, preview)
        self.assertEqual(self.files(), files)
        for version, fields in [(old["version"], first), (new["version"], second)]:
            result = self.relay("restore", version, "--apply", "--if-revision", revision, cwd=child)
            self.assertEqual(result.count("已恢复交接草稿"), 1)
            self.assertNotIn("交接已保存：", result)
            self.assertIn("未验证", result)
            self.assertNotIn("PRIVATE", result)
            draft = json.loads(self.relay("read"))
            self.assertEqual(draft["self_reported"], fields)
            self.assertNotEqual(draft["revision"], revision)
            revision = draft["revision"]
            after = cli.load(self.root)
            self.assertEqual(after["records"], before["records"])
            self.assertEqual(after["handoff_history"], before["handoff_history"])
            self.assertEqual(after["snapshot"], current)
            self.assertNotIn("未选留的草稿", self.path.read_text(encoding="utf-8"))
            self.assertEqual((self.root / "runs").read_bytes(), b"x")
            self.assertEqual((child / "untracked").read_bytes(), b"work")
            self.assertEqual((self.root / ".git" / "index").read_bytes(), index)
        self.relay("save", "--if-revision", revision, "--next", "继续修改")
        self.assertEqual(json.loads(self.relay("read"))["self_reported"], dict(second, next_action="继续修改"))

    def test_preview_and_rejections_never_scan_or_create_lock(self):
        version = "h1-" + "a" * 64
        with patch.object(cli, "snapshot", side_effect=AssertionError):
            self.invoke("restore", version, expected=2)
            self.invoke("restore", version, "--apply", "--if-revision", "a" * 64, expected=2)
        self.assertFalse(self.path.parent.exists())
        version = self.keep()
        revision = self.revision()
        self.path.with_suffix(".lock").unlink()
        before = self.files()
        with (patch.object(cli, "snapshot", side_effect=AssertionError),
              patch.object(cli, "git", side_effect=AssertionError)):
            self.assertIn(revision, self.invoke("restore", version))
            for invalid in (version[:-1], version + "\n", version.upper(), "latest", revision, "h1-" + "0" * 64):
                self.invoke("restore", invalid, expected=2)
                self.invoke("restore", invalid, "--apply", "--if-revision", revision, expected=2)
            self.invoke("restore", version, "--apply", "--if-revision", "0" * 64, expected=3)
        self.assertEqual(self.files(), before)

    def test_cli_requires_both_full_options_once_and_an_existing_file_revision(self):
        version = self.keep()
        self.invoke("save", "--next", "不可覆盖")
        revision = self.revision()
        before = self.files()
        guard = ("--if-revision", revision)
        for args in [(), ("--apply", *guard), (version, version, "--apply", *guard),
                     (version, "--apply"), (version, *guard), (version, "--ap", *guard),
                     (version, "--apply", "--if-rev", revision), (version, "--apply", "--apply", *guard),
                     (version, "--apply", *guard, *guard), (version, "--apply", *guard, "--history", "keep")]:
            with self.subTest(args=args):
                self.relay("restore", *args, expected=2)
        for invalid in ("missing", "", version, revision[:-1], "F" * 64, revision + "\n"):
            self.invoke("restore", version, "--apply", "--if-revision", invalid, expected=2)
        self.assertEqual(self.files(), before)

    def test_evicted_or_cleared_version_cannot_fall_back_to_current(self):
        version = self.keep()
        with patch.object(cli, "snapshot", return_value=cli.snapshot(self.root)):
            for n in range(history.MAX_VERSIONS):
                self.invoke("save", "--history", "keep", "--next", str(n))
            latest = history.load_history(self.root)[-1]["version"]
            before = self.files()
            self.invoke("restore", version, "--apply", "--if-revision", self.revision(), expected=2)
            self.assertEqual(self.files(), before)
            stale = self.revision()
            self.invoke("save", "--history", "clear")
            before = self.files()
            self.invoke("restore", latest, expected=2)
            self.invoke("restore", latest, "--apply", "--if-revision", stale, expected=3)
            self.invoke("restore", latest, "--apply", "--if-revision", self.revision(), expected=2)
            self.assertEqual(self.files(), before)

    def test_ambiguous_json_must_not_silently_discard_evidence(self):
        version = self.keep()
        self.invoke("save", "--next", "当前")
        compact = json.dumps(cli.load(self.root), separators=(",", ":")).encode()
        for bad in (compact.replace(b'"records":[]', br'"records":[{"exit_code":7}],"rec\u006frds":[]'),
                    compact.replace(b'"handoff_history":', br'"handoff_hist\u006fry":[],"handoff_history":'),
                    compact.replace(b'"done":[]', b'"done":["hidden"],"done":[]'),
                    compact.replace(b'"records":[]', b'"extra":1e999,"records":[]')):
            self.path.write_bytes(bad)
            before = self.files()
            self.invoke("restore", version, expected=2)
            self.invoke("restore", version, "--apply", "--if-revision", self.revision(), expected=2)
            self.assertEqual(self.files(), before)
        self.path.write_bytes(compact)
        with patch.object(cli, "_read_checkpoint", wraps=cli._read_checkpoint) as read:
            self.assertIn(self.revision(), self.invoke("restore", version))
            read.assert_called_once_with(self.root)
        self.invoke("restore", version, "--apply", "--if-revision", self.revision())
        self.assertEqual(cli.load(self.root)["next_action"], "复现")

    def test_corruption_anywhere_in_history_or_checkpoint_fails_closed(self):
        version = self.keep()
        self.invoke("save", "--history", "keep", "--next", "私密")
        data = cli.load(self.root)
        first, second = data["handoff_history"]
        second["self_reported"]["next_action"] = "篡改"
        for raw in [b"{", b"\xff", b"[" * 3000 + b"]" * 3000, json.dumps(data).encode(),
                    json.dumps(dict(data, handoff_history=[first, first])).encode(),
                    json.dumps(dict(data, handoff_history=[first], records=[None])).encode(),
                    json.dumps(dict(data, handoff_history=[first], goal=" ")).encode(),
                    json.dumps(dict(data, handoff_history=[first], schema_version=True)).encode()]:
            self.path.write_bytes(raw)
            before = self.files()
            self.invoke("restore", version, expected=2)
            self.invoke("restore", version, "--apply", "--if-revision", self.revision(), expected=2)
            self.assertEqual(self.files(), before)

    def test_real_save_or_record_between_selection_and_write_wins(self):
        version = self.keep()
        self.invoke("save", "--goal", "当前")
        snapshot = cli.snapshot(self.root)
        for writer in [("save", "--next", "其他客户端", "--history", "keep"),
                       ("record", "--", sys.executable, "-B", "-c", "pass"),
                       ("save", "--history", "clear")]:
            with self.subTest(writer=writer):
                revision = self.revision()
                winning = {}

                def race(root):
                    self.relay(*writer)
                    winning.update(self.files())
                    return snapshot

                with patch.object(cli, "snapshot", side_effect=race) as scan:
                    self.invoke("restore", version, "--apply", "--if-revision", revision, expected=3)
                scan.assert_called_once_with(self.root)
                self.assertEqual(self.files(), winning)
                self.relay("restore", version, "--apply", "--if-revision", revision, expected=3)
                self.assertEqual(self.files(), winning)

    def test_record_in_progress_cannot_overwrite_restored_draft(self):
        version = self.keep()
        self.invoke("save", "--next", "当前")
        # record releases the lock during execution. Restore from the child
        # so the revision definitely changes before record tries to append.
        command = [*self.command, "restore", version, "--apply", "--if-revision", self.revision()]
        result = subprocess.run([*self.command, "record", "--", *command], cwd=self.root,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                                capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("未记录结果", result.stderr)
        self.assertIn("已恢复交接草稿", result.stdout)
        after = cli.load(self.root)
        self.assertEqual(after["next_action"], "复现")
        self.assertEqual(after["records"], [])
        self.assertEqual([e["version"] for e in after["handoff_history"]], [version])

    def test_snapshot_and_atomic_replace_failure_leave_previous_generation_intact(self):
        version = self.keep()
        self.invoke("save", "--next", "当前")
        before = self.files()
        for failure, expected in ((patch.object(cli, "snapshot", side_effect=cli.RelayError("git failed")), "git failed"),
                                  (patch.object(cli.os, "replace", side_effect=OSError("PRIVATE_FAILURE")), "未保存")):
            out, err = StringIO(), StringIO()
            with (failure as mocked, patch.object(cli, "repo_root", return_value=self.root),
                  contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
                self.assertEqual(cli.main(["restore", version, "--apply", "--if-revision", self.revision()]), 2)
            mocked.assert_called_once()
            self.assertEqual(self.files(), before)
            self.assertEqual(out.getvalue(), "")
            self.assertIn(expected, err.getvalue())
            self.assertNotIn("已保存", err.getvalue())
            self.assertNotIn("PRIVATE_FAILURE", err.getvalue())

    def test_restore_confirmation_is_written_once_and_distinguishes_committed_failures(self):
        version = self.keep()
        self.invoke("save", "--goal", "PRIVATE_DRAFT", "--history", "keep")
        self.invoke("record", "--", sys.executable, "-B", "-c", "pass", "PRIVATE_COMMAND")
        raw = self.path.read_bytes()
        before = json.loads(raw)
        args = ["restore", version, "--apply", "--if-revision", cli.sha(raw)]
        for failure in ("write", "flush", "short", None):
            with self.subTest(failure=failure):
                self.path.write_bytes(raw)
                out, err = StringIO(), StringIO()
                with (patch.object(cli, "repo_root", return_value=self.root),
                      contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                      patch.object(out, "write", wraps=out.write) as write,
                      patch.object(out, "flush", wraps=out.flush) as flush,
                      patch.object(cli.os, "replace", wraps=cli.os.replace) as replace):
                    if failure == "short":
                        write.return_value = 1
                    elif failure == "write":
                        write.side_effect = OSError("PRIVATE_FAILURE")
                    elif failure == "flush":
                        flush.side_effect = ValueError("PRIVATE_FAILURE")
                    code = cli.main(args)
                replace.assert_called_once()
                saved = cli.load(self.root)
                self.assertEqual(saved["goal"], "最初")
                self.assertEqual(saved["records"], before["records"])
                self.assertEqual(saved["handoff_history"], before["handoff_history"])
                self.assertEqual(code, 2 if failure else 0, err.getvalue())
                self.assertNotIn("PRIVATE_", out.getvalue() + err.getvalue())
                write.assert_called_once()
                if failure in (None, "flush"):
                    flush.assert_called_once()
                if failure:
                    self.assertEqual(err.getvalue().count("已保存"), 1)
                    for text in ("确认", "relay read", "核对", "勿直接重试"):
                        self.assertIn(text, err.getvalue())
                    committed = self.files()
                    self.invoke(*args, expected=3)
                    self.assertEqual(self.files(), committed)
                else:
                    self.assertEqual(err.getvalue(), "")
                    for text in (version, str(self.path), "自述，未验证", "命令记录保持不变", "已保留原交接历史"):
                        self.assertEqual(out.getvalue().count(text), 1)

    def test_closed_confirmation_pipe_reports_saved_restore_without_shutdown_retry(self):
        version = self.keep()
        self.invoke("save", "--next", "当前")
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("PYTHONUNBUFFERED", None)
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as output:
            result = subprocess.run([*self.command, "restore", version, "--apply", "--if-revision", self.revision()],
                                    cwd=self.root, env=env, stdout=output, stderr=subprocess.PIPE,
                                    encoding="utf-8", timeout=30)
        self.assertEqual(cli.load(self.root)["next_action"], "复现")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("已保存", result.stderr)
        self.assertIn("relay read", result.stderr)


if __name__ == "__main__":
    unittest.main()
