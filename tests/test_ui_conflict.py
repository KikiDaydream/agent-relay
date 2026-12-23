"""HTTP checks for the saved fields offered on an editable comparison."""

import base64
import hashlib
from html import escape
import re
from urllib.parse import urlencode

from relay.cli import path_for
from test_ui import RelayTestCase


class ConflictPageTests(RelayTestCase):
    def test_choices_use_escaped_text_outside_the_script_and_form(self):
        original = self.get_form()
        saved = dict(goal='Task "</script>" &', next="Go", done="（空）", blocker="")
        self.assertEqual(self.post({**original, **saved})[0], 303)
        draft = dict(original, goal="Draft", next="Next", blocker="Local")
        status, page, headers = self.request(
            "POST", "/save", urlencode(draft), {"Content-Type": "application/x-www-form-urlencoded"},
            include_headers=True)
        self.assertEqual(status, 409)
        self.assertEqual(self.form(page), dict(draft, revision=self.get_form()["revision"]))
        rows = re.findall(r'data-field="(\w+)"><div class="label">[^<]*</div><div class="saved">(.*?)</div>',
                          page, re.S)
        self.assertEqual(rows, [(key, escape(value)) for key, value in saved.items()])
        self.assertNotIn(saved["goal"], page)
        script = re.search(r'<script type="module">(.*?)</script>', page, re.S)
        self.assertIsNotNone(script)
        digest = base64.b64encode(hashlib.sha256(script[1].encode()).digest()).decode()
        self.assertIn(f"'sha256-{digest}'", dict(headers)["Content-Security-Policy"])
        self.assertEqual(dict(headers)["Cache-Control"], "no-store")

    def test_no_saved_handoff_offers_no_field_replacements(self):
        self.relay("save", "--goal", "Task", "--next", "Seed")
        draft = self.get_form()
        path_for(self.root).unlink()
        status, page = self.post(draft)
        self.assertEqual(status, 409)
        self.assertEqual(self.form(page), dict(draft, revision="missing"))
        self.assertNotIn('<script type="module">', page)
        self.assertFalse(path_for(self.root).exists())
