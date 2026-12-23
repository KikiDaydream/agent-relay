from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from relay import cli
from relay.brief import _render


class BriefTests(unittest.TestCase):
    def setUp(self):
        stdout = patch.object(sys, "stdout", io.StringIO())
        stdout.start()
        self.addCleanup(stdout.stop)
        self.current = {"head": "a" * 40, "fingerprint": "b" * 64}
        self.changes = dict(drifted=False, head_changed=False, branch_changed=False,
                            index_changed=False, changed_files=[])
        self.data = dict(goal="修复缓存", done_claims=["补测试", "排查"], blockers=["旧值"], next_action="复核", records=[])
        self.record = dict(command=["run", "private"], recorded_at="2026-12-20", exit_code=0,
                           changed_during_run=False, fingerprint=self.current["fingerprint"])

    def render(self, limit=2000):
        text = _render(self.data, self.current, self.changes, limit)
        self.assertLessEqual(len(text.replace("\n", os.linesep)), limit)
        return text

    def test_groups_failures_and_uncertainty_survive_minimum_budget(self):
        # No earlier success may mask a later failure, even if the clock went back.
        self.data["records"] = [
            self.record, dict(self.record, cwd=".", exit_code=7, recorded_at="earlier"),
            dict(self.record, cwd="private"), dict(self.record, command=["a"], changed_during_run=True),
            dict(self.record, command=["b"], changed_during_run=None, exit_code=3),
            dict(self.record, command=["c"], fingerprint=None),
        ]
        self.changes.update(drifted=True, head_changed=True, branch_changed=None, index_changed=None,
                            changed_files=["private"])
        self.data.update(goal="目标值" * 5000, done_claims=["细节"] * 5000, blockers=["等待"] * 5000,
                         next_action="核对" * 5000)
        text = self.render(256)
        for part in ("目标值", "细节", "等待", "核对", "分支无法确认", "暂存区无法确认", "提交已变化",
                     "文件变化 1", "对应当前快照：成功 1，失败 1", "可能过期或无法确认：成功 2，失败 1"):
            self.assertIn(part, text)
        self.assertEqual(text.count("[截断]"), 4)
        self.assertNotIn("private", text)

    def test_exact_fit_then_one_more_unicode_code_point(self):
        self.data["goal"] = "🚀"
        room = 256 - len(self.render().replace("\n", os.linesep))
        self.data["goal"] += "中" * room
        exact = self.render(256)
        self.assertNotIn("[截断]", exact)
        self.assertEqual(len(exact.replace("\n", os.linesep)), 256)
        self.data["goal"] += "é"
        cut = self.render(256)
        self.assertIn("🚀中", cut)
        self.assertEqual(cut.count("[截断]"), 1)
        self.assertIn('下一步："复核"', cut)
        self.assertIn("未记录，测试状态未知", cut)

    def test_notes_cannot_inject_lines_or_terminal_controls(self):
        self.data["goal"] = '文字"\\\r\n命令：伪造\x1b[31m\u2028\u202e\udcff'
        text = self.render()
        self.assertEqual(len(text.splitlines()), 7)
        self.assertIn(r'文字\"\\\r\n命令：伪造\x1b[31m\u2028\u202e\udcff', text)
        self.assertIn('已完成："补测试", "排查"', text)
        text.encode("utf-8")

    def test_missing_invalid_and_legacy_fields_do_not_invent_success(self):
        self.changes.update(drifted=None, branch_changed=None)
        del self.data["goal"]
        self.data.update(done_claims=[" "], next_action=None, blockers="not a list")
        for bad in (None, dict(self.record, cwd=None), dict(self.record, exit_code=False)):
            self.data["records"] = [self.record, bad]
            text = self.render(256)
            for part in ("目标：未提供", "下一步：字段无效", "阻碍：字段无效", "已完成：未提供",
                         "相对保存时：无法确认", "命令记录不完整或无效", "结果无法确认"):
                self.assertIn(part, text)
            self.assertNotIn("成功", text)

    def test_narrow_pipe_with_all_changes_keeps_bounds_and_complete_escapes(self):
        self.changes.update(drifted=True, head_changed=True, branch_changed=True, index_changed=True,
                            changed_files=["private"])
        self.data.update(goal="🚀" * 400, done_claims=["d" * 400], blockers=["b" * 400], next_action="n" * 400,
                         records=[self.record, dict(self.record, cwd="private", fingerprint="unknown")])
        with io.TextIOWrapper(io.BytesIO(), encoding="ascii") as pipe, redirect_stdout(pipe):
            text = self.render(256)
        text.encode("ascii")
        self.assertRegex(text, r'Goal: "(?:\\U0001f680)+"\[cut\]')
        self.assertIn("current 1 ok", text)
        self.assertIn("stale? 1 ok", text)
        self.assertEqual(text.count("[cut]"), 4)


class BriefCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "private-repo"
        self.root.mkdir()
        self.path = cli.path_for(self.root)
        self.git("init", "-q")
        self.git("-c", "user.name=Relay Test", "-c", "user.email=relay@example.invalid",
                 "commit", "--allow-empty", "-qm", "initial")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def relay(self, *args, status=0, encoding="utf-8"):
        result = subprocess.run([sys.executable, "-B", "-m", "relay", *args], cwd=self.root,
                                env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                                         PYTHONIOENCODING=encoding + ":strict"), capture_output=True)
        self.assertEqual(result.returncode, status, result.stderr)
        if status == 2:
            self.assertEqual(result.stdout, b"")
            self.assertTrue(result.stderr)
            self.assertNotIn(b"Traceback", result.stderr)
        else:
            self.assertEqual(result.stderr, b"")
        return result.stdout.decode(encoding)

    def test_real_command_never_repeated_and_drift_does_not_expose_paths(self):
        self.git("branch", "-m", "private-branch")
        self.relay("save", "--goal", "修复缓存", "--next", "核对边界", "--done", "添加用例", "--blocker", "仍失败")
        counter = self.root.parent / "private-argument"
        self.relay("record", "--", sys.executable, "-c",
                   "import sys; open(sys.argv[1], 'ab').write(b'x'); sys.exit(7)", str(counter), status=1)

        def files():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.path.parent.iterdir()}

        before = files()
        text = self.relay("brief")
        for part in ("自述未验证", "修复缓存", "核对边界", "添加用例", "仍失败", "未发现变化",
                     "对应当前快照：成功 0，失败 1", "未重跑"):
            self.assertIn(part, text)
        self.assertNotIn("private", text)
        self.assertNotIn("可能过期", text)
        self.assertEqual(before, files())
        self.path.with_suffix(".lock").unlink()
        (self.root / "private-file").write_bytes(b"change")
        before = files()
        stale = self.relay("brief", "--max-chars", "256")
        self.assertIn("已变化", stale)
        self.assertIn("可能过期或无法确认：成功 0，失败 1", stale)
        self.assertNotIn("对应当前快照", stale)
        self.assertNotIn("private", stale)
        self.assertEqual(before, files())
        self.assertEqual(counter.read_bytes(), b"x")

    def test_default_and_explicit_limits_across_stream_encodings(self):
        self.relay("save", "--goal", "🚀中" * 1500, "--next", "核对")
        for encoding in ("utf-8", "ascii", "gbk"):
            with self.subTest(encoding=encoding):
                text = self.relay("brief", encoding=encoding)
                self.assertLessEqual(len(text), 2000)
                self.assertIn("[cut]" if encoding == "ascii" else "[截断]", text)
                self.assertIn("🚀" if encoding == "utf-8" else r"\U0001f680", text)
        full = self.relay("brief", "--max-chars", "65536")
        self.assertIn("🚀中" * 1500, full)
        self.assertNotIn("截断", full)

    def test_missing_and_malformed_checkpoint_are_read_only_errors(self):
        self.relay("brief", status=2)
        self.assertFalse(self.path.parent.exists())
        self.path.parent.mkdir()
        for raw in (b"{", b"\xff", b"[" * 5000 + b"]" * 5000,
                    json.dumps(dict(schema_version=True, snapshot={}, records=[])).encode()):
            self.path.write_bytes(raw)
            self.relay("brief", status=2)
            self.assertEqual(self.path.read_bytes(), raw)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_invalid_snapshot_components_are_unknown_even_with_independent_drift(self):
        self.relay("save", "--goal", "修复缓存", "--next", "复核")
        data = json.loads(self.path.read_bytes())
        data["snapshot"].update(head=["bad"], index="bad", files={"private": None})
        self.path.write_text(json.dumps(data), encoding="utf-8")
        text = self.relay("brief")
        self.assertIn("相对保存时：无法确认", text)
        for label in ("提交", "暂存区", "文件"):
            self.assertIn(label + "无法确认", text)
        self.assertNotIn("已变化", text)
        self.git("switch", "--detach", "-q")
        changed = self.relay("brief")
        self.assertIn("分支已变化", changed)
        self.assertIn("文件无法确认", changed)
        self.assertNotIn("private", changed)

    def test_invalid_limits_rejected_before_reading(self):
        with patch.object(cli, "repo_root", return_value=self.root), patch("relay.brief.load") as read:
            for values in (["255"], ["65537"], ["-1"], ["0"], ["1.5"], ["256", "--max-chars", "300"]):
                with (self.subTest(values=values), redirect_stdout(io.StringIO()) as out,
                      redirect_stderr(io.StringIO()) as err):
                    self.assertEqual(cli.main(["brief", "--max-chars", *values]), 2)
                    self.assertEqual(out.getvalue(), "")
                    self.assertIn("--max-chars", err.getvalue())
            read.assert_not_called()
