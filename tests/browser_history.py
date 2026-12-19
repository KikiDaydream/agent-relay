"""Optional Playwright regressions for history restoration and conflict forms."""

import json
import os
import unittest

from playwright.sync_api import sync_playwright

from test_ui import RelayTestCase
from relay.cli import path_for


def submit(tab):
    with tab.expect_response(lambda r: r.request.method == "POST") as response:
        tab.locator("button[type=submit]").click()
    tab.wait_for_load_state()
    return response.value.status


def launch(pw, allow_cache=False):
    executable = os.environ.get("RELAY_BROWSER")
    if executable == "firefox":
        prefs = {"network.proxy.type": 0}
        if not allow_cache:
            prefs["browser.sessionhistory.max_total_viewers"] = 0
        return pw.firefox.launch(firefox_user_prefs=prefs)
    return pw.chromium.launch(
        executable_path=executable,
        ignore_default_args=["--disable-back-forward-cache"] if allow_cache else [],
    )


class HistoryTests(RelayTestCase):
    def test_back_after_save(self):
        self.check_history(save_first=True)

    def test_back_after_leaving(self):
        self.check_history(save_first=False)

    def test_back_with_page_cache_enabled(self):
        self.check_history(save_first=False, allow_cache=True)

    def check_history(self, save_first, allow_cache=False):
        self.relay("save", "--goal", "Task", "--next", "Initial")
        url = f"http://127.0.0.1:{self.server.server_port}/"
        with sync_playwright() as pw:
            browser = launch(pw, allow_cache)
            context = browser.new_context()
            context.add_init_script("addEventListener('pageshow', e => window.restored = e.persisted)")
            a, b = context.new_page(), context.new_page()
            # Distinguish the initial GET from the redirect back to / after POST.
            original = url + "?tab=a"
            a.goto(original)
            b.goto(url)
            a.bring_to_front()
            a.locator("#next").fill("A")
            if save_first:
                self.assertEqual(submit(a), 303)
            else:
                a.goto("about:blank")
            b.bring_to_front()
            b.reload()
            b.locator("#next").fill("B")
            self.assertEqual(submit(b), 303)
            self.assertEqual(json.loads(path_for(self.root).read_bytes())["next_action"], "B")
            latest = b.locator("[name=revision]").input_value()

            a.bring_to_front()
            response = a.go_back(wait_until="commit")
            a.wait_for_url(original, wait_until="commit")
            a.wait_for_function("typeof window.restored === 'boolean' && !!document.querySelector('#next')")
            restored = a.evaluate("window.restored")
            current = a.locator("[name=revision]").input_value() == latest
            next_action = a.locator("#next")
            default, actual = next_action.evaluate("el => [el.defaultValue, el.value]")
            a.locator("#done").fill("New work")
            status = submit(a)
            saved = json.loads(path_for(self.root).read_bytes())
            print(f"{browser.version} GET={response.status if response else None} "
                  f"pageshow.persisted={restored} latest={current} "
                  f"default={default!r} value={actual!r} POST={status} saved={saved['next_action']!r}")
            self.assertEqual(saved["next_action"], "B")
            if not allow_cache:
                self.assertFalse(restored)
                self.assertEqual(response.status, 200)
                self.assertTrue(current)
            if current:
                self.assertEqual(default, "B")
                self.assertEqual(actual, "B")
                self.assertEqual(status, 303)
                self.assertEqual(saved["done_claims"], ["New work"])
            else:
                self.assertEqual(status, 409)
                self.assertEqual(a.locator("#next").input_value(), actual)
                self.assertEqual(a.locator("#done").input_value(), "New work")
                self.assertIn("B", a.locator(".saved").all_text_contents())
            browser.close()

    def test_correct_conflict_after_validation_error(self):
        with sync_playwright() as pw:
            browser = launch(pw)
            tab = browser.new_page()
            tab.goto(f"http://127.0.0.1:{self.server.server_port}/")
            draft = ['Task', 'Next', '</textarea><b>draft</b>', 'A & B']
            for key, value in zip(("goal", "next", "done", "blocker"), draft):
                tab.locator(f"#{key}").fill(value)
            self.relay("save", "--goal", "Other", "--next", "B", "--done", "<b>saved</b>", "--blocker", "&")
            self.assertEqual(submit(tab), 409)
            revision = tab.locator("[name=revision]").input_value()
            tab.locator("#goal").fill("  ")
            self.assertEqual(submit(tab), 400)
            self.assertEqual(tab.locator("[name=revision]").input_value(), revision)
            self.assertEqual(tab.locator(".saved").all_text_contents(), ["Other", "B", "<b>saved</b>", "&"])
            self.assertEqual(tab.locator("button[type=submit]").inner_text(), "确认覆盖并保存")
            self.assertEqual(tab.locator("#done").input_value(), draft[2])
            self.relay("save", "--next", "C")
            tab.locator("#goal").fill(draft[0])
            self.assertEqual(submit(tab), 409)
            self.assertIn("C", tab.locator(".saved").all_text_contents())
            self.assertEqual(json.loads(path_for(self.root).read_bytes())["next_action"], "C")
            self.assertEqual(submit(tab), 303)
            saved = json.loads(path_for(self.root).read_bytes())
            self.assertEqual([saved["goal"], saved["next_action"], *saved["done_claims"], *saved["blockers"]], draft)
            browser.close()


if __name__ == "__main__":
    unittest.main()
