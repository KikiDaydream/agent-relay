from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from relay import cli, doctor


class DoctorEncodingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="诊断 🚀 ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)
        self.path.parent.mkdir()
        # Keep the Git inputs fixed across all encodings. Use the real checkpoint reader.
        state = {"head": "1" * 40, "branch": "检查", "files": {}, "index": "2" * 64}
        state["fingerprint"] = cli.snapshot_fingerprint(state)
        data = {"schema_version": cli.VERSION, "snapshot": state, "records": [],
                "goal": "任务", "next_action": "复核"}
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for name, value in (("repo_root", self.root), ("snapshot", state)):
            stub = patch.object(doctor, name, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)

    def output(self, encoding, *args, status):
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        with io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict", newline="\n") as out:
            with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
                code = cli.main(["doctor", *args])
            self.assertEqual((code, err.getvalue()), (status, ""))
            self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
            out.flush()
            return out.buffer.getvalue()

    def check_report(self, status):
        text = self.output("utf-8", status=status).decode("utf-8")
        self.assertIn(f"Agent Relay 诊断 · {self.root}", text)
        self.assertIn("checkpoint: error" if status else "checkpoint: ok", text)
        self.assertIn("诊断仅检查当前环境和记录格式", text)
        raw = self.output("utf-8", "--json", status=status)

        def unique_object(pairs):
            obj = dict(pairs)
            self.assertEqual(len(obj), len(pairs), "duplicate key in doctor JSON")
            return obj

        report = json.loads(raw.decode("ascii"), parse_constant=self.fail, object_pairs_hook=unique_object)
        self.assertIs(report["healthy"], status == 0)
        self.assertEqual(report["repository"], str(self.root))
        self.assertEqual(report["checks"][1]["status"], "error" if status else "ok")
        for encoding in ("cp1252", "ascii", "gbk"):
            with self.subTest(encoding=encoding):
                self.assertEqual(self.output(encoding, status=status), text.encode(encoding, "backslashreplace"))
                self.assertEqual(self.output(encoding, "--json", status=status), raw)

    def test_healthy_checkpoint(self):
        self.check_report(0)

    def test_corrupt_checkpoint(self):
        self.path.write_bytes(b"{")
        self.check_report(1)

    def test_output_failure_is_not_retried(self):
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
            patch.object(out, "write", side_effect=BrokenPipeError("pipe closed")) as write,
        ):
            self.assertEqual(cli.main(["doctor"]), 2)
            write.assert_called_once()
            self.assertIn("pipe closed", err.getvalue())
