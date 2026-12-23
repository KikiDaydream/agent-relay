"""The same bytes must not tell two different stories to checkpoint readers."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay import cli


LAUNCHER = Path(__file__).resolve().parents[1] / "run_relay.py"


class CheckpointJSONTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)
        self.path.parent.mkdir()

    def init_repo(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "initial"], cwd=self.root, check=True)
        self.assertEqual(self.run_cli("save", "--goal", "original", "--next", "continue").returncode, 0)

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(LAUNCHER), *args], cwd=self.root,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8"), timeout=30,
                              capture_output=True, text=True, encoding="utf-8")

    def test_escaped_duplicate_cannot_silently_change_goal_on_partial_save(self):
        self.init_repo()
        raw = self.path.read_bytes()
        # The names differ in the file but decode to the same key.
        self.path.write_bytes(raw[:-len(b"}\n")] + b', "\\u0067oal":"replacement"}\n')
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        for args in (("read",), ("save", "--next", "changed")):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("重复", result.stderr)
                self.assertNotIn("replacement", result.stderr)
                self.assertEqual(before, (self.path.read_bytes(), self.path.stat().st_mtime_ns))

    def test_nested_duplicate_blocks_record_before_launch_and_doctor_reports_error(self):
        self.init_repo()
        raw = self.path.read_bytes()
        self.assertIn(b'"records": []', raw)
        raw = raw.replace(b'"records": []', b'"records": [{"exit_code":7,"exit_code":0}]')
        self.path.write_bytes(raw)
        result = self.run_cli("record", "--", sys.executable, "-c", "open('ran', 'w').close()")
        self.assertFalse((self.root / "ran").exists())
        self.assertEqual(result.returncode, 2)
        report = self.run_cli("doctor", "--json")
        self.assertEqual(report.returncode, 1)
        check = next(c for c in json.loads(report.stdout)["checks"] if c["name"] == "checkpoint")
        self.assertIn("重复", check["detail"])
        self.assertEqual(self.path.read_bytes(), raw)

    def test_rejects_ambiguous_numbers_versions_and_excessive_nesting(self):
        for extra in ('"v":NaN', '"v":Infinity', '"v":-Infinity', '"v":1e999',
                      '"private-key":1,"private-key":2', '"v":' + "[" * 3000 + "]" * 3000):
            with self.subTest(case=extra[:30]):
                self.path.write_text('{"schema_version":1,"snapshot":{},"records":[],' + extra + '}', "utf-8")
                with self.assertRaises(cli.RelayError) as raised:
                    cli.load(self.root)
                self.assertNotIn("private-key", str(raised.exception))
        for version in ("true", "1.0"):
            with self.subTest(version=version):
                self.path.write_text('{"schema_version":' + version + ',"snapshot":{},"records":[]}', "utf-8")
                with self.assertRaises(cli.RelayError):
                    cli.load(self.root)

    def test_same_keys_in_separate_objects_and_raw_revision_remain_valid(self):
        raw = b'{"schema_version":1, "snapshot":{}, "records":[{"x":1},{"x":0.5}], "other":null}\r\n'
        self.path.write_bytes(raw)
        self.assertEqual(cli.load_versioned(self.root), (json.loads(raw), cli.sha(raw)))
        self.assertFalse(self.path.with_suffix(".lock").exists())

    def test_decodable_history_too_deep_to_rewrite_never_launches_command(self):
        self.init_repo()
        nested = b"[" * 1050 + b"]" * 1050
        raw = self.path.read_bytes().replace(b'"records": []', b'"records": [{"trace":' + nested + b'}]')
        self.assertIn(nested, raw)
        marker = self.root / "started"
        for args in (("save", "--next", "new"),
                     ("record", "--", sys.executable, "-c", "open('started', 'w').close()")):
            with self.subTest(command=args[0]):
                self.path.write_bytes(raw)
                result = self.run_cli(*args)
                self.assertFalse(marker.exists())
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr.strip(), "relay: 交接记录嵌套过深，无法读取。")
                self.assertEqual(self.path.read_bytes(), raw)

    def test_container_limit_counts_the_root_and_both_object_and_array(self):
        for levels in (128, 129):
            # One root object and one top-level array containing nested objects.
            raw = (b'{"schema_version":1,"snapshot":{},"records":[],"other":['
                   + b'{"x":' * (levels - 2) + b'0' + b'}' * (levels - 2) + b']}')
            self.path.write_bytes(raw)
            if levels == 128:
                self.assertEqual(cli.load(self.root), json.loads(raw))
            else:
                with self.assertRaisesRegex(cli.RelayError, "嵌套过深"):
                    cli.load(self.root)


if __name__ == "__main__":
    unittest.main()
