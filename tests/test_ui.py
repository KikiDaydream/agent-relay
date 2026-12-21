import http.client
import argparse
import json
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

    def test_record_directories_are_escaped_and_read_only(self):
        folder = self.root / "项目 🧪 A & B's"
        folder.mkdir()
        relay = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "run_relay.py")]
        subprocess.run([*relay, "save", "--goal", "任务", "--next", "继续"], cwd=folder, check=True, capture_output=True)
        for options in ([], ["--here"]):
            subprocess.run([*relay, "record", *options, "--", sys.executable, "-B", "-c",
                            "from pathlib import Path; Path('runs').open('a').write('x')"],
                           cwd=folder, check=True, capture_output=True)
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(checkpoint.read_bytes())
        legacy = data["records"][0].copy()
        del legacy["cwd"]
        labels = (".（仓库根目录）", ".（旧版固定在仓库根目录执行）")
        data["records"].extend([legacy, dict(legacy, cwd='<b>"test"</b>\nnext')])
        data["records"].extend(dict(legacy, cwd=label) for label in labels)
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
        before = checkpoint.read_bytes()
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200, page)
        self.assertIn("执行目录：&quot;项目 🧪 A &amp; B&#x27;s&quot;", page)
        for label in labels:
            self.assertIn(f"执行目录：{label}</div>", page)
            self.assertIn(f"执行目录：&#x27;{label}&#x27;</div>", page)
        self.assertIn(r"&lt;b&gt;&quot;test&quot;&lt;/b&gt;\nnext", page)
        self.assertNotIn('<b>"test"</b>', page)
        self.assertEqual(checkpoint.read_bytes(), before)
        for directory in (self.root, folder):
            self.assertEqual((directory / "runs").read_text(), "x")


if __name__ == "__main__":
    unittest.main()
