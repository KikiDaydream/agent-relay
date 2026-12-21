"""Run potentially blocking lock operations in disposable, time-limited processes."""

import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

TIMEOUT = 10


def get_page():
    from relay.ui import RelayServer

    # Keep the server and all its request threads in the child's timeout boundary.
    with RelayServer(Path.cwd()) as server:
        server.daemon_threads = False
        server.timeout = 5
        worker = threading.Thread(target=server.handle_request)
        worker.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            print(json.dumps([response.status, response.read().decode("utf-8")]))
        finally:
            conn.close()
            worker.join(timeout=5)


def replace_before_open():
    from relay import cli

    lock = cli.path_for(Path.cwd()).with_suffix(".lock")
    original = os.open

    def swap(path, flags, *args, **kwargs):
        if Path(path) == lock:
            lock.unlink()
            os.mkfifo(lock)
        return original(path, flags, *args, **kwargs)

    with patch.object(os, "open", swap):
        try:
            cli.load(Path.cwd(), required=False)
        except cli.RelayError as exc:
            if lock.is_fifo() and "交接锁" in str(exc):
                return
            raise
    raise AssertionError("Replaced lock was accepted")


class CheckpointLockTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / ".agent-relay" / "checkpoint.json"
        self.lock = self.path.with_suffix(".lock")
        self.path.parent.mkdir()
        tests = Path(__file__).resolve().parent
        self.env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (tests.parent, tests))),
                        PYTHONIOENCODING="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True, timeout=TIMEOUT)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "initial", "--allow-empty"], cwd=self.root, check=True, timeout=TIMEOUT)

    def child(self, *args):
        return subprocess.run([sys.executable, "-B", *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, encoding="utf-8", timeout=TIMEOUT)

    def state(self):
        data = (self.path.read_bytes(), self.path.stat().st_mtime_ns) if self.path.exists() else None
        info = self.lock.lstat()
        return data, info.st_mode, info.st_ino, info.st_mtime_ns

    def save(self):
        result = self.child("-m", "relay", "save", "--goal", "任务", "--next", "继续")
        self.assertEqual(result.returncode, 0, result.stderr)

    def check_doctor(self, expected):
        result = self.child("-m", "relay", "doctor", "--json")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, int(expected == "error"), report)
        self.assertIs(report["healthy"], expected != "error")
        git, checkpoint = report["checks"]
        self.assertEqual(git["status"], "ok")
        self.assertEqual(checkpoint["status"], expected)
        if expected == "error":
            self.assertIn("交接锁", checkpoint["detail"])

    def test_doctor_rejects_lock_directory_before_first_save(self):
        self.lock.mkdir()
        before = self.state()
        try:
            self.check_doctor("error")
        finally:
            self.assertEqual(self.state(), before)

    def test_ordinary_and_missing_locks_remain_readable(self):
        self.check_doctor("not_created")
        self.assertFalse(self.lock.exists())
        self.lock.touch()
        self.check_doctor("not_created")
        self.save()
        self.check_doctor("ok")
        self.lock.unlink()
        self.check_doctor("ok")
        self.assertFalse(self.lock.exists())

    def check_obstruction(self, create):
        self.save()
        original = self.path.read_bytes()
        self.path.unlink()
        self.lock.unlink()
        create()
        for saved in (False, True):
            if saved:
                self.path.write_bytes(original)
            before = self.state()
            with self.subTest(saved=saved, reader="doctor"):
                self.check_doctor("error")
            with self.subTest(saved=saved, reader="resume"):
                result = self.child("-m", "relay", "resume", "--json")
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn("交接锁", result.stderr)
            with self.subTest(saved=saved, reader="HTTP"):
                result = self.child("-c", "from test_checkpoint_lock import get_page; get_page()")
                self.assertEqual(result.returncode, 0, result.stderr)
                status, page = json.loads(result.stdout)
                self.assertEqual(status, 500)
                self.assertIn("交接锁", page)
            with self.subTest(saved=saved, writer="save"):
                result = self.child("-m", "relay", "save", "--goal", "覆盖", "--next", "写入")
                self.assertEqual(result.returncode, 2)
                self.assertIn("交接锁", result.stderr)
            if saved:
                with self.subTest(writer="record"):
                    result = self.child("-m", "relay", "record", "--", sys.executable, "-B", "-c",
                                        "open('runs', 'a').write('x')")
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("交接锁", result.stderr)
                    self.assertFalse((self.root / "runs").exists())
            with self.subTest(saved=saved, check="unchanged"):
                self.assertEqual(self.state(), before)

    def test_lock_directory(self):
        self.check_obstruction(self.lock.mkdir)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_lock_symlink(self):
        target = self.root / "other"
        target.write_bytes(b"unchanged")
        self.check_obstruction(lambda: self.lock.symlink_to(target))
        self.assertEqual(target.read_bytes(), b"unchanged")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Requires a FIFO with no writer")
    def test_lock_fifo(self):
        self.check_obstruction(lambda: os.mkfifo(self.lock))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Replace a regular lock with a FIFO")
    def test_lock_swapped_for_fifo_during_open(self):
        self.lock.touch()
        result = self.child("-c", "from test_checkpoint_lock import replace_before_open; replace_before_open()")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.lock.is_fifo())
        self.assertFalse(self.path.exists())
