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

from relay import cli, history


class HandoffDiffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = cli.path_for(self.root)

    def relay(self, *args, expected=0):
        result = subprocess.run([sys.executable, "-B", str(PROJECT / "run_relay.py"), *args],
                                cwd=self.root / "child", env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                                capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected:
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn("\x1b", result.stderr)
        return result.stdout

    def keep(self, **fields):
        previous = json.loads(self.path.read_bytes()) if self.path.exists() else {}
        data = dict(schema_version=1, snapshot={}, records=[], saved_at="2026-01-01T00:00:00+00:00",
                    goal="相同目标", next_action="相同下一步", done_claims=[], blockers=[])
        data.update(fields)
        history.update_history(previous, data, "keep")
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_bytes(json.dumps(data).encode())
        return data["handoff_history"][-1]["version"]

    def compare(self, before, after, expected=0):
        out, err = StringIO(), StringIO()
        with (patch.object(cli, "repo_root", return_value=self.root), redirect_stdout(out), redirect_stderr(err),
              patch.object(cli, "snapshot", side_effect=AssertionError),
              patch.object(subprocess, "Popen", side_effect=AssertionError)):
            self.assertEqual(cli.main(["diff", before, after]), expected, err.getvalue())
        if expected:
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(err.getvalue())
            self.assertNotIn("\x1b", err.getvalue())
        return out.getvalue()

    def init_repo(self):
        (self.root / "child").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "initial", "--allow-empty"], cwd=self.root, check=True)

    def test_cli_shows_deleted_blocker_from_selected_versions_only(self):
        self.init_repo()
        self.relay("save", "--history", "keep", "--goal", "私有目标", "--next", "复现",
                   "--blocker", "缺少用例", "--done", "未变项")
        self.relay("record", "--", sys.executable, "-B", "-c",
                   "with open('runs','ab') as f: f.write(b'x')", "PRIVATE_ARG")
        self.relay("save", "--history", "keep", "--next", "中间版本")
        self.relay("save", "--history", "keep", "--next", "修复", "--done", "未变项",
                   "--done", "补齐用例", "--clear-blockers")
        self.relay("save", "--next", "仅当前")
        b, _, a = [row["version"] for row in json.loads(self.relay("history", "--json"))["versions"]]
        resume = self.relay("resume", "--json")
        files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.path.parent.iterdir()}
        self.assertEqual(self.relay("diff", a, b),
                         f"交接自述差异（未验证）\n--- {a}\n+++ {b}\n"
                         "已完成\n+ [2] '补齐用例'\n阻碍\n- [1] '缺少用例'\n下一步\n- [1] '复现'\n+ [1] '修复'\n")
        self.assertIn("阻碍\n+ [1] '缺少用例'", self.relay("diff", b, a))
        for args in ((), (a,), (a, b, b), (a, b, "\x1b[2J"), (a, b[:-1]), ("latest", b)):
            self.relay("diff", *args, expected=2)
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.path.parent.iterdir()}, files)
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        self.assertEqual(self.relay("resume", "--json"), resume)

    def test_cli_indented_line_becoming_first_stays_private_in_both_directions(self):
        self.init_repo()
        kept = "    UNCHANGED_ID\nrest"
        longer = "DELETE_ONLY_THIS\n" + kept
        for goal, action in ((longer, kept), (kept, longer)):
            self.relay("save", "--history", "keep", "--goal", goal, "--next", action)
        b, a = [row["version"] for row in json.loads(self.relay("history", "--json"))["versions"]]
        for version, goal, action in ((a, longer, kept), (b, kept, longer)):
            saved = json.loads(self.relay("history", version, "--json"))["self_reported"]
            self.assertEqual((saved["goal"], saved["next_action"]), (goal, action))
        for source, target, first, second in ((a, b, "-", "+"), (b, a, "+", "-")):
            self.assertEqual(self.relay("diff", source, target).splitlines()[3:],
                             ["目标", f"{first} [1] 'DELETE_ONLY_THIS'",
                              "下一步", f"{second} [1] 'DELETE_ONLY_THIS'"])

    def test_internal_indent_and_lone_cr_are_significant_but_crlf_matches_lf(self):
        a = self.keep(goal="\t \n  标题\r\n  操作\r\n尾行", next_action="a\rb", done_claims=["甲\r\n乙"])
        b = self.keep(goal="标题\n    操作\n尾行 \n", next_action="ab", done_claims=["甲\n乙"])
        self.assertEqual(self.compare(a, b).splitlines()[3:],
                         ["目标", "- [2] '  操作'", "+ [2] '    操作'", "下一步", r"- [1] 'a\rb'", "+ [1] 'ab'"])

    def test_indent_distinguishes_otherwise_identical_reordered_lines(self):
        a = self.keep(goal="相同\n    相同\n尾行")
        b = self.keep(goal="    相同\n相同\n尾行")
        self.assertEqual(self.compare(a, b).splitlines()[3:], ["目标", "  共同项顺序变化，按目标版本排列的原序号为 2, 1, 3"])
        c = self.keep(goal="    相同\n尾行")
        self.assertEqual(self.compare(a, c).splitlines()[3:], ["目标", "- [1] '相同'"])
        self.assertEqual(self.compare(c, a).splitlines()[3:], ["目标", "+ [1] '相同'"])

    def test_one_read_without_creating_lock_even_for_identical_versions(self):
        a = self.keep(goal="甲", done_claims=["一", " ", "二"])
        b = self.keep(goal="　甲\n", done_claims=[" 一\t", "二 "], blockers=["\n"])
        for target in (a, b):
            with patch.object(cli, "_read_checkpoint", wraps=cli._read_checkpoint) as read:
                self.assertEqual(self.compare(a, target),
                                 f"交接自述差异（未验证）\n--- {a}\n+++ {target}\n未发现自述变化。\n")
                read.assert_called_once_with(self.root)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_line_and_item_boundaries_internal_spaces_and_controls(self):
        a = self.keep(goal="不变 \r\n禁止发布\r\n命令 'a  b'", blockers=["一", "二"])
        b = self.keep(goal="不变\n命令 'a b'", blockers=["一\n二"], next_action="检查\x1b[2J\rX\x9b\u202e")
        output = self.compare(a, b)
        self.assertIn("目标\n- [2] '禁止发布'", output)
        self.assertNotIn("不变", output)
        self.assertIn("命令 'a  b'", output)
        self.assertIn("命令 'a b'", output)
        self.assertIn("阻碍\n- [1] '一'\n- [2] '二'\n+ [1] '一\\n二'", output)
        self.assertIn(r"检查\x1b[2J\rX\x9b\u202e", output)
        for control in ("\x1b", "\r", "\x9b", "\u202e"):
            self.assertNotIn(control, output)

    def test_duplicate_removed_without_spurious_reorder_in_either_direction(self):
        a = self.keep(done_claims=["重复", "保留", "重复"])
        b = self.keep(done_claims=["保留", "重复"])
        self.assertEqual(self.compare(a, b).splitlines()[3:], ["已完成", "- [1] '重复'"])
        self.assertEqual(self.compare(b, a).splitlines()[3:], ["已完成", "+ [1] '重复'"])

    def test_order_alone_and_mixed_edits_do_not_echo_shared_text(self):
        a = self.keep(done_claims=["甲", "乙", "甲"], blockers=["A", "B", "C"])
        b = self.keep(done_claims=["甲", "甲", "乙"], blockers=["C", "新增", "A"])
        lines = self.compare(a, b).splitlines()[3:]
        self.assertEqual(lines, ["已完成", "  共同项顺序变化，按目标版本排列的原序号为 1, 3, 2",
                                 "阻碍", "- [2] 'B'", "+ [2] '新增'", "  共同项顺序变化，按目标版本排列的原序号为 3, 1"])

    def test_repeated_lines_near_size_limit_only_report_changed_lines(self):
        shared = "x\n" * 10000
        a = self.keep(goal=shared + "删除\n" + shared)
        b = self.keep(goal=shared + "新增\n" + shared)
        self.assertEqual(self.compare(a, b).splitlines()[3:], ["目标", "- [10001] '删除'", "+ [10001] '新增'"])

    def test_long_reorder_keeps_every_repeated_line_in_a_compact_mapping(self):
        repeated = "a\n" * 21200
        a = self.keep(goal="FIRST\n" + repeated)
        b = self.keep(goal=repeated + "FIRST")
        for source, target, order in ((a, b, "2..21201, 1"), (b, a, "21201, 1..21200")):
            self.assertEqual(self.compare(source, target).splitlines()[3:],
                             ["目标", "  共同项顺序变化，按目标版本排列的原序号为 " + order])

    def test_reorder_ranges_respect_direction_gaps_and_short_runs(self):
        a = self.keep(blockers=list("abcdefghi"))
        b = self.keep(blockers=list("dcbaXfghi"))
        self.assertEqual(self.compare(a, b).splitlines()[3:],
                         ["阻碍", "- [5] 'e'", "+ [5] 'X'", "  共同项顺序变化，按目标版本排列的原序号为 4..1, 6..9"])
        c = self.keep(blockers=list("dcbaXghi"))
        self.assertEqual(self.compare(a, c).splitlines()[-1], "  共同项顺序变化，按目标版本排列的原序号为 4..1, 7, 8, 9")

    def test_exact_ids_required_on_both_sides_with_no_fallback(self):
        unknown = "h1-" + "0" * 64
        self.compare(unknown, unknown, expected=2)
        self.assertFalse(self.path.parent.exists())
        evicted = self.keep()
        for _ in range(history.MAX_VERSIONS):
            a = self.keep()
        raw = self.path.read_bytes()
        for invalid in (evicted, unknown, cli.sha(raw), a[:-1], a.upper(), a + "\n", "\x1b[2J", "missing"):
            self.compare(a, invalid, expected=2)
            self.compare(invalid, a, expected=2)
        self.assertEqual(self.path.read_bytes(), raw)

    def test_no_partial_output_or_rewrite_on_bad_history(self):
        a = self.keep()
        b = self.keep(goal="不同目标")
        data = json.loads(self.path.read_bytes())
        first, second = data["handoff_history"]
        for entries in ([first, first, second], [first, dict(second, self_reported={})],
                        [first, dict(second, version=a)], [], None):
            raw = json.dumps(dict(data, handoff_history=entries)).encode()
            self.path.write_bytes(raw)
            self.compare(a, b, expected=2)
            self.assertEqual(self.path.read_bytes(), raw)
        self.path.write_bytes(b"[" * 3000 + b"]" * 3000)
        self.compare(a, b, expected=2)

    def test_only_the_exact_unambiguous_history_key_can_select_versions(self):
        a = self.keep()
        b = self.keep(goal="不同目标")
        original = self.path.read_bytes()
        # With last-key-wins decoding the second document would look valid.
        for raw in (original.replace(b'"handoff_history"', b'"handoff_history "'),
                    b'{"handoff_\\u0068istory": [], ' + original[1:]):
            self.path.write_bytes(raw)
            self.compare(a, b, expected=2)
            self.assertEqual(self.path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
