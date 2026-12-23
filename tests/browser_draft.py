"""Optional Playwright checks for unsaved handoffs and native leave prompts."""

import json
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from browser_history import launch, submit
from relay.cli import path_for
from test_ui import RelayTestCase


class DraftGuardTests(RelayTestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = launch(pw)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        super().setUp()
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        context = self.browser.new_context()
        self.addCleanup(context.close)
        self.tab = context.new_page()
        self.dialogs = []
        self.stay = False
        self.tab.on("dialog", self.handle_dialog)

    def handle_dialog(self, dialog):
        self.dialogs.append(dialog.type)
        if self.stay:
            dialog.dismiss()
        else:
            dialog.accept()

    def test_cancel_refresh_then_review_repeated_conflict_and_save(self):
        self.relay("save", "--goal", "Task", "--next", "Initial")
        tab = self.tab
        tab.goto(self.url)
        revision = tab.locator("[name=revision]").input_value()
        requests = []
        tab.on("request", lambda request: requests.append(request.method))
        tab.locator("#next").click()
        tab.locator("#next").fill("Draft")
        tab.locator("#done").fill("First\n</textarea>&")
        other = tab.context.new_page()
        other.goto(self.url)
        other.locator("#next").fill("Second tab")
        self.assertEqual(submit(other), 303)
        checkpoint = path_for(self.root)
        winner = checkpoint.read_bytes()

        tab.bring_to_front()
        self.assertEqual(self.dialogs, [])
        self.assertTrue(tab.locator("#unsaved").is_visible())
        self.stay = True
        for count in (1, 2):
            tab.get_by_text("刷新状态").click()
            self.assertEqual(self.dialogs, ["beforeunload"] * count)
            self.assertEqual(tab.locator("[name=revision]").input_value(), revision)
            self.assertEqual(tab.locator("#next").input_value(), "Draft")
            self.assertEqual(tab.locator("#done").input_value(), "First\n</textarea>&")
            self.assertEqual(checkpoint.read_bytes(), winner)
        self.assertEqual(requests, [])
        self.assertEqual(tab.url, self.url)
        self.assertEqual(tab.evaluate("[localStorage.length, sessionStorage.length]"), [0, 0])

        self.dialogs.clear()
        self.assertEqual(submit(tab), 409)
        self.assertIn("Second tab", tab.locator(".saved").all_text_contents())
        tab.get_by_text("刷新状态").click()
        self.assertEqual(self.dialogs, ["beforeunload"])
        self.assertEqual(checkpoint.read_bytes(), winner)
        other.locator("#next").fill("Updated again")
        self.assertEqual(submit(other), 303)
        self.stay = False
        self.dialogs.clear()
        self.assertEqual(submit(tab), 409)
        self.assertIn("Updated again", tab.locator(".saved").all_text_contents())
        self.assertEqual(submit(tab), 303)
        self.assertTrue(tab.locator("#unsaved").is_hidden())
        tab.locator("#goal").click()
        tab.reload()
        self.assertEqual(self.dialogs, [])
        saved = json.loads(checkpoint.read_bytes())
        self.assertEqual(saved["next_action"], "Draft")
        self.assertEqual(saved["done_claims"], ["First", "</textarea>&"])

    def test_clean_reverted_saved_and_read_only_pages_leave_quietly(self):
        self.relay("save", "--goal", "Task", "--next", "Next", "--done", "One", "--done", "Two")
        tab = self.tab
        tab.goto(self.url)
        tab.locator("#goal").click()
        tab.reload()
        tab.locator("#goal").press("End")
        tab.locator("#goal").press("x")
        self.assertTrue(tab.locator("#unsaved").is_visible())
        tab.locator("#goal").press("ControlOrMeta+z")
        self.assertEqual(tab.locator("#goal").input_value(), "Task")
        self.assertTrue(tab.locator("#unsaved").is_hidden())
        for name in ("goal", "next", "done", "blocker"):
            field = tab.locator("#" + name)
            original = field.input_value()
            field.click()
            field.fill("Changed")
            field.fill(original)
        tab.get_by_text("刷新状态").click()
        tab.locator("#blocker").fill("待核对")
        self.assertEqual(submit(tab), 303)
        tab.locator("#blocker").click()
        viewer = self.start_server(read_only=True)
        tab.goto(f"http://127.0.0.1:{viewer.server_port}/")
        tab.locator("h1").click()
        tab.reload()
        self.assertEqual(self.dialogs, [])

    def test_matching_the_saved_comparison_clears_conflict_guard(self):
        self.relay("save", "--goal", "Task", "--next", "Next")
        tab = self.tab
        tab.goto(self.url)
        updated = 'Changed & "quoted" </script>'
        self.relay("save", "--done", updated, "--done", "Two")
        self.assertEqual(submit(tab), 409)
        self.assertTrue(tab.locator("#unsaved").is_visible())
        tab.locator("#done").fill(updated + "\nTwo")
        self.assertTrue(tab.locator("#unsaved").is_hidden())
        tab.get_by_text("刷新状态").click()
        self.assertEqual(self.dialogs, [])
        self.assertEqual(tab.locator("#done").input_value(), updated + "\nTwo")

    def test_reload_and_navigation_discard_only_after_confirmation(self):
        tab = self.tab
        tab.goto(self.url)
        for name in ("goal", "next", "done", "blocker"):
            field = tab.locator("#" + name)
            field.click()
            field.fill("Unsaved")
            tab.reload()
            self.assertEqual(self.dialogs, ["beforeunload"])
            self.dialogs.clear()
            self.assertEqual(field.input_value(), "")
        tab.locator("#goal").click()
        tab.locator("#goal").fill("Unsaved")
        tab.goto("about:blank")
        self.assertEqual(self.dialogs, ["beforeunload"])
        self.assertFalse(path_for(self.root).exists())

    def test_failed_validation_and_write_leave_draft_protected(self):
        tab = self.tab
        tab.goto(self.url)
        tab.locator("#goal").fill("Task")
        tab.locator("#next").fill("中" * 3900)
        tab.locator("button[type=submit]").click()
        self.assertTrue(tab.locator("#size-error").is_visible())
        self.stay = True
        tab.get_by_text("刷新状态").click()
        self.assertEqual(self.dialogs, ["beforeunload"])
        tab.locator("#next").fill("   ")
        self.assertEqual(submit(tab), 400)
        tab.get_by_text("刷新状态").click()
        self.assertEqual(self.dialogs, ["beforeunload"] * 2)
        tab.locator("#next").fill("Next")
        with patch("relay.ui.save", side_effect=PermissionError("read only")):
            self.assertEqual(submit(tab), 400)
        tab.get_by_text("刷新状态").click()
        self.assertEqual(self.dialogs, ["beforeunload"] * 3)
        self.assertFalse(path_for(self.root).exists())
        self.assertEqual(submit(tab), 303)
        self.assertEqual(self.dialogs, ["beforeunload"] * 3)

    def test_cancelled_submit_and_unreadable_checkpoint_still_guard_draft(self):
        tab = self.tab
        tab.goto(self.url)
        tab.locator("#goal").fill("Task")
        tab.locator("#next").fill("Next")
        tab.evaluate("""document.querySelector("form").addEventListener(
            "submit", event => event.preventDefault(), {once: true})""")
        tab.locator("button[type=submit]").click()
        self.stay = True
        tab.get_by_text("刷新状态").click()
        self.assertEqual(self.dialogs, ["beforeunload"])
        checkpoint = path_for(self.root)
        checkpoint.parent.mkdir(exist_ok=True)
        checkpoint.write_bytes(b"broken")
        self.assertEqual(submit(tab), 400)
        self.assertIn("无法核对", tab.get_by_role("alert").inner_text())
        tab.locator("#goal").click()
        self.stay = False
        tab.goto("about:blank")
        self.assertEqual(self.dialogs, ["beforeunload"] * 2)
        self.assertEqual(checkpoint.read_bytes(), b"broken")
