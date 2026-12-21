import http.client
import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import sys

from relay import cli
from relay.cli import record, save
from relay.ui import RelayServer


class BrowserUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        git("init", "-q")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test")
        (self.root / "app.py").write_text("print(1)\n", encoding="utf-8")
        git("add", "app.py")
        git("commit", "-qm", "initial")
        self.server = RelayServer(self.root)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            conn.close()

    def test_raw_branch_bytes_and_legacy_snapshot_in_text_and_http(self):
        args = argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[])
        save(self.root, args)
        data = cli.load(self.root)
        saved = data["snapshot"]
        del saved["branch_ref"], saved["fingerprint"]
        payload = json.dumps(saved, sort_keys=True, separators=(",", ":")).encode()
        saved["fingerprint"] = hashlib.sha256(payload).hexdigest()
        cli.write(self.root, data)
        path = cli.path_for(self.root)
        run = subprocess.run

        def raw_head(args, **kwargs):
            if "symbolic-ref" in args:
                return subprocess.CompletedProcess(args, 0, raw + b"\n", b"")
            return run(args, **kwargs)

        def read_views():
            before = path.read_bytes(), path.stat().st_mtime_ns
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["resume"]), 0)
            status, page = self.request("GET", "/")
            self.assertEqual(status, 200, page)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            self.assertIn("<a&b>", output.getvalue())
            self.assertIn("&lt;a&amp;b&gt;", page)
            self.assertNotIn("<a&b>", page)
            return output.getvalue(), page

        with patch.object(cli, "repo_root", return_value=self.root), patch.object(subprocess, "run", raw_head):
            raw = b"refs/heads/<a&b>\xff"
            for view in read_views():
                self.assertIn("无法确认保存时的分支身份", view)
                self.assertIn(r"\xff", view)
            self.assertEqual(cli.main(["save"]), 0)
            self.assertEqual(cli.main(["record", "--", "git", "rev-parse", "HEAD"]), 0)
            first = cli.load(self.root)["snapshot"]
            self.assertEqual(first["branch_ref"], "hex:" + raw.hex())
            for view in read_views():
                self.assertIn("对应当前快照", view)
            fingerprints = {first["fingerprint"]}
            for raw, label in [(b"refs/heads/<a&b>\xfe", r"\xfe"), ("refs/heads/<a&b>\ufffd".encode(), "\ufffd")]:
                with self.subTest(raw=raw):
                    for view in read_views():
                        self.assertIn(label, view)
                        self.assertIn("分支已变化", view)
                        self.assertIn("可能过期", view)
                    state = cli.snapshot(self.root)
                    self.assertNotIn(state["fingerprint"], fingerprints)
                    fingerprints.add(state["fingerprint"])
            self.assertEqual(state["branch_ref"], "refs/heads/<a&b>\ufffd")

    def test_symbolic_ref_error_in_http_preserves_checkpoint(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = cli.path_for(self.root)
        before = path.read_bytes(), path.stat().st_mtime_ns
        body = urlencode({"token": self.server.token, "goal": "新任务", "next": "检查"})
        with patch.object(cli, "read_branch_ref", side_effect=cli.RelayError("symbolic-ref <failed>")):
            for method, url, payload, expected in [("GET", "/", None, 500), ("POST", "/save", body, 400)]:
                status, page = self.request(method, url, payload, {"Content-Type": "application/x-www-form-urlencoded"})
                self.assertEqual(status, expected)
                self.assertIn("symbolic-ref &lt;failed&gt;", page)
                self.assertNotIn("<failed>", page)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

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


if __name__ == "__main__":
    unittest.main()
