import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stdout
import hashlib
from html import escape
from html.parser import HTMLParser
import http.client
import io
import json
import multiprocessing
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from relay import cli, ui
from relay.cli import path_for, record, resume, save, snapshot

# A paused HTTP request must outlive the other client's Git/CLI subprocesses.
PROCESS_TIMEOUT = 30


def save_during_replace(root, contended):
    """Notify the test only once the child has actually encountered a held OS lock."""
    os.chdir(root)
    if os.name == "nt":
        module, name = cli.msvcrt, "locking"
        nonblocking = (module.LK_NBLCK, 1)
    else:
        module, name = cli.fcntl, "flock"
        nonblocking = (module.LOCK_EX | module.LOCK_NB,)
    lock = getattr(module, name)

    def probe(fd, *args):
        try:
            lock(fd, *nonblocking)
        except (PermissionError, BlockingIOError):
            contended.set()
            lock(fd, *args)

    with patch.object(module, name, probe):
        raise SystemExit(cli.main(["save", "--next", "CLI"]))


class HandoffForm(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.fields = {}
        self.textarea = None
        self.feed(page)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input":
            self.fields[attrs["name"]] = attrs.get("value", "")
        if tag == "textarea":
            self.textarea = attrs["name"]
            self.fields[self.textarea] = ""

    def handle_data(self, data):
        if self.textarea:
            self.fields[self.textarea] += data

    def handle_endtag(self, tag):
        if tag == "textarea":
            self.textarea = None


class RelayTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("config", "core.autocrlf", "false")
        (self.root / "app.py").write_text("print(1)\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-qm", "initial")
        self.server = self.start_server()

    def start_server(self, **options):
        server = ui.RelayServer(self.root, **options)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def git(self, *args, input=None):
        return subprocess.run(["git", "-C", str(self.root), *args], input=input,
                              check=True, capture_output=True).stdout

    def views(self):
        path = path_for(self.root)
        before = path.read_bytes()
        text = io.StringIO()
        with redirect_stdout(text):
            self.assertEqual(resume(self.root), 0)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200, page)
        self.assertEqual(path.read_bytes(), before)
        return text.getvalue(), page

    def request(self, method, path, body=None, headers=None, server=None, *, include_headers=False):
        conn = http.client.HTTPConnection("127.0.0.1", (server or self.server).server_port,
                                          timeout=2 * PROCESS_TIMEOUT)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            text = response.read().decode("utf-8")
            if include_headers:
                return response.status, text, response.getheaders()
            return response.status, text
        finally:
            conn.close()

    def form(self, page):
        fields = HandoffForm(page).fields
        self.assertEqual(set(fields), {"token", "revision", "goal", "next", "done", "blocker"})
        return fields

    def get_form(self, server=None):
        status, page = self.request("GET", "/", server=server)
        self.assertEqual(status, 200, page)
        return self.form(page)

    def post(self, fields, server=None, **headers):
        return self.request("POST", "/save", urlencode(fields),
                            {"Content-Type": "application/x-www-form-urlencoded", **headers}, server)

    def relay(self, *args, expected=0):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONIOENCODING="utf-8")
        result = subprocess.run([sys.executable, "-B", "-m", "relay", *args], cwd=self.root, env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=PROCESS_TIMEOUT)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    @contextmanager
    def pause_request(self, module, name, request, *, after=False):
        """Hold the first call at a known point while a second client makes progress."""
        reached, release = threading.Event(), threading.Event()
        original = getattr(module, name)

        def paused(*args, **kwargs):
            if after:
                value = original(*args, **kwargs)
            if not reached.is_set():
                reached.set()
                if not release.wait(PROCESS_TIMEOUT + 5):
                    raise AssertionError(f"Timed out waiting to release {name}")
            return value if after else original(*args, **kwargs)

        with ThreadPoolExecutor(1) as pool, patch.object(module, name, paused):
            result = pool.submit(request)
            try:
                self.assertTrue(reached.wait(PROCESS_TIMEOUT), f"Did not reach {name}")
                yield result
            finally:
                release.set()


