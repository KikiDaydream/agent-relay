"""Optional Playwright regressions for picking individual saved handoff fields."""

import json
import unittest

from playwright.sync_api import sync_playwright

from browser_history import launch, submit
from relay.cli import path_for
from test_ui import RelayTestCase


class ConflictFieldTests(RelayTestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = launch(pw)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        super().setUp()
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        self.path = path_for(self.root)

    def open_page(self):
        tab = self.context.new_page()
        tab.goto(self.url)
        return tab

    def button(self, tab, name):
        control = tab.get_by_role("button", name=name, exact=True)
        self.assertTrue(control.is_visible(), name)
        return control

    def test_adopt_one_field_and_recheck_another_write(self):
        self.relay("save", "--goal", "Task", "--next", "Seed")
        self.relay("record", "--", "git", "rev-parse", "HEAD")
        a, b = self.open_page(), self.open_page()
        draft = dict(goal="Local", next="My next step", done="\nWork <1>\nWork & 2")
        for key, value in draft.items():
            a.locator(f"#{key}").fill(value)
        blocker = '等待 "B" & <b>测试</b>\n</textarea></script> + % 🚧'
        b.locator("#blocker").fill(blocker)
        self.assertEqual(submit(b), 303)
        winner = self.path.read_bytes()
        self.assertEqual(submit(a), 409)
        revision = a.locator("[name=revision]").input_value()
        requests = []
        a.on("request", lambda request: requests.append(request.method))

        a.bring_to_front()
        self.button(a, "将“阻碍”填入草稿").click()
        self.assertEqual(a.locator("#blocker").input_value(), blocker)
        for key, value in draft.items():
            self.assertEqual(a.locator(f"#{key}").input_value(), value)
        self.assertEqual(a.locator("[name=revision]").input_value(), revision)
        self.assertEqual(a.locator(".saved b").count(), 0)
        self.assertEqual(a.evaluate("[localStorage.length, sessionStorage.length]"), [0, 0])
        self.assertEqual(a.url, self.url + "save")
        self.assertEqual(requests, [])
        self.assertEqual(self.path.read_bytes(), winner)

        b.locator("#goal").fill("Updated again")
        self.assertEqual(submit(b), 303)
        latest = self.path.read_bytes()
        self.assertEqual(submit(a), 409)
        self.assertEqual(self.path.read_bytes(), latest)
        self.assertEqual(a.locator("#blocker").input_value(), blocker)
        self.assertIn("Updated again", a.locator(".saved").all_text_contents())
        self.button(a, "将“任务目标”填入草稿").click()
        self.assertEqual(submit(a), 303)
        saved = json.loads(self.path.read_bytes())
        self.assertEqual(saved["goal"], "Updated again")
        self.assertEqual(saved["next_action"], draft["next"])
        self.assertEqual(saved["done_claims"], ["Work <1>", "Work & 2"])
        self.assertEqual(saved["blockers"], blocker.splitlines())
        self.assertEqual(saved["records"], json.loads(winner)["records"])

    def test_keyboard_clear_undo_and_edit_again(self):
        self.relay("save", "--goal", "Task", "--next", "Seed", "--done", "Old", "--blocker", "Old")
        tab = self.open_page()
        self.relay("save", "--clear-done", "--blocker", "（空）")
        self.assertEqual(submit(tab), 409)
        tab.locator("#done").fill("\nA & B\n<local>")
        tab.locator("button[type=submit]").focus()
        tab.keyboard.press("Tab")
        clear = self.button(tab, "清空草稿中的“已完成”")
        self.assertTrue(clear.evaluate("button => button === document.activeElement"))
        tab.keyboard.press("Enter")
        self.assertEqual(tab.locator("#done").input_value(), "")
        self.assertIn("已清空", tab.get_by_role("status").filter(has_text="已完成").inner_text())
        tab.keyboard.press("Space")
        self.assertEqual(tab.locator("#done").input_value(), "\nA & B\n<local>")
        self.assertIn("已恢复", tab.get_by_role("status").filter(has_text="已完成").inner_text())

        clear.click()
        self.button(tab, "将“阻碍”填入草稿").click()
        self.assertEqual(tab.locator("#blocker").input_value(), "（空）")
        tab.locator("#blocker").fill("New edit")
        self.button(tab, "将“阻碍”填入草稿").click()
        self.button(tab, "撤销填入“阻碍”").click()
        self.assertEqual(tab.locator("#blocker").input_value(), "New edit")
        self.assertEqual(submit(tab), 303)
        saved = json.loads(self.path.read_bytes())
        self.assertEqual(saved["done_claims"], [])
        self.assertEqual(saved["blockers"], ["New edit"])

    def test_invalid_retry_keeps_revision_and_size_check(self):
        self.relay("save", "--goal", "Task", "--next", "Seed")
        tab = self.open_page()
        original = tab.locator("[name=revision]").input_value()
        tab.locator("#goal").fill("  ")
        tab.locator("#done").fill("中" * 3000)
        self.relay("save", "--next", "Other", "--done", "One", "--done", "Two")
        self.assertEqual(submit(tab), 400)
        self.button(tab, "将“下一步”填入草稿").click()
        tab.locator("#goal").fill("改" * 1000)
        tab.locator("button[type=submit]").click()
        self.assertTrue(tab.locator("#size-error").is_visible())
        self.button(tab, "将“已完成”填入草稿").click()
        self.assertTrue(tab.locator("#size-error").is_hidden())
        self.assertEqual(tab.locator("#done").input_value(), "One\nTwo")
        self.assertEqual(tab.locator("[name=revision]").input_value(), original)
        self.assertEqual(submit(tab), 409)
        self.assertEqual(tab.locator("#next").input_value(), "Other")
        self.assertEqual(self.get_form()["goal"], "Task")

    def test_multiline_cli_goal_and_pages_without_controls(self):
        self.relay("save", "--goal", "Task", "--next", "Seed")
        tab = self.open_page()
        self.assertEqual(tab.get_by_role("button").count(), 1)
        plain = self.browser.new_page(java_script_enabled=False)
        self.addCleanup(plain.close)
        plain.goto(self.url)
        self.relay("save", "--goal", "First\nSecond", "--next", "Another step")
        before = self.path.read_bytes()
        self.assertEqual(submit(tab), 409)
        self.assertTrue(tab.get_by_text("含有换行").is_visible())
        self.assertEqual(tab.locator("[aria-controls=goal]").count(), 0)
        self.button(tab, "将“下一步”填入草稿").click()
        self.assertEqual(tab.locator("#goal").input_value(), "Task")

        self.assertEqual(submit(plain), 409)
        self.assertEqual(plain.get_by_role("button").all_inner_texts(), ["确认覆盖并保存"])
        self.assertIn("First\nSecond", plain.locator(".saved").all_text_contents())
        self.assertEqual(plain.locator("#next").input_value(), "Seed")
        viewer = self.start_server(read_only=True)
        tab.goto(f"http://127.0.0.1:{viewer.server_port}/")
        self.assertIn("First\nSecond", tab.locator(".saved").all_text_contents())
        self.assertEqual(tab.locator("button, form, script").count(), 0)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
