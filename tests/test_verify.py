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

from relay import cli


def manifest(*items):
    return {"schema_version": 1, "checks": list(items)}


class VerifyIntegrationTests(unittest.TestCase):
    def test_verify_uses_exact_argv_and_cwd_without_replaying_or_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sub = root / "pkg"
            sub.mkdir()
            env = dict(os.environ, PYTHONPATH=str(PROJECT), PYTHONIOENCODING="utf-8")

            def relay(*args, expected=0):
                result = subprocess.run([sys.executable, "-B", "-m", "relay", *args], cwd=sub, env=env,
                                        capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, expected, result.stderr)
                return result.stdout

            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.name=Relay Test", "-c",
                            "user.email=relay-test@example.invalid", "commit", "-qm", "initial", "--allow-empty"],
                           check=True)
            relay("save", "--goal", "test", "--next", "verify")
            state = cli.path_for(root).parent
            counter = state / "runs"
            script = ("import pathlib, sys\np = pathlib.Path(sys.argv[1])\n"
                      "with p.open('ab') as f: f.write(b'x')\n"
                      "sys.exit(7 if p.stat().st_size > 2 else 0)")
            prefix = [sys.executable, "-B", "-c", script, str(counter)]
            command = [*prefix, "a b", "--json", "--", ""]
            pkg = {"cwd": "pkg", "command": command}
            repo = {"cwd": ".", "command": command}

            def verify(*items, expected):
                (state / "checks.json").write_text(json.dumps(manifest(*items)), encoding="utf-8")

                def files():
                    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.iterdir()}

                before = files()
                output = relay("verify", "../.agent-relay/checks.json", "--json", expected=expected)
                self.assertEqual(files(), before)
                report = json.loads(output)
                self.assertEqual(report["schema_version"], 1)
                self.assertIs(report["passed"], expected == 0)
                rows = report["checks"]
                self.assertEqual([(r["cwd"], r["command"]) for r in rows],
                                 [(i["cwd"], i["command"]) for i in items])
                return [r["status"] for r in rows]

            relay("record", "--", *command)
            self.assertEqual(verify(pkg, repo, expected=1), ["missing", "passed"])
            relay("record", "--here", "--", *command)
            self.assertEqual(verify(pkg, repo, expected=0), ["passed", "passed"])
            split = dict(pkg, command=[*prefix, "a", "b", "--json", "--", ""])
            short = dict(repo, command=command[:-1])
            swapped = dict(pkg, command=[*prefix, "a b", "--", "--json", ""])
            self.assertEqual(verify(split, short, swapped, expected=1), ["missing"] * 3)
            relay("record", "--here", "--", *command, expected=1)
            self.assertEqual(verify(repo, pkg, expected=1), ["passed", "failed"])
            self.assertEqual(verify(repo, expected=0), ["passed"])
            (root / "app.py").write_text("changed\n", encoding="utf-8")
            self.assertEqual(verify(repo, pkg, expected=1), ["stale", "failed"])
            self.assertEqual(counter.read_bytes(), b"xxx")


class VerifyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)
        self.file = self.root / "checks.json"
        self.item = {"cwd": ".", "command": ["run"]}
        self.current = {"fingerprint": "a" * 64}
        self.good = {"command": ["run"], "exit_code": 0, "recorded_at": "later",
                     "changed_during_run": False, **self.current}  # legacy root
        self.data = {"schema_version": 1, "snapshot": {}, "records": [self.good]}
        self.file.write_text(json.dumps(manifest(self.item)), encoding="utf-8")

    def query(self, expected, *, as_json=True):
        args = ["verify", str(self.file)]
        if as_json:
            args.append("--json")
        out, err = StringIO(), StringIO()
        with patch.object(cli, "repo_root", return_value=self.root), redirect_stdout(out), redirect_stderr(err):
            status = cli.main(args)
        self.assertEqual(status, expected, err.getvalue())
        if expected == 2:
            self.assertEqual(out.getvalue(), "")
            self.assertIn("relay: ", err.getvalue())
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue()) if as_json else out.getvalue()

    def checkpoint(self, data):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def test_one_snapshot_all_statuses_in_manifest_order_and_no_legacy_lock(self):
        literal = r"a\b"
        items = [dict(self.item, cwd=cwd) for cwd in ("a/b", literal, ".", "旧目录")]
        records = [self.good, dict(self.good, cwd=literal), dict(self.good, cwd="旧目录"),
                   dict(self.good, cwd=".", recorded_at="earlier", exit_code=7),
                   dict(self.good, cwd="旧目录", changed_during_run=None)]
        self.checkpoint(dict(self.data, records=records))
        self.file.write_text(json.dumps(manifest(*items)), encoding="utf-8")
        with (patch("relay.verify.snapshot", return_value=self.current) as snapshot,
              patch("subprocess.Popen", side_effect=AssertionError("unexpected process"))):
            report = self.query(1)
            snapshot.assert_called_once_with(self.root)
            rows = report["checks"]
            self.assertEqual([r["status"] for r in rows], ["missing", "passed", "failed", "stale"])
            self.assertEqual([r["exit_code"] for r in rows], [None, 0, 7, 0])
            self.assertEqual([r["current"] for r in rows], [None, True, True, False])
            self.assertEqual(rows[2]["recorded_at"], "earlier")
            text = self.query(1, as_json=False)
            for part in ("未重新执行", "1/4 项通过", "缺失", "失败", "可能过期", "退出码 7", repr(literal), "旧目录"):
                self.assertIn(part, text)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_only_current_success_can_pass(self):
        with patch("relay.verify.snapshot", return_value=self.current):
            self.checkpoint(dict(self.data, records=[]))
            self.assertEqual(self.query(1)["checks"][0]["status"], "missing")
            self.checkpoint(self.data)
            self.assertTrue(self.query(0)["passed"])
            for change in ({"fingerprint": None}, {"fingerprint": "b" * 64}, {"changed_during_run": True},
                           {"changed_during_run": None}):
                with self.subTest(change=change):
                    self.checkpoint(dict(self.data, records=[self.good, dict(self.good, **change)]))
                    self.assertEqual(self.query(1)["checks"][0]["status"], "stale")

    def test_invalid_manifest_never_selects_a_subset_or_defaults_to_root(self):
        self.checkpoint(self.data)
        valid = manifest(self.item)
        invalid = [None, [], {}, manifest(), dict(valid, checks=self.item), dict(valid, extra=True),
                   dict(valid, schema_version=True), dict(valid, schema_version=1.0), dict(valid, schema_version=2)]
        for bad in (None, {}, {"command": ["run"]}, dict(self.item, extra=True), self.item,
                    *[dict(self.item, cwd=c) for c in ("", None, "/pkg", "pkg/../x", r"pkg/..\x", "./pkg")],
                    *[dict(self.item, command=c) for c in ("run", [], [""], [1], ["run", "\0"], ["\ud800"])]):
            invalid.append(manifest(self.item, bad))
        for value in invalid:
            with self.subTest(value=value):
                self.file.write_text(json.dumps(value), encoding="utf-8")
                self.assertIn("清单", self.query(2))
        for raw in (b"\xff", b"{", b"[" * 3000 + b"]" * 3000,
                    b'{"schema_version":1,"checks":[{"cwd":"pkg","cwd":".","command":["run"]}]}'):
            self.file.write_bytes(raw)
            self.assertIn("清单", self.query(2))
        self.file.unlink()
        self.assertIn("清单", self.query(2))
        self.file.mkdir()
        self.assertIn("清单", self.query(2))

    def test_missing_or_corrupt_history_is_an_error_even_if_a_match_exists(self):
        self.query(2)
        self.assertFalse(self.path.parent.exists())
        with patch("relay.verify.snapshot", return_value=self.current):
            for version in (True, 1.0):
                self.checkpoint(dict(self.data, schema_version=version))
                self.query(2)
            for bad in (None, dict(self.good, exit_code=False), dict(self.good, cwd=None),
                        dict(self.good, command=["unrelated"], changed_during_run=1)):
                self.checkpoint(dict(self.data, records=[self.good, bad, self.good]))
                before = self.path.read_bytes(), self.path.stat().st_mtime_ns
                self.assertIn("第 2 条", self.query(2))
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
            self.path.write_bytes(b"[" * 3000 + b"]" * 3000)
            self.query(2)


if __name__ == "__main__":
    unittest.main()