class ReadOnlyUITests(RelayTestCase):
    def test_cli_read_only_is_opt_in(self):
        for flags, expected in ((["--read-only"], True), ([], False)):
            with (self.subTest(flags=flags), patch.object(cli, "repo_root", return_value=self.root),
                  patch.object(ui.webbrowser, "open") as browser,
                  patch.object(ui.RelayServer, "serve_forever", autospec=True) as run):
                self.assertEqual(cli.main(["ui", "--no-browser", "--port", "0", *flags]), 0)
                self.assertIs(run.call_args.args[0].read_only, expected)
                browser.assert_not_called()

    def checkpoint_state(self):
        folder = self.root / cli.DIR
        if not folder.exists():
            return None
        return (folder.stat().st_mtime_ns,
                {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()})

    def check_viewer(self):
        before = self.checkpoint_state()
        viewer = self.start_server(read_only=True)
        status, page = self.request("GET", "/", server=viewer)
        self.assertEqual(status, 200)
        self.assertEqual(self.checkpoint_state(), before)

        # Use this viewer's own token and the current revision so neither check can reject the save.
        fields = dict(self.get_form(), token=viewer.token, goal="尝试覆盖", next="继续")
        origin = f"http://127.0.0.1:{viewer.server_port}"
        status, denied = self.post(fields, viewer, Origin=origin)
        self.assertEqual(status, 403)
        self.assertEqual(self.checkpoint_state(), before)
        for body in (page, denied):
            self.assertFalse(viewer.token in body)
            self.assertIn("只读", body)
            for fragment in ("<form", "<input", "<textarea", "<script", "/save", 'name="revision"'):
                self.assertNotIn(fragment, body)
        return page

    def test_no_handoff_and_default_server_still_editable(self):
        self.assertIn("尚未保存", self.check_viewer())
        self.assertFalse((self.root / cli.DIR).exists())
        fields = dict(self.get_form(), goal="默认可编辑", next="继续")
        self.assertEqual(self.post(fields)[0], 303)
        self.assertEqual(self.post(dict(fields, goal="过期"))[0], 409)
        self.assertEqual(self.get_form()["goal"], "默认可编辑")

    def test_read_only_consumes_only_bounded_complete_requests_before_denial(self):
        viewer = self.start_server(read_only=True)
        limit = ui.REQUEST_LIMIT
        for declared, actual, expected, consumed in (
            (0, 0, 400, 0), (1, 1, 403, 1), (limit, limit, 403, limit),
            (limit + 1, limit + 1, 400, 0), (limit, limit - 1, 400, limit - 1),
        ):
            with self.subTest(declared=declared, actual=actual):
                handler = object.__new__(ui.Handler)
                handler.server = viewer
                handler.path = "/save"
                handler.headers = http.client.HTTPMessage()
                handler.headers["Host"] = f"127.0.0.1:{viewer.server_port}"
                handler.headers["Content-Type"] = "application/x-www-form-urlencoded"
                handler.headers["Content-Length"] = str(declared)
                handler.rfile = io.BytesIO(b"x" * actual)
                handler.respond = lambda body, status: (status, handler.rfile.tell())
                with (patch.object(handler.rfile, "read", wraps=handler.rfile.read) as read,
                      patch.object(handler, "save_form") as form):
                    self.assertEqual(handler.do_POST(), (expected, consumed))
                    form.assert_not_called()
                    if consumed:
                        read.assert_called_once_with(declared)
                    else:
                        read.assert_not_called()

    def test_read_only_hides_token_and_revision_and_isolates_bad_history(self):
        self.relay("save", "--goal", "初始", "--next", "继续")
        path = path_for(self.root)
        data = json.loads(path.read_bytes())
        first = {"command": ["first<&>"], "recorded_at": "2026-01-01T00:00:00Z",
                 "exit_code": 0, "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        data["records"] = [first, None, dict(first, command=["last"], exit_code=7)]
        path.write_text(json.dumps(data), encoding="utf-8")
        before = self.checkpoint_state()
        viewer = self.start_server(read_only=True)
        fields = dict(self.get_form(), token=viewer.token, goal="中" * 3500)
        revision = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(fields["revision"], revision)
        # A valid form at the wire limit, including the viewer's own token and current revision.
        padding = ui.REQUEST_LIMIT - len(urlencode(fields))
        self.assertTrue(0 < padding <= 8000)
        fields["done"] = "x" * padding
        body = urlencode(fields)
        self.assertEqual(len(body), ui.REQUEST_LIMIT)
        headers = {"Content-Type": "application/x-www-form-urlencoded",
                   "Origin": f"http://127.0.0.1:{viewer.server_port}"}
        status, page, get_headers = self.request("GET", "/", server=viewer, include_headers=True)
        self.assertEqual(status, 200)
        for detail in ("first&lt;&amp;&gt;", "第 2 条命令记录无效", "last", "退出码 7"):
            self.assertIn(detail, page)
        self.assertEqual(page.count("对应当前快照"), 2)
        with (patch.object(ui.Handler, "save_form") as form, patch.object(ui, "parse_qs") as parse,
              patch.object(ui, "save") as write):
            status, denied, post_headers = self.request("POST", "/save", body, headers, viewer, include_headers=True)
            self.assertEqual(status, 403)
            self.assertIn("只读", denied)
            form.assert_not_called()
            parse.assert_not_called()
            write.assert_not_called()
        for part in (page, str(get_headers), denied, str(post_headers)):
            self.assertNotIn(viewer.token, part)
            self.assertNotIn(revision, part)
        self.assertEqual(self.checkpoint_state(), before)

    def test_conditional_cli_clear_keeps_read_only_403_and_editable_409(self):
        self.relay("save", "--goal", "初始", "--next", "继续", "--blocker", "旧阻碍")
        draft = self.get_form()
        revision = json.loads(self.relay("read").stdout)["revision"]
        self.assertEqual(draft["revision"], revision)
        self.relay("save", "--if-revision", revision, "--clear-blockers")
        before = self.checkpoint_state()
        viewer = self.start_server(read_only=True)
        self.assertEqual(self.post(dict(draft, token=viewer.token), viewer)[0], 403)
        status, page = self.post(draft)
        self.assertEqual(status, 409)
        self.assertEqual(self.form(page)["blocker"], "旧阻碍")
        self.assertEqual(self.get_form()["blocker"], "")
        self.assertEqual(self.checkpoint_state(), before)

    def test_view_writable_handoff_with_and_without_lock(self):
        saved = {key: f'{key}<script>&"' for key in ui.FIELDS}
        self.assertEqual(self.post({**self.get_form(), **saved})[0], 303)
        self.relay("record", "--", sys.executable, "-B", "-c", "import sys; sys.exit(7)", expected=1)
        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        lock = self.root / cli.DIR / "checkpoint.lock"
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    lock.unlink()
                page = self.check_viewer()
                for value in saved.values():
                    self.assertIn(escape(value), page)
                for detail in ("退出码 7", "sys.exit(7)", "可能过期", "工作区已变化", "app.py"):
                    self.assertIn(detail, page)
                self.assertEqual(lock.exists(), not legacy)


class BrowserUITests(RelayTestCase):
    def test_raw_branch_bytes_and_legacy_snapshot_in_text_and_http(self):
        args = argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[])
        save(self.root, args)
        data = cli.load(self.root)
        saved = data["snapshot"]
        del saved["branch_ref"], saved["fingerprint"]
        payload = json.dumps(saved, sort_keys=True, separators=(",", ":")).encode()
        saved["fingerprint"] = hashlib.sha256(payload).hexdigest()
        self.write_fixture(data)
        path = cli.path_for(self.root)
        run = subprocess.run

        def raw_head(args, **kwargs):
            if "symbolic-ref" in args:
                return subprocess.CompletedProcess(args, 0, raw + b"\n", b"")
            return run(args, **kwargs)

        def read_views():
            before = path.read_bytes(), path.stat().st_mtime_ns
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["resume"]), 0)
            status, page = self.request("GET", "/")
            self.assertEqual(status, 200, page)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            self.assertIn("<a&b>", output.getvalue())
            self.assertIn("&lt;a&amp;b&gt;", page)
            self.assertNotIn("<a&b>", page)
            return output.getvalue(), page

        with patch.object(cli, "repo_root", return_value=self.root), patch.object(subprocess, "run", raw_head):
            raw = b"refs/heads/<a&b>\xff"
            for view in read_views():
                self.assertIn("无法确认保存时的分支身份", view)
                self.assertIn(r"\xff", view)
            self.assertEqual(cli.main(["save"]), 0)
            self.assertEqual(cli.main(["record", "--", "git", "rev-parse", "HEAD"]), 0)
            first = cli.load(self.root)["snapshot"]
            self.assertEqual(first["branch_ref"], "hex:" + raw.hex())
            for view in read_views():
                self.assertIn("对应当前快照", view)
            fingerprints = {first["fingerprint"]}
            for raw, label in [(b"refs/heads/<a&b>\xfe", r"\xfe"), ("refs/heads/<a&b>\ufffd".encode(), "\ufffd")]:
                with self.subTest(raw=raw):
                    for view in read_views():
                        self.assertIn(label, view)
                        self.assertIn("分支已变化", view)
                        self.assertIn("可能过期", view)
                    state = cli.snapshot(self.root)
                    self.assertNotIn(state["fingerprint"], fingerprints)
                    fingerprints.add(state["fingerprint"])
            self.assertEqual(state["branch_ref"], "refs/heads/<a&b>\ufffd")

    def test_symbolic_ref_error_in_http_preserves_checkpoint(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = cli.path_for(self.root)
        before = path.read_bytes(), path.stat().st_mtime_ns
        body = urlencode(dict(self.get_form(), goal="新任务", next="检查"))
        with patch.object(cli, "read_branch_ref", side_effect=cli.RelayError("symbolic-ref <failed>")):
            for method, url, payload, expected in [("GET", "/", None, 500), ("POST", "/save", body, 400)]:
                status, page = self.request(method, url, payload, {"Content-Type": "application/x-www-form-urlencoded"})
                self.assertEqual(status, expected)
                self.assertIn("symbolic-ref &lt;failed&gt;", page)
                self.assertNotIn("<failed>", page)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_empty_save_and_detect_drift(self):
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("尚未保存", page)
        self.assertIn('autocomplete="off"', page)
        self.assertFalse((self.root / cli.DIR).exists())
        form = self.form(page)
        form.update(goal="修复缓存", next="检查测试", done="修改一\n修改二", blocker="失败")
        self.assertEqual(self.post(form)[0], 303)
        self.assertTrue((self.root / ".agent-relay" / "checkpoint.json").exists())
        status, page = self.request("GET", "/")
        self.assertIn("快照一致", page)
        self.assertIn("修复缓存", page)
        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("工作区已变化", page)
        self.assertIn("app.py", page)

    def test_rejects_cross_origin_and_escapes_untrusted_text(self):
        form = dict(self.get_form(), goal="<script>alert(1)</script>", next="测试")
        self.assertEqual(self.post(form, Origin="https://example.invalid")[0], 403)
        self.assertEqual(self.post(dict(form, token="wrong"))[0], 403)
        self.assertEqual(self.post(form)[0], 303)
        _, page = self.request("GET", "/")
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertEqual(self.request("GET", "/", headers={"Host": "evil.example"})[0], 403)

    def test_conflict_compares_all_fields_and_rechecks_on_retry(self):
        first, second = self.get_form(), self.get_form()
        saved = {key: f'已存{key}<&"' for key in ("goal", "next", "done", "blocker")}
        draft = {key: f'草稿{key}</textarea>&"' for key in saved}
        self.assertEqual(self.post({**first, **saved})[0], 303)
        status, page = self.post({**second, **draft})
        self.assertEqual(status, 409)
        self.assertIn("覆盖", page)
        for value in [*saved.values(), *draft.values()]:
            self.assertIn(escape(value), page)
            self.assertNotIn(value, page)
        retry = self.form(page)
        current = self.get_form()
        self.assertEqual(retry, {**current, **draft})
        self.assertEqual(current, {**current, **saved})
        self.assertEqual(self.post(dict(current, goal="第三个窗口"))[0], 303)
        status, page = self.post(retry)
        self.assertEqual(status, 409)
        self.assertIn("第三个窗口", page)
        self.assertEqual(self.get_form()["goal"], "第三个窗口")
        self.assertEqual(self.post(self.form(page))[0], 303)
        self.assertEqual(self.get_form()["goal"], draft["goal"])

    def test_get_during_cli_save_keeps_original_revision(self):
        for goal in ("", "B"):
            with self.subTest(goal=goal):
                original = self.get_form()
                self.assertEqual(original["goal"], goal)
                with self.pause_request(ui, "compare_snapshot", self.get_form) as reading:
                    self.relay("save", "--goal", goal + "B", "--next", "继续")
                stale = reading.result()
                self.assertEqual(stale, original)
                self.assertEqual(self.post(dict(stale, goal="草稿", next="新步骤"))[0], 409)
                self.assertEqual(self.get_form()["goal"], goal + "B")

    def test_read_only_lock_allows_resume_and_get(self):
        self.relay("save", "--goal", "任务", "--next", "继续")
        expected = self.get_form()
        lock = self.root / cli.DIR / "checkpoint.lock"
        mode = lock.stat().st_mode
        self.addCleanup(lock.chmod, mode)
        lock.chmod(stat.S_IREAD)
        with self.subTest(reader="GET"):
            self.assertEqual(self.get_form(), expected)
        with self.subTest(reader="resume"):
            self.assertIn("任务", self.relay("resume").stdout)
        if not os.access(lock, os.W_OK):
            self.relay("save", "--goal", "不可写", expected=2)
            draft = dict(expected, goal="不可写", next="草稿", done="<&>", blocker="阻碍")
            status, page = self.post(draft)
            self.assertEqual(status, 400)
            self.assertIn("保存失败", page)
            self.assertEqual(self.form(page), draft)
            self.assertEqual(self.get_form(), expected)

    def test_readers_do_not_create_missing_lock_or_hide_bad_data(self):
        self.relay("save", "--goal", "任务", "--next", "继续")
        expected = self.get_form()
        folder = self.root / cli.DIR
        lock = folder / "checkpoint.lock"
        lock.unlink()
        mode = folder.stat().st_mode
        try:
            folder.chmod(0o555)
            self.assertEqual(self.get_form(), expected)
            self.assertIn("任务", self.relay("resume").stdout)
            if not os.access(folder, os.W_OK):
                self.relay("save", "--goal", "不可写", expected=2)
                self.assertEqual(self.post(dict(expected, goal="不可写"))[0], 400)
                self.assertEqual(self.get_form(), expected)
            self.assertFalse(lock.exists())
        finally:
            folder.chmod(mode)
        cli.path_for(self.root).write_text("not json", encoding="utf-8")
        self.assertEqual(self.request("GET", "/")[0], 500)
        self.assertIn("交接记录无法读取", self.relay("resume", expected=2).stderr)
        self.assertFalse(lock.exists())

    def test_save_error_keeps_escaped_draft_even_if_dashboard_cannot_load(self):
        self.relay("save", "--goal", "A", "--next", "继续")
        draft = {**self.get_form(), **{k: f'草稿{k}</textarea>&"' for k in ui.FIELDS}}
        checkpoint = cli.path_for(self.root)
        original = checkpoint.read_bytes()
        with patch.object(os, "replace", side_effect=PermissionError("<denied>")) as replace:
            status, page = self.post(draft)
        replace.assert_called_once()
        self.assertEqual(status, 400)
        self.assertIn("保存失败", page)
        self.assertIn("&lt;denied&gt;", page)
        self.assertEqual(self.form(page), draft)
        self.assertEqual(checkpoint.read_bytes(), original)
        self.assertFalse(list(checkpoint.parent.glob(".relay-*.tmp")))
        checkpoint.write_text("broken", encoding="utf-8")
        status, page = self.post(draft)
        self.assertEqual(status, 400)
        self.assertIn("无法核对", page)
        self.assertIn('autocomplete="off"', page)
        self.assertEqual(self.form(page), draft)
        for key in ui.FIELDS:
            self.assertIn(escape(draft[key]), page)
            self.assertNotIn(draft[key], page)
        self.assertEqual(checkpoint.read_bytes(), b"broken")
        checkpoint.write_bytes(original)
        self.relay("save", "--goal", "B")
        self.assertEqual(self.post(self.form(page))[0], 409)
        self.assertEqual(self.get_form()["goal"], "B")

    @unittest.skipUnless(os.name == "nt", "Windows replace sharing rules")
    def test_first_writer_retries_only_brief_legacy_reader_contention(self):
        self.relay("save", "--goal", "A", "--next", "继续")
        target = cli.path_for(self.root)
        lock = target.with_suffix(".lock")
        original = target.read_bytes()
        args = cli.parser().parse_args(["save", "--goal", "B"])
        replace = os.replace
        for persistent in (True, False):
            lock.unlink()
            self.assertEqual(cli.load_versioned(self.root)[1], cli.sha(original))
            self.assertFalse(lock.exists())
            with self.subTest(persistent=persistent), target.open("rb") as reader:
                # Keep the same kind of handle as Path.read_bytes() open across
                # the first actual replace. Release it only after a real failure.
                self.assertEqual(reader.read(), original)
                failures = []

                def attempt(src, dst):
                    self.assertTrue(lock.exists())
                    try:
                        replace(src, dst)
                    except PermissionError as exc:
                        failures.append(exc.winerror)
                        if not persistent:
                            reader.close()
                        raise

                with patch.object(os, "replace", attempt):
                    if persistent:
                        with self.assertRaises(PermissionError):
                            cli.save(self.root, args)
                        self.assertEqual(target.read_bytes(), original)
                        self.assertLessEqual(len(failures), 6)
                    else:
                        self.assertEqual(cli.save(self.root, args), 0)
                        self.assertEqual(cli.load(self.root)["goal"], "B")
                self.assertTrue(failures)
                self.assertTrue(set(failures) <= {5, 32, 33})
                self.assertFalse(list(target.parent.glob(".relay-*.tmp")))

    def test_update_during_conflict_render_requires_another_review(self):
        stale = dict(self.get_form(), goal="草稿", next="继续")
        self.relay("save", "--goal", "第一版", "--next", "继续")
        first = self.get_form()
        with self.pause_request(ui, "compare_snapshot", lambda: self.post(stale)) as conflict:
            self.relay("save", "--goal", "第二版")
        status, page = conflict.result()
        self.assertEqual(status, 409)
        self.assertIn("第一版", page)
        self.assertEqual(self.form(page), dict(stale, revision=first["revision"]))
        self.assertEqual(self.post(self.form(page))[0], 409)
        self.assertEqual(self.get_form()["goal"], "第二版")

    def test_invalid_conflict_retry_keeps_comparison_and_revision(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                original = self.get_form()
                saved = {k: f'已存{changed}-{k}<&"' for k in ("goal", "next", "done", "blocker")}
                self.assertEqual(self.post({**original, **saved})[0], 303)
                draft = {k: f'草稿{k}</textarea>&"' for k in saved}
                status, page = self.post({**original, **draft})
                self.assertEqual(status, 409)
                invalid = dict(self.form(page), goal="  ")
                if changed:
                    self.relay("save", "--next", "更新<&>")
                    saved["next"] = "更新<&>"
                status, page = self.post(invalid)
                self.assertEqual(status, 400)
                self.assertEqual(self.form(page), invalid)
                for text in ("请填写", "已保存内容", "你的草稿", "确认覆盖并保存", "保留命令记录"):
                    self.assertIn(text, page)
                for value in (*saved.values(), draft["done"], draft["blocker"]):
                    self.assertIn(escape(value), page)
                    self.assertNotIn(value, page)
                corrected = dict(self.form(page), goal="改正")
                status, page = self.post(corrected)
                if changed:
                    self.assertEqual(status, 409)
                    self.assertEqual(self.get_form()["next"], saved["next"])
                    self.assertEqual(self.post(self.form(page))[0], 303)
                else:
                    self.assertEqual(status, 303)
                current = self.get_form()
                self.assertEqual(current, dict(corrected, revision=current["revision"]))

    def test_validation_error_keeps_draft_and_its_revision(self):
        self.relay("save", "--goal", "A", "--next", "继续")
        original = self.get_form()
        invalid = dict(original, goal=" ", next="草稿", done="一\n二", blocker="<&>")
        with self.pause_request(ui, "compare_snapshot", lambda: self.post(invalid)) as validating:
            self.assertEqual(self.post(dict(original, goal="B"))[0], 303)
        for status, page in (validating.result(), self.post(invalid)):
            self.assertEqual(status, 400)
            draft = self.form(page)
            self.assertEqual(draft, invalid)
            self.assertEqual(self.post(dict(draft, goal="补全"))[0], 409)
            self.assertEqual(self.get_form()["goal"], "B")

    def test_stale_form_cannot_restore_lists_cleared_by_cli(self):
        self.relay("save", "--goal", "任务", "--next", "继续")
        self.relay("record", "--", "git", "rev-parse", "HEAD")
        path = cli.path_for(self.root)
        records = json.loads(path.read_bytes())["records"]
        self.assertEqual(len(records), 1)

        for flags, done, blockers in (
            (("--clear-blockers",), ["已修改"], []),
            (("--clear-done",), [], ["待验证"]),
            (("--clear-done", "--clear-blockers"), [], []),
        ):
            with self.subTest(flags=flags):
                seed = dict(self.get_form(), next="继续", done="已修改", blocker="待验证")
                self.assertEqual(self.post(seed)[0], 303)
                stale = self.get_form()
                self.assertEqual(stale, dict(seed, revision=cli.sha(path.read_bytes())))

                self.relay("save", *flags)
                saved = path.read_bytes()
                revision = cli.sha(saved)
                self.assertNotEqual(revision, stale["revision"])
                status, page = self.post(stale)
                self.assertEqual(status, 409)
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(self.form(page), dict(stale, revision=revision))

                fresh = self.get_form()
                self.assertEqual(fresh, dict(stale, revision=revision, done="\n".join(done),
                                             blocker="\n".join(blockers)))
                self.assertEqual(self.post(dict(fresh, next="复核"))[0], 303)
                updated = path.read_bytes()
                self.assertEqual(self.get_form(), dict(fresh, next="复核", revision=cli.sha(updated)))
                for raw, step in ((saved, "继续"), (updated, "复核")):
                    data = json.loads(raw)
                    self.assertEqual(data["next_action"], step)
                    self.assertEqual(data["done_claims"], done)
                    self.assertEqual(data["blockers"], blockers)
                    self.assertEqual(data["records"], records)

    def test_cli_record_during_web_save_survives_retry(self):
        self.relay("save", "--goal", "A", "--next", "继续")
        draft = dict(self.get_form(), goal="草稿")
        with self.pause_request(cli, "snapshot", lambda: self.post(draft)) as saving:
            self.relay("record", "--", sys.executable, "-B", "-c", "pass")
        status, page = saving.result()
        self.assertEqual(status, 409)
        self.assertIn("退出码 0", page)
        self.assertEqual(self.get_form()["goal"], "A")
        self.assertEqual(self.post(self.form(page))[0], 303)
        data = json.loads(cli.path_for(self.root).read_bytes())
        self.assertEqual(data["goal"], "草稿")
        self.assertEqual(len(data["records"]), 1)

    def test_cli_partial_save_waits_for_web_replace_and_merges(self):
        self.relay("save", "--goal", "A", "--next", "继续")
        draft = dict(self.get_form(), goal="B")
        ctx = multiprocessing.get_context("spawn")
        contended = ctx.Event()
        child = ctx.Process(target=save_during_replace, args=(self.root, contended))
        with self.pause_request(os, "replace", lambda: self.post(draft)) as saving:
            child.start()
            self.addCleanup(child.join, PROCESS_TIMEOUT)
            self.assertTrue(contended.wait(PROCESS_TIMEOUT), "CLI did not contend for the web writer's lock")
        self.assertEqual(saving.result()[0], 303)
        child.join(PROCESS_TIMEOUT)
        self.assertEqual(child.exitcode, 0)
        current = self.get_form()
        self.assertEqual((current["goal"], current["next"]), ("B", "CLI"))

    def test_record_does_not_lock_command_or_overwrite_newer_save(self):
        self.relay("save", "--goal", "A", "--next", "继续")
        command = ("from relay.cli import main; open('runs', 'a').write('x'); "
                   "raise SystemExit(main(['save', '--goal', 'B']))")
        result = self.relay("record", "--", sys.executable, "-B", "-c", command, expected=2)
        for message in ("命令已执行", "未记录", "执行期间"):
            self.assertIn(message, result.stderr)
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        self.assertEqual(self.get_form()["goal"], "B")
        self.assertEqual(cli.load(self.root)["records"], [])

    def test_here_nested_save_conflict_reports_once_and_web_retry_preserves_history(self):
        folder = self.root / "pkg"
        folder.mkdir()
        self.relay("save", "--goal", "原任务", "--next", "待办", "--done", "完成一项")
        self.relay("record", "--", sys.executable, "-B", "-c", "raise SystemExit(6)", expected=1)
        path = cli.path_for(self.root)
        history = json.loads(path.read_bytes())["records"]
        self.assertEqual([entry["exit_code"] for entry in history], [6])
        draft = dict(self.get_form(), goal="旧草稿")
        # Capture the nested writer's exact bytes before returning control to record.
        saved = path.parent / "nested-save"
        command = ("from pathlib import Path; import sys; from relay.cli import main; "
                   "open('runs', 'ab').write(b'x'); "
                   "status = main(['save', '--next', '子目录另存']); "
                   "Path(sys.argv[2]).write_bytes(Path(sys.argv[1]).read_bytes()); "
                   "raise SystemExit(7 if status == 0 else 9)")
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONIOENCODING="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", "-m", "relay", "record", "--here", "--",
             sys.executable, "-B", "-c", command, str(path), str(saved)],
            cwd=folder, env=env, capture_output=True, text=True, encoding="utf-8", timeout=PROCESS_TIMEOUT)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout.count("交接已保存"), 1)
        self.assertNotIn("已记录退出码", result.stdout)
        self.assertEqual(len(result.stderr.splitlines()), 2, result.stderr)
        for detail in ("执行目录：'pkg'", "命令已执行", "退出码 7", "未记录结果", "执行期间交接记录"):
            self.assertEqual(result.stderr.count(detail), 1, result.stderr)
        self.assertNotIn("结果已记录", result.stderr)
        self.assertEqual((folder / "runs").read_bytes(), b"x")
        self.assertFalse((self.root / "runs").exists())
        winner = saved.read_bytes()
        self.assertEqual(path.read_bytes(), winner)
        self.assertEqual(json.loads(winner)["records"], history)
        status, page = self.post(draft)
        self.assertEqual(status, 409)
        self.assertEqual(self.form(page)["goal"], "旧草稿")
        self.assertIn("子目录另存", page)
        self.assertEqual(path.read_bytes(), winner)
        fresh = self.get_form()
        self.assertEqual(fresh["revision"], hashlib.sha256(winner).hexdigest())
        self.assertEqual((fresh["goal"], fresh["next"]), ("原任务", "子目录另存"))
        self.assertEqual(self.post(dict(fresh, goal="核对后更新"))[0], 303)
        data = json.loads(path.read_bytes())
        self.assertEqual((data["goal"], data["next_action"]), ("核对后更新", "子目录另存"))
        self.assertEqual(data["done_claims"], ["完成一项"])
        self.assertEqual(data["records"], history)
        self.assertEqual((folder / "runs").read_bytes(), b"x")

    def test_record_reports_replace_failure_without_repeating_command(self):
        self.relay("save", "--goal", "A", "--next", "继续")
        checkpoint = cli.path_for(self.root)
        original = checkpoint.read_bytes()
        args = cli.parser().parse_args(["record", "--", sys.executable, "-c", "open('runs', 'a').write('x')"])
        with patch.object(os, "replace", side_effect=OSError("disk full")) as replace:
            with self.assertRaisesRegex(cli.RelayError, "命令已执行.*未记录.*disk full"):
                cli.record(self.root, args)
        replace.assert_called_once()
        self.assertEqual((self.root / "runs").read_bytes(), b"x")
        self.assertEqual(checkpoint.read_bytes(), original)
        self.assertFalse(list(checkpoint.parent.glob(".relay-*.tmp")))

    def test_concurrent_tabs_and_servers_have_one_winner(self):
        for server in (self.server, self.start_server()):
            with self.subTest(port=server.server_port):
                first = dict(self.get_form(), goal="一", next="继续")
                second = dict(self.get_form(server), goal=f"二 {server.server_port}", next="继续")
                with self.pause_request(cli, "snapshot", lambda: self.post(first)) as saving:
                    self.assertEqual(self.post(second, server)[0], 303)
                status, page = saving.result()
                self.assertEqual(status, 409)
                self.assertEqual(self.form(page)["goal"], "一")
                self.assertEqual(self.get_form()["goal"], second["goal"])

    def test_slow_get_and_conflict_responses_do_not_block_saves(self):
        stale = dict(self.get_form(), goal="A", next="继续")
        self.assertEqual(self.post(stale)[0], 303)
        for code, request in ((200, lambda: self.request("GET", "/")), (409, lambda: self.post(stale))):
            for method, after in (("send_response", False), ("end_headers", True)):
                with self.subTest(status=code, method=method):
                    fresh = dict(self.get_form(), goal=f"{code} {method}")
                    with self.pause_request(ui.Handler, method, request, after=after) as slow:
                        self.assertEqual(self.post(fresh)[0], 303)
                    status, page = slow.result()
                    self.assertEqual(status, code)
                    self.assertEqual(self.post(self.form(page))[0], 409)

    def test_encoded_size_budget_excludes_only_one_revision(self):
        def sized(form, size):
            fields = dict(form, goal="中" * 3600 + "x" * 228, next="继续", done="")
            revision = fields.pop("revision")
            fields["done"] = "x" * (size - len(urlencode(fields)))
            self.assertEqual(len(urlencode(fields)), size)
            return dict(fields, revision=revision)

        empty = self.get_form()
        self.assertEqual(self.post(sized(empty, 32768))[0], 303)
        status, page = self.post(sized(empty, 32740))
        self.assertEqual(status, 409)
        self.assertEqual(self.post(self.form(page))[0], 303)
        status, page = self.post(sized(empty, 32768))
        self.assertEqual(status, 409)
        retry = self.form(page)
        status, page = self.post(dict(retry, next=" "))
        self.assertEqual(status, 400)
        self.assertIn("确认覆盖并保存", page)
        self.assertEqual(self.post(dict(self.form(page), next=retry["next"]))[0], 303)
        current = self.get_form()
        status, page = self.post(sized(current, 32769))
        self.assertEqual((status, page), (400, "Invalid request size"))
        oversized = sized(empty, 32769)
        status, page = self.post(oversized)
        self.assertEqual(status, 400)
        self.assertIn("超过 32768 字节", page)
        self.assertEqual(self.form(page), oversized)
        self.assertEqual(self.post(sized(self.form(page), 32768))[0], 409)
        self.assertEqual(self.get_form(), current)
        self.assertEqual(self.post(dict(sized(empty, 32768), extra="x"))[0], 400)
        duplicate = [*sized(empty, 32768).items(), ("revision", "missing")]
        self.assertEqual(self.post(duplicate)[0], 400)
        self.assertEqual(self.post(dict(empty, revision="a" * 65, goal="x", next="y"))[0], 400)
        inside = sized(current, 32723)
        self.assertEqual(len(urlencode(inside)), 32797)
        self.assertEqual(self.post(inside)[0], 303)
        self.assertEqual(self.post(sized(self.get_form(), 32768))[0], 303)

    def test_shows_recorded_failure_and_when_it_becomes_stale(self):
        self.relay("save", "--goal", "任务", "--next", "继续")
        self.relay("record", "--", sys.executable, "-B", "-c", "import sys; sys.exit(7)", expected=1)
        _, page = self.request("GET", "/")
        self.assertIn("退出码 7", page)
        self.assertIn("对应当前快照", page)
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        _, page = self.request("GET", "/")
        self.assertIn("可能过期，执行前后指纹一致，结束指纹与当前不匹配", page)

    def test_shows_recorded_failure_and_when_it_becomes_stale_in_process(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        result = record(self.root, argparse.Namespace(command=[sys.executable, "-c", "import sys; sys.exit(7)"]))
        self.assertEqual(result, 1)
        _, page = self.request("GET", "/")
        self.assertIn("退出码 7", page)
        self.assertIn("对应当前快照", page)
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        _, page = self.request("GET", "/")
        self.assertIn("可能过期，执行前后指纹一致，结束指纹与当前不匹配", page)

    def test_staging_empty_intent_to_add_changes_snapshot_and_command_badge(self):
        (self.root / "empty.txt").touch()
        subprocess.run(["git", "add", "-N", "--", "empty.txt"], cwd=self.root, check=True)
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        command = ["git", "diff", "--cached", "--quiet", "--", "empty.txt"]
        self.assertEqual(record(self.root, argparse.Namespace(command=command)), 0)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("快照一致", page)
        self.assertIn("对应当前快照", page)
        self.assertEqual(self.request("GET", "/"), (status, page))

        subprocess.run(["git", "add", "--", "empty.txt"], cwd=self.root, check=True)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("工作区已变化", page)
        self.assertIn("暂存区已变化", page)
        self.assertIn(" ".join(command), page)
        self.assertIn("退出码 0", page)
        self.assertIn("可能过期", page)
        self.assertNotIn("对应当前快照", page)

    def test_replaced_empty_tree_does_not_hide_staging_or_affect_user_command(self):
        empty = self.root / "empty"
        empty.write_bytes(b"nonempty\n")
        self.git("add", "--", "empty")
        tree = self.git("write-tree").strip().decode()
        baseline = self.git("hash-object", "-w", "-t", "tree", "--stdin", input=b"").strip().decode()
        self.git("reset", "-q", "--", "empty")
        empty.write_bytes(b"")
        self.git("replace", baseline, tree)
        self.git("add", "-N", "--", "empty")
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        check = ["git", "diff", "--cached", "--quiet", "--", "empty"]
        self.assertEqual(record(self.root, argparse.Namespace(command=check)), 0)
        for view in self.views():
            self.assertIn("对应当前快照", view)
        self.git("add", "--", "empty")
        for view in self.views():
            self.assertIn("暂存区已变化", view)
            self.assertIn("退出码 0", view)
            self.assertIn("可能过期", view)
            self.assertNotIn("对应当前快照", view)
        self.assertEqual(record(self.root, argparse.Namespace(command=check)), 1)
        self.assertEqual(self.git("rev-parse", "refs/replace/" + baseline).strip().decode(), tree)

        # Git can serve the empty tree from memory even when replaced.
        # Use the initial tree (only app.py) to test the user's command.
        original = self.git("rev-parse", "HEAD^{tree}").strip().decode()
        self.git("replace", original, tree)
        probe = ["git", "cat-file", "-e", original + ":empty"]
        self.assertEqual(subprocess.run(probe, cwd=self.root).returncode, 0)
        self.assertEqual(record(self.root, argparse.Namespace(command=probe)), 0)
        self.git("replace", "-d", original)
        self.assertEqual(subprocess.run(probe, cwd=self.root, capture_output=True).returncode, 128)
        codes = [r["exit_code"] for r in json.loads(path_for(self.root).read_bytes())["records"]]
        self.assertEqual(codes, [0, 1, 0])

    def write_fixture(self, data):
        path = path_for(self.root)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def legacy_checkpoint(self, command, code):
        # Reconstruct the pre-#5 stage-only format, without any new metadata.
        saved = snapshot(self.root)
        del saved["branch_ref"], saved["fingerprint"]
        self.assertEqual(set(saved), {"branch", "head", "index", "files"})
        saved["index"] = hashlib.sha256(self.git("ls-files", "--stage", "-z").rstrip(b"\0")).hexdigest()
        payload = json.dumps(saved, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
        saved["fingerprint"] = hashlib.sha256(payload).hexdigest()
        old = {"command": command, "exit_code": code, "fingerprint": saved["fingerprint"],
               "recorded_at": "2026-01-01", "changed_during_run": False}
        self.write_fixture({"schema_version": 1, "snapshot": saved, "records": [old], "goal": "任务", "next_action": "继续"})
        return old

    def test_clean_legacy_handoff_is_unknown_until_saved_and_recorded_again(self):
        command = [sys.executable, "-B", "-c", "open('.agent-relay/ran', 'w').close(); raise SystemExit(7)"]
        old = self.legacy_checkpoint(command, 7)
        for view in self.views():
            self.assertIn("旧格式无法确认", view)
            self.assertNotIn("暂存区已变化", view)
            self.assertNotIn("工作区已变化", view)
            self.assertNotIn("相对保存时：已变化", view)
            self.assertIn("退出码 7", view)
            self.assertNotIn("对应当前快照", view)
        self.assertFalse((self.root / ".agent-relay" / "ran").exists())

        body = urlencode(dict(self.get_form(), goal="任务", next="继续"))
        self.assertEqual(self.request("POST", "/save", body, {"Content-Type": "application/x-www-form-urlencoded"})[0], 303)
        for view in self.views():
            self.assertNotIn("无法确认", view)
            self.assertIn("可能过期", view)
            self.assertNotIn("对应当前快照", view)
        self.assertEqual(record(self.root, argparse.Namespace(command=command)), 1)
        for view in self.views():
            self.assertEqual(view.count("退出码 7"), 2)
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertIn("可能过期", view)
        records = json.loads(path_for(self.root).read_bytes())["records"]
        self.assertEqual(records[0], old)
        self.assertEqual(records[1]["exit_code"], 7)

    def test_legacy_empty_intent_is_ambiguous_but_other_staging_is_detectable(self):
        (self.root / "empty").touch()
        self.git("add", "-N", "--", "empty")
        command = ["git", "diff", "--cached", "--quiet", "--", "empty"]
        self.legacy_checkpoint(command, 0)
        self.git("add", "--", "empty")
        for view in self.views():
            self.assertIn("旧格式无法确认", view)
            self.assertNotIn("暂存区已变化", view)
            self.assertNotIn("对应当前快照", view)
            self.assertIn("退出码 0", view)
        self.assertEqual(record(self.root, argparse.Namespace(command=command)), 1)
        for view in self.views():
            self.assertIn("退出码 1", view)
            self.assertEqual(view.count("对应当前快照"), 1)
            self.assertIn("可能过期", view)
        self.git("update-index", "--chmod=+x", "--", "app.py")
        for view in self.views():
            self.assertIn("暂存区已变化", view)
            self.assertNotIn("对应当前快照", view)

    def test_missing_legacy_fields_do_not_imply_a_staging_change(self):
        self.write_fixture({"schema_version": 1, "snapshot": {}, "records": [{"exit_code": 7}]})
        for view in self.views():
            self.assertIn("无法确认", view)
            self.assertIn("退出码 7", view)
            self.assertNotIn("暂存区已变化", view)
            self.assertNotIn("对应当前快照", view)

    def test_worktree_alias_and_its_real_target_stay_stable_in_browser(self):
        with tempfile.TemporaryDirectory() as outside, ExitStack() as cleanup:
            alias = self.root / "local-temp"
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(outside, str(alias))
                cleanup.callback(alias.rmdir)
            else:
                alias.symlink_to(outside, target_is_directory=True)
                cleanup.callback(alias.unlink)
            for folder in (str(alias), outside):
                with self.subTest(folder=folder), patch.object(tempfile, "tempdir", folder):
                    save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
                    command = ["git", "diff", "--cached", "--quiet", "--", "empty"]
                    self.assertEqual(record(self.root, argparse.Namespace(command=command)), 0)
                    text, page = self.views()
                    self.assertIn("未发现变化", text)
                    self.assertIn("快照一致", page)
                    self.assertIn("对应当前快照", page)
                    self.assertNotIn("可能过期", page)
                    self.assertEqual(self.views(), (text, page))

    def test_snapshot_error_in_browser_preserves_handoff(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = path_for(self.root)
        before = path.read_bytes()
        git = cli.git

        def broken_index(root, *args, **kwargs):
            raw = git(root, *args, **kwargs)
            return raw.replace(b"flags:", b"unknown:") if "--debug" in args else raw

        body = urlencode(dict(self.get_form(), goal="新任务", next="继续"))
        with patch.object(cli, "git", broken_index):
            status, page = self.request("GET", "/")
            self.assertEqual(status, 500)
            self.assertIn("--debug", page)
            status, page = self.request("POST", "/save", body, {"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(status, 400)
            self.assertIn("--debug", page)
        self.assertEqual(path.read_bytes(), before)

    def test_damaged_records_are_isolated_in_text_and_http(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        valid = {"command": ["first", ""], "exit_code": 0, "recorded_at": "2026-01-01",
                 "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        damaged = [
            None,
            *[dict(valid, exit_code=code) for code in (False, 0.0, True, "0", None)],
            *[dict(valid, command=argv) for argv in ("abc", [], [""], ["abc", 1], ["a\0b"], None)],
            *[dict(valid, recorded_at=value) for value in ([], None, " ")],
            dict(valid, changed_during_run=0),
            {"exit_code": 7},
        ]
        data["records"] = [valid, *damaged, dict(valid, command=["last"], exit_code=7)]
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_bytes(), path.stat().st_mtime_ns

        launcher = Path(__file__).resolve().parents[1] / "run_relay.py"
        result = subprocess.run([sys.executable, "-X", "utf8", str(launcher), "resume"], cwd=self.root,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200, page)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

        for output in (result.stdout, page):
            for number in range(2, len(damaged) + 2):
                self.assertIn(f"第 {number} 条命令记录", output)
            self.assertIn("第 2 条命令记录无效", output)
            self.assertIn(f"第 {len(damaged) + 1} 条命令记录不完整（退出码 7）", output)
            self.assertEqual(output.count("对应当前快照"), 2)
            self.assertEqual(output.count("退出码 7"), 2)
        self.assertEqual(result.stdout.count("通过"), 1)
        self.assertIn("first '': 通过（退出码 0", result.stdout)
        self.assertIn("last: 失败（退出码 7", result.stdout)
        self.assertEqual(page.count('class="pill ok">退出码 0'), 1)
        self.assertLess(page.index(">last<"), page.index(">first "))

    def test_mixed_history_keeps_freshness_independent_of_exit_code_and_cwd(self):
        self.relay("save", "--goal", "任务", "--next", "继续")
        path = path_for(self.root)
        data = json.loads(path.read_bytes())
        command = [sys.executable, "-B", "-c", "open('ran', 'w').close()"]
        failed = {"command": [*command, "first<failed>"], "exit_code": 7,
                  "recorded_at": "开始", "fingerprint": data["snapshot"]["fingerprint"],
                  "changed_during_run": False}
        passed = dict(failed, command=[*command, "last<passed>"], exit_code=0, cwd="pkg&sub",
                      changed_during_run=True)
        data["records"] = [failed, None, dict(failed, changed_during_run=0), passed]
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_bytes(), path.stat().st_mtime_ns
        invalid = self.relay("resume", "--json", expected=2)
        self.assertEqual(invalid.stdout, "")
        self.assertIn("第 2 条命令记录无效", invalid.stderr)
        self.assertNotIn("Traceback", invalid.stderr)
        text, page = self.views()
        for view in (text, page):
            self.assertIn("第 2 条命令记录无效", view)
            self.assertIn("第 3 条命令记录的变化标记无效", view)
            self.assertEqual(view.count("对应当前快照，执行前后指纹一致，结束指纹与当前匹配"), 1)
            self.assertEqual(view.count("可能过期，执行前后指纹不同，结束指纹与当前匹配"), 1)
            self.assertIn("旧版固定在仓库根目录执行", view)
        self.assertIn("失败（退出码 7；对应当前快照", text)
        self.assertIn("通过（退出码 0；可能过期", text)
        self.assertIn("pkg&amp;sub", page)
        self.assertNotIn("last<passed>", page)
        self.assertLess(page.index("last&lt;passed&gt;"), page.index("第 3 条命令记录"))
        self.assertLess(page.index("第 3 条命令记录"), page.index("第 2 条命令记录"))
        self.assertLess(page.index("第 2 条命令记录"), page.index("first&lt;failed&gt;"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

        data["records"] = [failed, passed, dict(passed, cwd=None)]
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_bytes(), path.stat().st_mtime_ns
        old, here, explicit_null = json.loads(self.relay("resume", "--json").stdout)["records"]
        self.assertNotIn("cwd", old)
        self.assertEqual(here["cwd"], "pkg&sub")
        self.assertIsNone(explicit_null["cwd"])
        for entry, code, current in ((old, 7, True), (here, 0, False), (explicit_null, 0, False)):
            self.assertEqual(entry["exit_code"], code)
            self.assertIs(entry["fingerprint_matches"], True)
            self.assertIs(entry["current"], current)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertFalse((self.root / "ran").exists())

    def test_missing_root_subdirectory_and_null_cwd_stay_distinct_in_each_view(self):
        self.relay("save", "--goal", "核对目录", "--next", "继续")
        path = path_for(self.root)
        data = json.loads(path.read_bytes())
        marker = (self.root / "unexpected-command").resolve()
        command = [sys.executable, "-B", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                   str(marker)]
        fresh = "对应当前快照，执行前后指纹一致，结束指纹与当前匹配"
        stale = "可能过期，执行前后指纹不同，结束指纹与当前匹配"
        cases = [
            ("legacy", {}, ".（旧版固定在仓库根目录执行）", 7, False, fresh),
            ("root", {"cwd": "."}, ".（仓库根目录）", 0, True, stale),
            ("child", {"cwd": "pkg/a<&>"}, "'pkg/a<&>'", 3, False, fresh),
            ("null-cwd", {"cwd": None}, "未知（记录中的 cwd 为 null）", 9, True, stale),
        ]
        records = [{"command": [*command, label], **fields, "exit_code": code, "recorded_at": "time-" + label,
                    "changed_during_run": changed, "fingerprint": data["snapshot"]["fingerprint"]}
                   for label, fields, _, code, changed, _ in cases]

        def fixture(entries):
            path.write_bytes(json.dumps(dict(data, records=entries)).encode("ascii"))
            return path.read_bytes(), path.stat().st_mtime_ns

        def rows():
            text = self.relay("resume").stdout.split("命令记录（未重新执行）：\n", 1)[1].splitlines()
            status, page = self.request("GET", "/")
            self.assertEqual(status, 200)
            section = page.split("<h2>命令记录</h2>", 1)[1].split("</section>", 1)[0]
            web = section.split('<div class="row">')[1:]
            return text, web[::-1]

        before = fixture(records)
        exported = json.loads(self.relay("resume", "--json").stdout)["records"]
        text, web = rows()
        self.assertEqual((len(exported), len(text), len(web)), (4, 4, 4))
        for index, (label, fields, directory, code, changed, explanation) in enumerate(cases):
            rec = exported[index]
            self.assertEqual(rec["command"], records[index]["command"])
            self.assertEqual("cwd" in rec, "cwd" in fields)
            if "cwd" in fields:
                self.assertEqual(rec["cwd"], fields["cwd"])
            self.assertEqual(rec["exit_code"], code)
            self.assertIs(rec["current"], changed is False)
            self.assertIs(rec["fingerprint_matches"], True)
            self.assertIs(rec["changed_during_run"], changed)
            for name, line in (("text", text[index]), ("HTTP", web[index])):
                with self.subTest(label=label, view=name):
                    for part in (shlex.join(rec["command"]), f"退出码 {code}", explanation,
                                 "执行目录：" + directory, "time-" + label):
                        self.assertIn(escape(part) if name == "HTTP" else part, line)
                    self.assertEqual(line.count("执行目录："), 1)
                    if label != "legacy":
                        self.assertNotIn("旧版固定", line)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertFalse(marker.exists())

        before = fixture([records[0], dict(records[1], changed_during_run=0), None, records[-1]])
        invalid = self.relay("resume", "--json", expected=2)
        self.assertEqual(invalid.stdout, "")
        self.assertIn("第 2 条命令记录的变化标记无效", invalid.stderr)
        self.assertNotIn("Traceback", invalid.stderr)
        for lines in rows():
            self.assertEqual(len(lines), 4)
            self.assertIn("time-legacy", lines[0])
            self.assertIn("第 2 条命令记录的变化标记无效", lines[1])
            self.assertIn("第 3 条命令记录无效", lines[2])
            self.assertIn("time-null-cwd", lines[3])
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertFalse(marker.exists())

    def test_isolated_surrogates_do_not_hide_valid_history(self):
        save(self.root, argparse.Namespace(goal="任务", next_action="继续", done=[], blocker=[]))
        path = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(path.read_bytes())
        marker = self.root / "unexpected-rerun"
        command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"]
        first = {"command": [*command, 'first<ok>&"🚀'], "exit_code": 0, "recorded_at": "开始🌏",
                 "fingerprint": data["snapshot"]["fingerprint"], "changed_during_run": False}
        last = dict(first, command=[*command, "last"], exit_code=7, recorded_at='结束<ok>&"🌏')
        launcher = Path(__file__).resolve().parents[1] / "run_relay.py"
        env = dict(os.environ, PYTHONIOENCODING="utf-8:strict")

        def check_history(output, field):
            reason = "参数" if field == "command" else "时间"
            self.assertIn(f"第 2 条命令记录的{reason}无效", output)
            self.assertIn("第 4 条命令记录不完整（退出码 7）", output)
            self.assertEqual(output.count("对应当前快照"), 2)
            self.assertEqual(output.count("退出码 7"), 2)
            self.assertNotIn("malformed-field", output)
            self.assertNotIn("\ufffd", output)

        for field in ("command", "recorded_at"):
            for invalid in ("\ud800", "\udc80"):
                value = "malformed-field" + invalid
                if field == "command":
                    value = [*command, value]
                data["records"] = [first, {**first, field: value}, last, {"exit_code": 7}]
                # Encode the valid non-BMP characters as pairs alongside the lone surrogate.
                path.write_bytes(json.dumps(data, ensure_ascii=True).encode("ascii"))
                before = path.read_bytes(), path.stat().st_mtime_ns
                with self.subTest(field=field, invalid=ascii(invalid), view="text"):
                    result = subprocess.run([sys.executable, "-B", str(launcher), "resume"],
                                            cwd=self.root, env=env, capture_output=True)
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                    self.assertFalse(marker.exists())
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, b"")
                    text = result.stdout.decode("utf-8", "strict")
                    check_history(text, field)
                    self.assertEqual(text.count("通过（退出码 0"), 1)
                    self.assertIn('first<ok>&"🚀', text)
                    self.assertIn('结束<ok>&"🌏', text)
                    self.assertLess(text.index("first<ok>"), text.index("第 2 条命令记录"))
                    self.assertLess(text.index("第 2 条命令记录"), text.index("last: 失败"))
                with self.subTest(field=field, invalid=ascii(invalid), view="web"):
                    status, page = self.request("GET", "/")
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                    self.assertFalse(marker.exists())
                    self.assertEqual(status, 200, page)
                    check_history(page, field)
                    self.assertEqual(page.count('class="pill ok">退出码 0'), 1)
                    self.assertIn("first&lt;ok&gt;&amp;&quot;🚀", page)
                    self.assertIn("结束&lt;ok&gt;&amp;&quot;🌏", page)
                    self.assertNotIn("<ok>", page)
                    self.assertLess(page.index("last</div>"), page.index("第 2 条命令记录"))
                    self.assertLess(page.index("第 2 条命令记录"), page.index("first&lt;ok&gt;"))

    def test_record_directories_are_escaped_and_read_only(self):
        folder = self.root / "项目 🧪 A & B's"
        folder.mkdir()
        relay = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "run_relay.py")]
        subprocess.run([*relay, "save", "--goal", "任务", "--next", "继续"], cwd=folder, check=True, capture_output=True)
        for options in ([], ["--here"]):
            subprocess.run([*relay, "record", *options, "--", sys.executable, "-B", "-c",
                            "from pathlib import Path; Path('runs').open('a').write('x')"],
                           cwd=folder, check=True, capture_output=True)
        checkpoint = self.root / ".agent-relay" / "checkpoint.json"
        data = json.loads(checkpoint.read_bytes())
        legacy = data["records"][0].copy()
        del legacy["cwd"]
        labels = (".（仓库根目录）", ".（旧版固定在仓库根目录执行）")
        data["records"].extend([legacy, dict(legacy, cwd='<b>"test"</b>\nnext')])
        data["records"].extend(dict(legacy, cwd=label) for label in labels)
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
        before = checkpoint.read_bytes()
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200, page)
        self.assertIn("执行目录：&quot;项目 🧪 A &amp; B&#x27;s&quot;", page)
        for label in labels:
            self.assertIn(f"执行目录：{label}</div>", page)
            self.assertIn(f"执行目录：&#x27;{label}&#x27;</div>", page)
        self.assertIn(r"&lt;b&gt;&quot;test&quot;&lt;/b&gt;\nnext", page)
        self.assertNotIn('<b>"test"</b>', page)
        self.assertEqual(checkpoint.read_bytes(), before)
        for directory in (self.root, folder):
            self.assertEqual((directory / "runs").read_text(), "x")


if __name__ == "__main__":
    unittest.main()
