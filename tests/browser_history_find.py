"""Optional Playwright regressions for finding an earlier command failure."""

import json
import sys
import unittest

from playwright.sync_api import sync_playwright

from browser_history import launch, submit
from relay.cli import path_for
from test_ui import RelayTestCase


class HistoryFindTests(RelayTestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = launch(pw)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        super().setUp()
        self.relay("save", "--goal", "Task", "--next", "Next")
        self.path = path_for(self.root)
        self.data = json.loads(self.path.read_bytes())

    def history(self, records):
        self.path.write_bytes(json.dumps(dict(self.data, records=records)).encode())
        return self.state()

    def state(self):
        return self.path.read_bytes(), self.path.stat().st_mtime_ns

    def open_page(self, *, read_only=False, **options):
        server = self.start_server(read_only=True) if read_only else self.server
        tab = self.browser.new_page(**options)
        self.addCleanup(tab.close)
        tab.goto(f"http://127.0.0.1:{server.server_port}/")
        return tab

    def test_keyboard_finds_last_append_before_many_successes_and_clears_in_place(self):
        target = dict(command=["run", "a b"], cwd="pkg", exit_code=7, recorded_at="2099")
        records = [target, dict(target, recorded_at="2001", exit_code=-9)]
        records += [dict(target, recorded_at=str(i), exit_code=0) for i in range(150)]
        records += [dict(target, cwd="pkg/sub"), dict(target, command=["run", "a", "b"]),
                    dict(target, command=["run", "a b", ""]), dict(target, cwd=None),
                    dict(target, exit_code=True), {"exit_code": 2}, None]
        before = self.history(records)
        tab = self.open_page()
        tab.locator("#next").fill("Unsaved")
        form = tab.locator("form")
        snapshot = "form => Array.from(new FormData(form))"
        fields = form.evaluate(snapshot)
        url = tab.url
        requests = []
        tab.on("request", lambda r: requests.append(r.method))
        rows = tab.locator("#history-rows > .row:visible")
        original = rows.all_text_contents()
        self.assertEqual(len(original), len(records))
        query = tab.get_by_role("searchbox", name="命令关键词")
        query.fill("run")
        query.press("Tab")
        command = tab.get_by_role("combobox", name="完整命令")
        self.assertTrue(command.evaluate("el => el === document.activeElement"))
        command.select_option(label="run 'a b'")
        tab.get_by_role("combobox", name="执行目录").select_option(label="'pkg'")
        self.assertEqual(rows.count(), 152)
        self.assertIn("匹配 152 条，失败 2 条", tab.locator("#history-status").inner_text())
        query.press("Enter")
        focused = tab.locator("#history-rows .row:focus")
        self.assertIn("最近一次失败 · 第 2 条", focused.inner_text())
        self.assertIn("退出码 -9", focused.inner_text())
        self.assertIn("2001", focused.inner_text())
        self.assertTrue(focused.evaluate("""el => {
            const rect = el.getBoundingClientRect();
            return rect.top >= 0 && rect.bottom <= innerHeight;
        }"""))
        tab.keyboard.press("Tab")
        tab.keyboard.press("Enter")
        self.assertTrue(query.evaluate("el => el === document.activeElement"))
        query.fill("a b")
        self.assertEqual(rows.count(), 152)
        self.assertEqual(command.locator("option:checked").inner_text(), "run 'a b'")
        query.fill("does not exist")
        query.press("Enter")
        self.assertIn("没有匹配", tab.locator("#history-status").inner_text())
        self.assertTrue(tab.locator("#history-jump").is_disabled())
        self.assertEqual(rows.count(), 0)
        tab.get_by_role("button", name="清除筛选").press("Enter")
        self.assertEqual(rows.all_text_contents(), original)
        self.assertEqual(query.input_value(), "")
        self.assertEqual(form.evaluate(snapshot), fields)
        self.assertEqual(tab.url, url)
        self.assertEqual(requests, [])
        self.assertEqual(tab.evaluate("[localStorage.length, sessionStorage.length]"), [0, 0])
        self.assertEqual(self.state(), before)

    def test_read_only_skips_unknowns_and_keeps_legacy_root_separate_from_subdirectories(self):
        marker = self.path.parent / "ran"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
        legacy = dict(command=command, recorded_at="old", exit_code=5)
        payload = "</script><img src=x onerror=alert(1)>"
        records = [legacy, dict(legacy, cwd=".", exit_code=0), dict(legacy, cwd="pkg", exit_code=0),
                   dict(legacy, command=[payload], cwd="特殊&目录", exit_code=0),
                   dict(legacy, cwd=None), dict(legacy, cwd=".."), dict(legacy, exit_code="9"), None]
        before = self.history(records)
        tab = self.open_page(read_only=True, viewport={"width": 375, "height": 680})
        self.assertEqual(tab.locator("form, img").count(), 0)
        self.assertTrue(tab.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        jump = tab.get_by_role("button", name="定位最近一次失败")
        jump.click()
        self.assertIn("旧版固定", tab.locator(".row:focus").inner_text())
        directory = tab.get_by_role("combobox", name="执行目录")
        directory.select_option(label=".")
        self.assertIn("匹配 2 条，失败 1 条", tab.locator("#history-status").inner_text())
        directory.select_option(label="'pkg'")
        self.assertIn("没有失败记录", tab.locator("#history-status").inner_text())
        self.assertTrue(jump.is_disabled())
        directory.select_option(value="")
        tab.get_by_role("searchbox").fill(payload)
        self.assertEqual(tab.locator("#history-rows > .row:visible").count(), 1)
        self.assertIn(payload, tab.locator("#history-rows > .row:visible").inner_text())
        self.assertFalse(marker.exists())
        self.assertEqual(self.state(), before)

    def test_whitespace_in_arguments_and_directories_remains_distinguishable(self):
        values = ["a b", "a  b", "a\tb", "a\rb", "a\nb", r"a\nb"]
        records = [dict(command=["run", value], cwd=value, recorded_at="same", exit_code=i)
                   for i, value in enumerate(values, 1)]
        self.history(records)
        tab = self.open_page(read_only=True)
        for selector in ("#history-command", "#history-directory"):
            labels = tab.locator(selector + " option").evaluate_all("opts => opts.map(o => o.label)")
            self.assertEqual(len(set(labels)), len(values) + 1)
            for index, label in enumerate(labels[1:]):
                tab.locator(selector).select_option(label=label)
                tab.locator("#history-jump").click()
                self.assertIn(f"退出码 {len(values) - index}", tab.locator(".row:focus").inner_text())
            tab.locator("#history-clear").click()

    def test_conflict_keeps_draft_and_version_and_no_script_keeps_all_rows(self):
        record = dict(command=["fail"], recorded_at="earlier", exit_code=3)
        self.history([record, None, dict(record, exit_code=0)])
        plain = self.open_page(read_only=True, java_script_enabled=False)
        self.assertEqual(plain.locator("#history-rows > .row:visible").count(), 3)
        self.assertEqual(plain.locator("input:visible, button:visible, select:visible").count(), 0)
        tab = self.open_page()
        tab.locator("#next").fill("My draft")
        self.relay("save", "--next", "Other")
        before = self.state()
        self.assertEqual(submit(tab), 409)
        revision = tab.locator("[name=revision]").input_value()
        query = tab.get_by_role("searchbox")
        query.fill("fail")
        query.press("Enter")
        self.assertIn("退出码 3", tab.locator(".row:focus").inner_text())
        self.assertEqual(tab.locator("#next").input_value(), "My draft")
        self.assertEqual(tab.locator("[name=revision]").input_value(), revision)
        self.assertEqual(self.state(), before)


if __name__ == "__main__":
    unittest.main()
