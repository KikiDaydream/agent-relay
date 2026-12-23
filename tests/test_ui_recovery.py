"""Server-rendered recovery links and revision checks, without Playwright."""

import base64
import hashlib
from html import escape
import re
from urllib.parse import urlencode

from relay.cli import path_for
from test_ui import RelayTestCase


class RecoveryPageTests(RelayTestCase):
    def test_all_invalid_fields_link_to_their_controls_and_keep_the_stale_version(self):
        draft = dict(self.get_form(), goal="　 ", next="x" * 4001,
                     done="y" * 8001, blocker="z" * 8001)
        self.relay("save", "--goal", "Other", "--next", "Current")
        path = path_for(self.root)
        original = path.read_bytes()
        status, page = self.post(draft)
        self.assertEqual(status, 400)
        self.assertEqual(self.form(page), draft)
        self.assertIn("4 项需要更正", page)
        for key, reason in (("goal", "空白"), ("next", "4000"), ("done", "8000"), ("blocker", "8000")):
            self.assertRegex(page, f'<a id="error-{key}" href="#{key}">[^<]*{reason}')
            self.assertRegex(page, f'id="{key}"[^>]*aria-invalid="true" aria-describedby="error-{key}"')
            self.assertEqual(page.count(f'id="{key}"'), 1)
        self.assertIn('href="#saved-heading"', page)
        self.assertIn("重新核对", page)
        fixed = dict(self.form(page), goal="Task", next="Next", done="", blocker="")
        status, page = self.post(fixed)
        self.assertEqual(status, 409)
        self.assertEqual(self.form(page), dict(fixed, revision=self.get_form()["revision"]))
        self.assertNotIn('id="error-', page)
        self.assertNotRegex(page, r'<(?:input|textarea)\b[^>]*aria-invalid=')
        self.assertEqual(path.read_bytes(), original)

    def test_recovery_links_and_script_never_include_draft_data(self):
        initial = self.get_form()
        self.assertEqual(self.post(dict(initial, goal="First", next="Next"))[0], 303)
        value = 'synthetic-draft</textarea><a href="#leak">&"'
        draft = dict(initial, goal="Draft", next="Go", done=value)
        status, page, headers = self.request(
            "POST", "/save", urlencode(draft), {"Content-Type": "application/x-www-form-urlencoded"},
            include_headers=True)
        self.assertEqual(status, 409)
        self.assertIn(escape(value), page)
        self.assertNotIn(value, page)
        self.assertEqual(self.form(page)["done"], value)
        self.assertIn('id="saved-heading" tabindex="-1"', page)
        nav = re.search(r'<nav [^>]*aria-label="返回草稿">(.*?)</nav>', page, re.S)
        self.assertIsNotNone(nav)
        self.assertEqual(re.findall(r'href="([^"]*)"', nav[1]), ["#goal", "#next", "#done", "#blocker"])
        script = re.search(r"<script>(.*?)</script>", page, re.S)[1]
        self.assertNotIn("synthetic-draft", script)
        self.assertEqual(script, re.search(r"<script>(.*?)</script>", self.request("GET", "/")[1], re.S)[1])
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        policy = dict(headers)["Content-Security-Policy"]
        self.assertIn(f"'sha256-{digest}'", policy)
        self.assertNotIn("unsafe-inline", re.search(r"script-src [^;]+", policy)[0])
        self.assertEqual(dict(headers)["Cache-Control"], "no-store")

        path_for(self.root).write_bytes(b"broken")
        status, fallback = self.post(dict(draft, next=" "))
        self.assertEqual(status, 400)
        self.assertIn("暂时无法核对", fallback)
        self.assertIn('id="error-next" href="#next"', fallback)
        self.assertIn('aria-describedby="error-next"', fallback)
        self.assertNotIn('href="#saved-heading"', fallback)
        self.assertEqual(self.form(fallback), dict(draft, next=" "))
