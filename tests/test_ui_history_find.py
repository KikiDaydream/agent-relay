"""HTTP boundaries of the progressive command history finder."""

import base64
import hashlib
from html import escape
import json
import re

from relay.cli import path_for
from test_ui import RelayTestCase


class HistoryFindPageTests(RelayTestCase):
    def test_only_checkable_rows_are_indexed_and_scripts_are_static(self):
        self.relay("save", "--goal", "Task", "--next", "Next")
        path = path_for(self.root)
        data = json.loads(path.read_bytes())
        payload = '"></div><script>bad()</script>&'
        record = dict(command=["run", "a b"], recorded_at="old", exit_code=-9)
        damaged = [
            None, {"exit_code": 7}, dict(record, changed_during_run=1),
            dict(record, command=["bad\0arg"]), dict(record, recorded_at="bad\n"),
            *[dict(record, exit_code=value) for value in (None, True, 1.0, "1")],
            *[dict(record, cwd=value) for value in (None, "", "/absolute", "../parent", "\ud800")],
        ]
        records = [record, dict(record, cwd=".", exit_code=0),
                   dict(record, command=["run", "a", "b"], cwd=payload, recorded_at=payload), *damaged]
        path.write_bytes(json.dumps(dict(data, records=records)).encode())
        before = path.read_bytes(), path.stat().st_mtime_ns
        viewer = self.start_server(read_only=True)
        for server in (self.server, viewer):
            status, page, headers = self.request("GET", "/", server=server, include_headers=True)
            self.assertEqual(status, 200)
            if server is viewer:
                for text in (viewer.token, "<form", "/save", 'name="revision"'):
                    self.assertNotIn(text, page)
            else:
                self.assertEqual(self.form(page)["revision"], hashlib.sha256(before[0]).hexdigest())
            self.assertIn("第 4 条命令记录无效", page)
            self.assertIn("未知（记录中的 cwd 为 null）", page)
            self.assertNotIn(payload, page)
            self.assertIn(escape(payload), page)
            self.assertEqual(re.findall(r' data-command="(\d+)"', page), ["3", "2", "2"])
            self.assertEqual(page.count(' data-directory="."'), 2)
            self.assertEqual(page.count(" data-failed>"), 2)
            self.assertIn(f'data-directory="{escape(repr(payload))}"', page)
            scripts = re.findall(r'<script type="module">(.*?)</script>', page, re.S)
            self.assertEqual(len(scripts), 1)
            self.assertNotIn("bad()", scripts[0])
            digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
            self.assertIn(f"'sha256-{digest}'", dict(headers)["Content-Security-Policy"])
            self.assertEqual(dict(headers)["Cache-Control"], "no-store")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
