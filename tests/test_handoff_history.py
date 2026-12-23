import argparse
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

from relay import cli, history, ui


class HandoffHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)
        self.command = [sys.executable, "-B", str(PROJECT / "run_relay.py")]
        self.env = dict(os.environ, PYTHONIOENCODING="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "initial", "--allow-empty"], cwd=self.root, check=True)

    def relay(self, *args, expected=0, cwd=None):
        result = subprocess.run([*self.command, *args], cwd=cwd or self.root, env=self.env,
                                capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected:
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def invoke(self, *args, expected=0):
        out, err = StringIO(), StringIO()
        with patch.object(cli, "repo_root", return_value=self.root), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(args), expected, err.getvalue())
        if expected:
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(err.getvalue())
        return out.getvalue()

    def keep(self):
        self.invoke("save", "--history", "keep", "--goal", "首次", "--next", "复查")
        return history.load_history(self.root)[0]["version"]

    def files(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.path.parent.iterdir()}

    def test_new_session_can_select_an_older_save_without_exposing_or_replaying_commands(self):
        child = self.root / "subdir"
        child.mkdir()
        self.relay("save", "--goal", "过期问题", "--next", "验证", "--done", "一", "--done", "二",
                   "--blocker", "私有阻碍", "--history", "keep")
        draft = json.loads(self.relay("read"))
        first = json.loads(self.relay("history", "--json"))["versions"][0]
        self.assertEqual(set(first), {"version", "saved_at"})
        self.assertRegex(first["version"], r"^h1-[0-9a-f]{64}$")
        self.relay("record", "--", sys.executable, "-B", "-c",
                   "with open('runs','ab') as f: f.write(b'x')", "PRIVATE_ARG")
        records = json.loads(self.path.read_bytes())["records"]
        self.relay("save", "--history", "keep", "--next", "下一步", "--clear-blockers")
        self.relay("save", "--history", "keep", "--next", "第三步", "--clear-done")
        self.relay("save", "--goal", "当前目标")
        raw = json.loads(self.path.read_bytes())
        self.assertEqual(raw["records"], records)
        self.assertNotIn("PRIVATE_ARG", json.dumps(raw["handoff_history"]))
        for entry in raw["handoff_history"]:
            self.assertEqual(set(entry), {"version", "nonce", "saved_at", "self_reported"})
        resume = self.relay("resume", "--json")
        checks = self.relay("checks", "--json")
        self.assertNotIn("handoff_history", resume)
        self.assertNotIn("私有阻碍", json.dumps(json.loads(resume), ensure_ascii=False))
        for token in (None, "local"):
            self.assertNotIn("私有阻碍", ui.render(self.root, token))
        before = self.files()
        listing = self.relay("history", cwd=child)
        rows = json.loads(self.relay("history", "--json", cwd=child))["versions"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[-1], first)
        self.assertEqual([r["version"] for r in rows], [line.split()[0] for line in listing.splitlines()])
        self.assertNotIn("私有阻碍", listing)
        self.assertNotIn("过期问题", listing)
        detail = self.relay("history", first["version"], cwd=child)
        self.assertIn("自述，未验证", detail)
        self.assertIn("私有阻碍", detail)
        self.assertNotIn("当前目标", detail)
        self.assertNotIn("PRIVATE_ARG", detail)
        old = json.loads(self.relay("history", first["version"], "--json", cwd=child))
        self.assertEqual(old, {**first, "schema_version": 1, "self_reported": draft["self_reported"]})
        middle = json.loads(self.relay("history", rows[1]["version"], "--json"))
        self.assertEqual(middle["self_reported"], dict(draft["self_reported"], next_action="下一步", blockers=[]))
        self.assertEqual(self.files(), before)
        self.assertEqual(self.relay("resume", "--json"), resume)
        self.assertEqual(self.relay("checks", "--json"), checks)
        self.assertEqual((self.root / "runs").read_bytes(), b"x")

    def test_missing_and_legacy_without_lock_never_backfill_or_scan(self):
        missing = "h1-" + "0" * 64
        self.assertEqual(json.loads(self.relay("history", "--json")), {"schema_version": 1, "versions": []})
        self.relay("history", missing, expected=2)
        self.assertFalse(self.path.parent.exists())
        self.invoke("save", "--goal", "旧文字", "--next", "继续")
        data = json.loads(self.path.read_bytes())
        self.assertNotIn("handoff_history", data)
        for key in ("saved_at", "done_claims", "blockers"):
            del data[key]
        self.path.write_bytes(json.dumps(data).encode())
        self.path.with_suffix(".lock").unlink()
        before = self.files()
        with patch.object(cli, "snapshot", side_effect=AssertionError):
            self.assertEqual(json.loads(self.invoke("history", "--json"))["versions"], [])
            self.invoke("history", missing, "--json", expected=2)
        self.assertEqual(self.files(), before)
        self.invoke("save", "--history", "keep", "--goal", "新文字")
        self.assertNotIn("旧文字", self.path.read_text(encoding="utf-8"))
        version = history.load_history(self.root)[0]["version"]
        self.path.with_suffix(".lock").unlink()
        before = self.files()
        with patch.object(cli, "git", side_effect=AssertionError):
            self.assertIn("新文字", self.invoke("history", version))
        self.assertEqual(self.files(), before)

    def test_exact_ids_only_and_no_fallback_or_write(self):
        version = self.keep()
        revision = json.loads(self.invoke("read"))["revision"]
        before = self.files()
        for invalid in ("", "latest", "missing", revision, version.upper(), version[:-1], version + "\n",
                        "h1-" + "a" * 64, "../checkpoint.json"):
            with self.subTest(invalid=invalid):
                self.invoke("history", invalid, "--json", expected=2)
        self.relay("history", version, version, expected=2)
        self.invoke("save", "--if-revision", version, "--history", "keep", expected=2)
        self.invoke("save", "--history", "keep", "--history", "clear", expected=2)
        self.assertEqual(self.files(), before)

    def test_retention_uses_successful_save_order_even_at_equal_or_decreasing_times(self):
        with (patch.object(cli, "snapshot", return_value={}),
              patch.object(cli, "now", return_value="2026-12-22T02:03:04+00:00") as clock):
            ids = []
            for i in range(21):
                if i == 20:
                    clock.return_value = "2026-12-21T00:00:00+00:00"
                result = self.invoke("save", "--history", "keep", "--goal", "一样", "--next", "重复")
                version = history.load_history(self.root)[-1]["version"]
                self.assertIn(version, result)
                ids.append(version)
        self.assertEqual(len(set(ids)), 21)
        rows = json.loads(self.invoke("history", "--json"))["versions"]
        self.assertEqual([row["version"] for row in rows], ids[:0:-1])
        self.invoke("history", ids[0], "--json", expected=2)
        self.invoke("history", ids[1])

    def test_only_explicitly_selected_text_survives_replacement_and_clear_removes_it(self):
        self.invoke("save", "--goal", "敏感", "--next", "未选留", "--done", "已删除")
        self.invoke("save", "--goal", "公开", "--next", "换行\n\x1b[2J", "--clear-done", "--history", "keep")
        version = history.load_history(self.root)[0]["version"]
        self.assertIn(r"换行\n\x1b[2J", self.invoke("history", version))
        # Web forms call save with no CLI-only options.
        with redirect_stdout(StringIO()):
            cli.save(self.root, argparse.Namespace(goal="网页草稿", next_action="其他", done=[], blocker=[]))
        self.invoke("save", "--goal", "当前")
        stored = self.path.read_text(encoding="utf-8")
        for removed in ("敏感", "未选留", "已删除", "网页草稿"):
            self.assertNotIn(removed, stored)
        self.assertIn("公开", self.invoke("history", version))
        self.invoke("save", "--history", "clear")
        self.invoke("history", version, expected=2)
        self.assertNotIn("公开", self.path.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(self.invoke("read"))["self_reported"]["goal"], "当前")

    def test_save_failure_or_conflict_keeps_one_atomic_generation(self):
        version = self.keep()
        revision = json.loads(self.invoke("read"))["revision"]
        self.invoke("save", "--history", "keep", "--next", "更新")
        before = self.files()
        for mode in ("keep", "clear"):
            args = ("save", "--history", mode, "--next", "不应写入")
            self.invoke(*args, "--if-revision", revision, expected=3)
            with patch.object(cli.os, "replace", side_effect=OSError("replace failed")):
                self.invoke(*args, expected=2)
            self.assertEqual(self.files(), before)
        self.invoke("save", "--history", "keep", "--goal", "大" * 22000, expected=2)
        self.assertEqual(self.files(), before)
        self.invoke("history", version)

    def test_invalid_new_payload_or_repeated_id_never_evicts_a_version(self):
        with (patch.object(cli, "now", return_value="2026-12-22T02:03:04+00:00"),
              patch.object(history.secrets, "token_hex", return_value="1" * 32)):
            version = self.keep()
            before = self.files()
            self.invoke("save", "--history", "keep", expected=2)
            self.invoke("save", "--history", "keep", "--goal", "  ", expected=2)
            self.assertEqual(self.files(), before)
            self.assertIn("首次", self.invoke("history", version))

    def test_two_conditional_writers_cannot_publish_a_losing_version(self):
        original = self.keep()
        revision = json.loads(self.invoke("read"))["revision"]
        args = [*self.command, "save", "--history", "keep", "--if-revision", revision, "--next"]
        with (subprocess.Popen([*args, "A"], cwd=self.root, env=self.env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE) as a,
              subprocess.Popen([*args, "B"], cwd=self.root, env=self.env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE) as b):
            outputs = [p.communicate(timeout=30) for p in (a, b)]
        self.assertEqual(sorted((a.returncode, b.returncode)), [0, 3], outputs)
        first, second = history.load_history(self.root)
        self.assertEqual(first["version"], original)
        self.assertEqual(second["self_reported"]["next_action"], "A" if a.returncode == 0 else "B")
        self.assertEqual(second["self_reported"], json.loads(self.invoke("read"))["self_reported"])

    def test_corrupt_or_ambiguous_history_is_rejected_before_output_or_overwrite(self):
        version = self.keep()
        self.invoke("save", "--history", "keep", "--next", "私有内容")
        data = json.loads(self.path.read_bytes())
        first, last = data["handoff_history"]
        fields = last["self_reported"]
        for damaged in (None, {}, [last] * 21, [first, first], [first, 1], [first, dict(last, version=version)],
                        [first, dict(last, saved_at="私有内容")], [dict(first, records=[])],
                        [first, dict(last, self_reported=dict(fields, goal="替换"))],
                        [first, dict(last, self_reported=dict(fields, done=[None]))]):
            with self.subTest(damaged=damaged):
                self.path.write_bytes(json.dumps(dict(data, handoff_history=damaged)).encode())
                before = self.files()
                self.invoke("history", version, "--json", expected=2)
                self.invoke("history", expected=2)
                self.invoke("save", "--history", "keep", expected=2)
                self.invoke("save", expected=2)
                self.assertEqual(self.files(), before)
        self.invoke("save", "--history", "clear")
        self.assertEqual(history.load_history(self.root), [])

    def test_unreadable_checkpoint_or_lock(self):
        version = self.keep()
        data = json.loads(self.path.read_bytes())
        lock = self.path.with_suffix(".lock")
        lock.unlink()
        lock.mkdir()
        self.invoke("history", version, expected=2)
        lock.rmdir()
        for raw in (b"{", b"\xff", b"[" * 3000 + b"]" * 3000, json.dumps(dict(data, schema_version=True)).encode()):
            self.path.write_bytes(raw)
            self.invoke("history", version, "--json", expected=2)
            self.assertEqual(self.path.read_bytes(), raw)
        self.path.unlink()
        self.path.mkdir()
        self.invoke("history", "--json", expected=2)
        self.assertFalse(lock.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks and FIFOs")
    def test_history_refuses_a_link_or_fifo_without_reading_it(self):
        version = self.keep()
        target = self.path.rename(self.root / "outside")
        self.path.symlink_to(target)
        self.relay("history", version, expected=2)
        self.path.unlink()
        os.mkfifo(self.path)
        self.relay("history", version, expected=2)
        self.relay("save", "--history", "keep", expected=2)

    def test_history_rejects_redirected_storage(self):
        version = self.keep()
        alias = self.path.parent
        target = alias.rename(self.root / "redirected")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(alias))
            self.addCleanup(alias.rmdir)
        else:
            alias.symlink_to(target, target_is_directory=True)
            self.addCleanup(alias.unlink)
        before = self.files()
        self.invoke("history", version, expected=2)
        self.invoke("save", "--history", "keep", expected=2)
        self.invoke("save", "--history", "clear", expected=2)
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main()
