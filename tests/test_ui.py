import http.client
import argparse
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.parse import urlencode
import sys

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


if __name__ == "__main__":
    unittest.main()
