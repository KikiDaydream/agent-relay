"""Optional Playwright tests. Reach the editor and submit using only the keyboard."""

import json
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from browser_history import launch
from relay.cli import path_for
from test_ui import RelayTestCase


def tab_to(page, target):
    for _ in range(16):
        if target.evaluate("element => element === document.activeElement"):
            return
        page.keyboard.press("Tab")
    raise AssertionError(f"Tab did not reach {target}")


def edit(page, key, value):
    tab_to(page, page.locator("#" + key))
    page.keyboard.press("Control+a")
    page.keyboard.insert_text(value)


def save(page):
    tab_to(page, page.locator("button[type=submit]"))
    with page.expect_event("load"), page.expect_response(lambda r: r.request.method == "POST") as response:
        page.keyboard.press("Enter")
    return response.value.status


def follow(page, name, target):
    tab_to(page, page.get_by_role("link", name=name, exact=True))
    page.keyboard.press("Enter")
    expect(page.locator("#" + target)).to_be_focused()
    expect(page.locator("#" + target)).to_be_in_viewport()


class RecoveryTests(RelayTestCase):
    def setUp(self):
        super().setUp()
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = launch(pw, allow_cache=True)
        self.addCleanup(browser.close)
        self.context = browser.new_context(viewport={"width": 375, "height": 640})
        self.page = self.context.new_page()
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        self.path = path_for(self.root)
        self.posts = []
        self.page.on("request", lambda r: self.posts.append(r.url) if r.method == "POST" else None)
        self.page.goto(self.url)

    def assert_notice(self, text):
        alert = self.page.get_by_role("alert")
        expect(alert).to_be_focused()
        expect(alert).to_be_in_viewport()
        expect(alert).to_have_attribute("aria-live", "off")
        self.assertIn(text, alert.inner_text())
        expect(alert).to_have_accessible_name(alert.inner_text())

    def test_native_required_then_whitespace_in_second_field(self):
        page = self.page
        expect(page.locator("body")).to_be_focused()
        tab_to(page, page.locator("button[type=submit]"))
        page.keyboard.press("Enter")
        expect(page.locator("#goal")).to_be_focused()
        self.assertEqual(self.posts, [])
        edit(page, "goal", "Task")
        edit(page, "next", " 　")
        edit(page, "done", "Local")
        self.assertEqual(save(page), 400)
        self.assert_notice("1 项需要更正")
        field = page.locator("#next")
        reason = "请填写下一步，不能只含空白"
        expect(field).to_have_accessible_description(reason)
        expect(field).to_have_attribute("aria-invalid", "true")
        self.assertEqual(page.locator("[aria-invalid=true]").count(), 1)
        follow(page, reason, "next")
        self.assertFalse(self.path.exists())
        edit(page, "next", "Fixed")
        self.assertIsNone(field.get_attribute("aria-invalid"))
        self.assertIsNone(field.get_attribute("aria-describedby"))
        self.assertEqual(save(page), 303)
        expect(page.locator("body")).to_be_focused()
        self.assertEqual(json.loads(self.path.read_bytes())["done_claims"], ["Local"])
        self.assertEqual(self.posts, [self.url + "save"] * 2)

    def test_compare_and_resume_after_another_window_saves_twice(self):
        a = self.page
        edit(a, "goal", "Local")
        edit(a, "next", "My step")
        edit(a, "done", "Local work")
        b = self.context.new_page()
        b.goto(self.url)
        edit(b, "goal", "Other")
        edit(b, "next", "Their step")
        self.assertEqual(save(b), 303)
        for step in ("Their step", "Another change"):
            a.bring_to_front()
            before = self.path.read_bytes()
            self.assertEqual(save(a), 409)
            self.assert_notice("其他窗口")
            revision = a.locator("[name=revision]").input_value()
            follow(a, "核对已保存内容", "saved-heading")
            self.assertIn(step, a.locator(".saved").all_text_contents())
            follow(a, "编辑下一步", "next")
            self.assertEqual(a.locator("#next").input_value(), "My step")
            self.assertEqual(a.locator("[name=revision]").input_value(), revision)
            self.assertEqual(self.path.read_bytes(), before)
            if step == "Their step":
                b.bring_to_front()
                edit(b, "next", "Another change")
                self.assertEqual(save(b), 303)
        edit(a, "next", "Combined")
        self.assertEqual(save(a), 303)
        self.assertEqual(self.posts, [self.url + "save"] * 3)
        saved = json.loads(self.path.read_bytes())
        self.assertEqual((saved["goal"], saved["next_action"], saved["done_claims"]),
                         ("Local", "Combined", ["Local work"]))

    def test_size_then_write_and_dashboard_failures(self):
        page = self.page
        edit(page, "goal", "Task")
        edit(page, "next", "Step")
        edit(page, "done", "中" * 3700)
        tab_to(page, page.locator("button[type=submit]"))
        page.keyboard.press("Enter")
        self.assert_notice("超过 32768")
        self.assertEqual(self.posts, [])
        page.keyboard.press("Tab")
        expect(page.locator("#goal")).to_be_focused()
        edit(page, "done", "Short")
        expect(page.locator("#size-error")).to_be_hidden()
        with patch("relay.ui.save", side_effect=PermissionError("denied")):
            self.assertEqual(save(page), 400)
            self.assert_notice("保存失败")
            with patch("relay.ui.load_versioned", side_effect=OSError("offline")):
                self.assertEqual(save(page), 400)
                self.assert_notice("暂时无法核对")
        follow(page, "继续编辑草稿", "goal")
        self.assertEqual(page.locator("#done").input_value(), "Short")
        self.assertFalse(self.path.exists())
        self.assertEqual(save(page), 303)

    def test_read_only_return_and_script_free_recovery(self):
        page = self.page
        server = self.start_server(read_only=True)
        page.goto(f"http://127.0.0.1:{server.server_port}/")
        expect(page.locator("body")).to_be_focused()
        self.assertEqual(page.locator(".recovery").count(), 0)
        page.go_back(wait_until="commit")
        expect(page).to_have_url(self.url)
        expect(page.locator("body")).to_be_focused()

        plain = self.context.browser.new_page(java_script_enabled=False)
        self.addCleanup(plain.close)
        plain.goto(self.url)
        edit(plain, "goal", " ")
        edit(plain, "next", "Local")
        self.assertEqual(save(plain), 400)
        follow(plain, "请填写任务目标，不能只含空白", "goal")
        edit(plain, "goal", "Task")
        self.assertEqual(save(plain), 303)
        self.assertEqual(json.loads(self.path.read_bytes())["next_action"], "Local")
