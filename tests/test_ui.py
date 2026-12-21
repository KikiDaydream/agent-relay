import http.client
import argparse
import json
import os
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

    def test_damaged_records_are_isolated_in_text_and_http(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        valid = {"command": ["first", ""], "exit_code": 0, "recorded_at": "2026-01-01",
                 "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        damaged = [
            None,
            *[dict(valid, exit_code=code) for code in (False, 0.0, True, "0", None)],
            *[dict(valid, command=argv) for argv in ("abc", [], [""], ["abc", 1], ["a\0b"], None)],
            *[dict(valid, recorded_at=value) for value in ([], None, " ")],
            dict(valid, changed_during_run=0),
            {"exit_code": 7},
        ]
        data["records"] = [valid, *damaged, dict(valid, command=["last"], exit_code=7)]
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_bytes(), path.stat().st_mtime_ns

        launcher = Path(__file__).resolve().parents[1] / "run_relay.py"
        result = subprocess.run([sys.executable, "-X", "utf8", str(launcher), "resume"], cwd=self.root,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200, page)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

        for output in (result.stdout, page):
            for number in range(2, len(damaged) + 2):
                self.assertIn(f"第 {number} 条命令记录", output)
            self.assertIn("第 2 条命令记录无效", output)
            self.assertIn(f"第 {len(damaged) + 1} 条命令记录不完整（退出码 7）", output)
            self.assertEqual(output.count("对应当前快照"), 2)
            self.assertEqual(output.count("退出码 7"), 2)
        self.assertEqual(result.stdout.count("通过"), 1)
        self.assertIn("first '': 通过（退出码 0", result.stdout)
        self.assertIn("last: 失败（退出码 7", result.stdout)
        self.assertEqual(page.count('class="pill ok">退出码 0'), 1)
        self.assertLess(page.index(">last<"), page.index(">first "))

    def test_isolated_surrogates_do_not_hide_valid_history(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        marker = self.root / "unexpected-rerun"
        command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"]
        first = {"command": [*command, 'first<ok>&"🚀'], "exit_code": 0, "recorded_at": "开始🌏",
                 "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        last = dict(first, command=[*command, "last"], exit_code=7, recorded_at='结束<ok>&"🌏')
        launcher = Path(__file__).resolve().parents[1] / "run_relay.py"
        env = dict(os.environ, PYTHONIOENCODING="utf-8:strict")

        def check_history(output, field):
            reason = "参数" if field == "command" else "时间"
            self.assertIn(f"第 2 条命令记录的{reason}无效", output)
            self.assertIn("第 4 条命令记录不完整（退出码 7）", output)
            self.assertEqual(output.count("对应当前快照"), 2)
            self.assertEqual(output.count("退出码 7"), 2)
            self.assertNotIn("malformed-field", output)
            self.assertNotIn("\ufffd", output)

        for field in ("command", "recorded_at"):
            for invalid in ("\ud800", "\udc80"):
                value = "malformed-field" + invalid
                if field == "command":
                    value = [*command, value]
                data["records"] = [first, {**first, field: value}, last, {"exit_code": 7}]
                # Encode the valid non-BMP characters as pairs alongside the lone surrogate.
                path.write_bytes(json.dumps(data, ensure_ascii=True).encode("ascii"))
                before = path.read_bytes(), path.stat().st_mtime_ns
                with self.subTest(field=field, invalid=ascii(invalid), view="text"):
                    result = subprocess.run([sys.executable, "-B", str(launcher), "resume"],
                                            cwd=self.root, env=env, capture_output=True)
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                    self.assertFalse(marker.exists())
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, b"")
                    text = result.stdout.decode("utf-8", "strict")
                    check_history(text, field)
                    self.assertEqual(text.count("通过（退出码 0"), 1)
                    self.assertIn('first<ok>&"🚀', text)
                    self.assertIn('结束<ok>&"🌏', text)
                    self.assertLess(text.index("first<ok>"), text.index("第 2 条命令记录"))
                    self.assertLess(text.index("第 2 条命令记录"), text.index("last: 失败"))
                with self.subTest(field=field, invalid=ascii(invalid), view="web"):
                    status, page = self.request("GET", "/")
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                    self.assertFalse(marker.exists())
                    self.assertEqual(status, 200, page)
                    check_history(page, field)
                    self.assertEqual(page.count('class="pill ok">退出码 0'), 1)
                    self.assertIn("first&lt;ok&gt;&amp;&quot;🚀", page)
                    self.assertIn("结束&lt;ok&gt;&amp;&quot;🌏", page)
                    self.assertNotIn("<ok>", page)
                    self.assertLess(page.index("last</div>"), page.index("第 2 条命令记录"))
                    self.assertLess(page.index("第 2 条命令记录"), page.index("first&lt;ok&gt;"))


if __name__ == "__main__":
    unittest.main()
