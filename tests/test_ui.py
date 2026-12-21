import argparse
from contextlib import ExitStack, redirect_stdout
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from relay import cli
from relay.cli import path_for, record, resume, save, snapshot, write
from relay.ui import RelayServer


class BrowserUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("config", "core.autocrlf", "false")
        (self.root / "app.py").write_text("print(1)\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-qm", "initial")
        self.server = RelayServer(self.root)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def git(self, *args, input=None):
        return subprocess.run(["git", "-C", str(self.root), *args], input=input,
                              check=True, capture_output=True).stdout

    def views(self):
        path = path_for(self.root)
        before = path.read_bytes()
        text = io.StringIO()
        with redirect_stdout(text):
            self.assertEqual(resume(self.root), 0)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200, page)
        self.assertEqual(path.read_bytes(), before)
        return text.getvalue(), page

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            conn.close()

    def test_empty_save_and_detect_drift(self):
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("尚未保存", page)
        body = urlencode({"token": self.server.token, "goal": "修复缓存", "next": "检查测试", "done": "修改一\n修改二", "blocker": "失败"})
        status, _ = self.request("POST", "/save", body, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 303)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())
        status, page = self.request("GET", "/")
        self.assertIn("快照一致", page)
        self.assertIn("修复缓存", page)
        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("工作区已变化", page)
        self.assertIn("app.py", page)

    def test_rejects_cross_origin_and_escapes_untrusted_text(self):
        body = urlencode({"token": self.server.token, "goal": "<script>alert(1)</script>", "next": "测试"})
        status, _ = self.request("POST", "/save", body, {"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://example.invalid"})
        self.assertEqual(status, 403)
        bad = urlencode({"token": "wrong", "goal": "x", "next": "y"})
        status, _ = self.request("POST", "/save", bad, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 403)
        status, _ = self.request("POST", "/save", body, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 303)
        status, page = self.request("GET", "/")
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        status, _ = self.request("GET", "/", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)

    def test_shows_recorded_failure_and_when_it_becomes_stale(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        result = record(self.root, argparse.Namespace(command=[sys.executable, "-c", "import sys; sys.exit(7)"]))
        self.assertEqual(result, 1)
        _, page = self.request("GET", "/")
        self.assertIn("退出码 7", page)
        self.assertIn("对应当前快照", page)
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        _, page = self.request("GET", "/")
        self.assertIn("可能过期或执行期间文件变化", page)

    def test_staging_empty_intent_to_add_changes_snapshot_and_command_badge(self):
        (self.root / "empty.txt").touch()
        subprocess.run(["git", "add", "-N", "--", "empty.txt"], cwd=self.root, check=True)
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        command = ["git", "diff", "--cached", "--quiet", "--", "empty.txt"]
        self.assertEqual(record(self.root, argparse.Namespace(command=command)), 0)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("快照一致", page)
        self.assertIn("对应当前快照", page)
        self.assertEqual(self.request("GET", "/"), (status, page))

        subprocess.run(["git", "add", "--", "empty.txt"], cwd=self.root, check=True)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("工作区已变化", page)
        self.assertIn("暂存区已变化", page)
        self.assertIn(" ".join(command), page)
        self.assertIn("退出码 0", page)
        self.assertIn("可能过期", page)
        self.assertNotIn("对应当前快照", page)

    def test_replaced_empty_tree_does_not_hide_staging_or_affect_user_command(self):
        empty = self.root / "empty"
        empty.write_bytes(b"nonempty\n")
        self.git("add", "--", "empty")
        tree = self.git("write-tree").strip().decode()
        baseline = self.git("hash-object", "-w", "-t", "tree", "--stdin", input=b"").strip().decode()
        self.git("reset", "-q", "--", "empty")
        empty.write_bytes(b"")
        self.git("replace", baseline, tree)
        self.git("add", "-N", "--", "empty")
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        check = ["git", "diff", "--cached", "--quiet", "--", "empty"]
        self.assertEqual(record(self.root, argparse.Namespace(command=check)), 0)
        for view in self.views():
            self.assertIn("对应当前快照", view)
        self.git("add", "--", "empty")
        for view in self.views():
            self.assertIn("暂存区已变化", view)
            self.assertIn("退出码 0", view)
            self.assertIn("可能过期", view)
            self.assertNotIn("对应当前快照", view)
        self.assertEqual(record(self.root, argparse.Namespace(command=check)), 1)
        self.assertEqual(self.git("rev-parse", "refs/replace/" + baseline).strip().decode(), tree)

        # Git can serve the empty tree from memory even when replaced.
        # Use the initial tree (only app.py) to test the user's command.
        original = self.git("rev-parse", "HEAD^{tree}").strip().decode()
        self.git("replace", original, tree)
        probe = ["git", "cat-file", "-e", original + ":empty"]
        self.assertEqual(subprocess.run(probe, cwd=self.root).returncode, 0)
        self.assertEqual(record(self.root, argparse.Namespace(command=probe)), 0)
        self.git("replace", "-d", original)
        self.assertEqual(subprocess.run(probe, cwd=self.root, capture_output=True).returncode, 128)
        codes = [r["exit_code"] for r in json.loads(path_for(self.root).read_bytes())["records"]]
        self.assertEqual(codes, [0, 1, 0])

    def legacy_checkpoint(self, command, code):
        # Reconstruct the pre-#5 stage-only format, without any new metadata.
        saved = snapshot(self.root)
        del saved["fingerprint"]
        saved["index"] = hashlib.sha256(self.git("ls-files", "--stage", "-z").rstrip(b"\0")).hexdigest()
        payload = json.dumps(saved, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
        saved["fingerprint"] = hashlib.sha256(payload).hexdigest()
        old = {"command": command, "exit_code": code, "fingerprint": saved["fingerprint"],
               "recorded_at": "2026-01-01", "changed_during_run": False}
        write(self.root, {"schema_version": 1, "snapshot": saved, "records": [old], "goal": "任务", "next_action": "继续"})
        return old

    def test_clean_legacy_handoff_is_unknown_until_saved_and_recorded_again(self):
        command = [sys.executable, "-B", "-c", "open('.agent-relay/ran', 'w').close(); raise SystemExit(7)"]
        old = self.legacy_checkpoint(command, 7)
        for view in self.views():
            self.assertIn("旧格式无法确认", view)
            self.assertNotIn("暂存区已变化", view)
            self.assertNotIn("工作区已变化", view)
            self.assertNotIn("相对保存时：已变化", view)
            self.assertIn("退出码 7", view)
            self.assertNotIn("对应当前快照", view)
        self.assertFalse((self.root / ".agent-relay" / "ran").exists())

        body = urlencode({"token": self.server.token, "goal": "任务", "next": "继续"})
        self.assertEqual(self.request("POST", "/save", body, {"Content-Type": "application/x-www-form-urlencoded"})[0], 303)
        for view in self.views():
            self.assertNotIn("无法确认", view)
            self.assertIn("可能过期", view)
            self.assertNotIn("对应当前快照", view)
        self.assertEqual(record(self.root, argparse.Namespace(command=command)), 1)
        for view in self.views():
            self.assertEqual(view.count("退出码 7"), 2)
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertIn("可能过期", view)
        records = json.loads(path_for(self.root).read_bytes())["records"]
        self.assertEqual(records[0], old)
        self.assertEqual(records[1]["exit_code"], 7)

    def test_legacy_empty_intent_is_ambiguous_but_other_staging_is_detectable(self):
        (self.root / "empty").touch()
        self.git("add", "-N", "--", "empty")
        command = ["git", "diff", "--cached", "--quiet", "--", "empty"]
        self.legacy_checkpoint(command, 0)
        self.git("add", "--", "empty")
        for view in self.views():
            self.assertIn("旧格式无法确认", view)
            self.assertNotIn("暂存区已变化", view)
            self.assertNotIn("对应当前快照", view)
            self.assertIn("退出码 0", view)
        self.assertEqual(record(self.root, argparse.Namespace(command=command)), 1)
        for view in self.views():
            self.assertIn("退出码 1", view)
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertIn("可能过期", view)
        self.git("update-index", "--chmod=+x", "--", "app.py")
        for view in self.views():
            self.assertIn("暂存区已变化", view)
            self.assertNotIn("对应当前快照", view)

    def test_missing_legacy_fields_do_not_imply_a_staging_change(self):
        write(self.root, {"schema_version": 1, "snapshot": {}, "records": [{"exit_code": 7}]})
        for view in self.views():
            self.assertIn("无法确认", view)
            self.assertIn("退出码 7", view)
            self.assertNotIn("暂存区已变化", view)
            self.assertNotIn("对应当前快照", view)

    def test_worktree_alias_and_its_real_target_stay_stable_in_browser(self):
        with tempfile.TemporaryDirectory() as outside, ExitStack() as cleanup:
            alias = self.root / "local-temp"
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(outside, str(alias))
                cleanup.callback(alias.rmdir)
            else:
                alias.symlink_to(outside, target_is_directory=True)
                cleanup.callback(alias.unlink)
            for folder in (str(alias), outside):
                with self.subTest(folder=folder), patch.object(tempfile, "tempdir", folder):
                    save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
                    command = ["git", "diff", "--cached", "--quiet", "--", "empty"]
                    self.assertEqual(record(self.root, argparse.Namespace(command=command)), 0)
                    text, page = self.views()
                    self.assertIn("未发现变化", text)
                    self.assertIn("快照一致", page)
                    self.assertIn("对应当前快照", page)
                    self.assertNotIn("可能过期", page)
                    self.assertEqual(self.views(), (text, page))

    def test_snapshot_error_in_browser_preserves_handoff(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = path_for(self.root)
        before = path.read_bytes()
        git = cli.git

        def broken_index(root, *args, **kwargs):
            raw = git(root, *args, **kwargs)
            return raw.replace(b"flags:", b"unknown:") if "--debug" in args else raw

        body = urlencode({"token": self.server.token, "goal": "新任务", "next": "继续"})
        with patch.object(cli, "git", broken_index):
            status, page = self.request("GET", "/")
            self.assertEqual(status, 500)
            self.assertIn("--debug", page)
            status, page = self.request("POST", "/save", body, {"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(status, 400)
            self.assertIn("--debug", page)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
