"""The draft comparison must not change the submit payload or executable script."""

import base64
import hashlib
from html import unescape
import json
import re
from urllib.parse import urlencode

from relay.cli import path_for
from test_ui import RelayTestCase


class DraftPageTests(RelayTestCase):
    def test_invalid_saved_fields_have_no_comparison_baseline(self):
        self.relay("save", "--goal", "Original", "--next", "Initial")
        draft = dict(self.get_form(), next="Local")
        path = path_for(self.root)
        original = path.read_bytes()
        for key, value in ((b'"Original"', b"1e400"), (b'"Initial"', b"-1e400"),
                           (b'"Original"', b'{"nested":1e400}'), (b'"Initial"', b"42"),
                           (b'"Original"', b"null"), (b'"Initial"', b"false")):
            with self.subTest(key=key, value=value):
                broken = original.replace(key, value)
                path.write_bytes(broken)
                status, page = self.post(draft)
                self.assertEqual(status, 409)
                self.assertEqual(re.search(r' data-saved="([^"]*)"', page)[1], "null")
                self.assertEqual(self.form(page)["next"], "Local")
                self.assertEqual(path.read_bytes(), broken)

    def test_conflict_and_invalid_drafts_use_saved_text_outside_the_script(self):
        original = self.get_form()
        saved = dict(goal='任务 "A" & </script>', next="Next", done="One\nTwo", blocker="")
        self.assertEqual(self.post({**original, **saved})[0], 303)
        for goal, expected in (("My draft", 409), ("  ", 400)):
            with self.subTest(status=expected):
                draft = dict(goal=goal, next="Local", done="", blocker="</textarea>")
                status, page, headers = self.request(
                    "POST", "/save", urlencode({**original, **draft}),
                    {"Content-Type": "application/x-www-form-urlencoded"}, include_headers=True)
                self.assertEqual(status, expected)
                fields = self.form(page)
                self.assertEqual({key: fields[key] for key in draft}, draft)
                baseline = re.search(r' data-saved="([^"]*)"', page)
                self.assertIsNotNone(baseline)
                self.assertEqual(json.loads(unescape(baseline[1])), saved)
                self.assertNotIn(saved["goal"], page)
                scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
                self.assertEqual(len(scripts), 1)
                digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
                self.assertIn(f"script-src 'sha256-{digest}'", dict(headers)["Content-Security-Policy"])
