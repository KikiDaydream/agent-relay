"""A local-only, server-rendered view of one repository's handoff."""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import shlex
from urllib.parse import parse_qs, urlsplit
import webbrowser

from .ui_conflict import CONFLICT_SCRIPT
from .cli import (REVISION_PATTERN, RelayError, StaleCheckpoint, compare_snapshot, describe_record_freshness,
                  display_record_cwd, load_versioned, print_text, record_warning, save)

FORM_LIMIT = 32768
REVISION_PREFIX = "&revision="
REQUEST_LIMIT = FORM_LIMIT + len(REVISION_PREFIX) + 64
FIELDS = {"goal": "任务目标", "next": "下一步", "done": "已完成", "blocker": "阻碍"}
FORM_ERRORS = (RelayError, OSError, ValueError, KeyError, TypeError)

# Native form submission converts textarea line breaks to CRLF before encoding.
SIZE_CHECK = r"""
const form = document.querySelector("form");
const warning = document.getElementById("size-error");
form.addEventListener("submit", event => {
    const fields = new URLSearchParams();
    for (const [key, value] of new FormData(form)) {
        if (key !== "revision") fields.append(key, value.replace(/\r\n?|\n/g, "\r\n"));
    }
    const size = fields.toString().length;
    const limit = Number(form.dataset.limit);
    if (size > limit) {
        event.preventDefault();
        warning.textContent = "表单编码后为 " + size + " 字节，超过 " + limit + " 字节。请精简内容后再保存。";
        warning.hidden = false;
        warning.scrollIntoView({block: "nearest"});
    }
});
form.addEventListener("input", () => { warning.hidden = true; });
"""
SCRIPT_HASH = base64.b64encode(hashlib.sha256(SIZE_CHECK.encode()).digest()).decode()

CONFLICT_HASH = base64.b64encode(hashlib.sha256(CONFLICT_SCRIPT.encode()).digest()).decode()


def esc(value) -> str:
    return html.escape(str(value), quote=True)


STYLE = """
:root{color-scheme:light;--ink:#182534;--muted:#667587;--line:#e1e9ee;--bg:#f4f7f8;--teal:#0f776d;--warn:#a86712;--red:#ac453d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,'Microsoft YaHei',system-ui,sans-serif;line-height:1.55}
header{background:#142b35;color:#fff;padding:24px max(24px,calc((100vw - 1160px)/2));display:flex;align-items:center;justify-content:space-between;gap:20px}
.brand{font-weight:750;letter-spacing:.02em;font-size:18px}.brand span{color:#7ee1c9}.header-note{color:#afc6c8;font-size:13px}main{max-width:1160px;margin:auto;padding:38px 24px 72px}
.eyebrow{font-size:12px;letter-spacing:.12em;color:var(--teal);font-weight:750}h1{font-size:32px;letter-spacing:-.04em;margin:5px 0}h2{font-size:17px;margin:0}.subtitle{color:var(--muted);margin:0}
.intro{display:flex;align-items:end;justify-content:space-between;gap:20px;margin-bottom:26px}.pill{border-radius:20px;padding:5px 11px;font-size:12px;font-weight:700;display:inline-block;white-space:nowrap}
.ok{color:#0f776d;background:#e2f4ee}.warn{color:#91520b;background:#fff0d8}.bad{color:#a03430;background:#fce7e4}.neutral{color:#5c6d79;background:#edf2f4}
.grid{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,.85fr);gap:18px}.stack{display:grid;gap:18px;align-content:start}.card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:23px;box-shadow:0 4px 18px rgba(27,51,59,.035)}
.card-head{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:18px}.small{font-size:13px;color:var(--muted)}label{display:block;font-size:13px;font-weight:700;margin:16px 0 6px}
input,textarea{width:100%;font:inherit;color:var(--ink);border:1px solid #cbd9dd;border-radius:9px;padding:10px 12px;background:#fff}textarea{min-height:80px;resize:vertical}input:focus,textarea:focus{outline:2px solid #a3dfd2;border-color:var(--teal)}
button,.button{display:inline-block;border:0;border-radius:9px;background:var(--teal);color:white;padding:10px 16px;font:inherit;font-weight:700;cursor:pointer;text-decoration:none}.button.secondary{background:#e9f1f1;color:#285b58}
.actions{display:flex;align-items:center;gap:12px;margin-top:20px;flex-wrap:wrap}.rows{display:grid;gap:12px}.row{border-top:1px solid #edf1f2;padding-top:12px;overflow-wrap:anywhere}.row:first-child{border:0;padding:0}.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px;overflow-wrap:anywhere}
.label{font-size:12px;color:var(--muted);margin-bottom:3px}.value{font-weight:650}.empty{color:var(--muted);font-size:14px}.list{margin:0;padding-left:20px}.list li{margin:5px 0;overflow-wrap:anywhere}.notice{padding:12px 14px;background:#fff3e2;border:1px solid #f5deb9;border-radius:9px;color:#825313;margin-bottom:20px}.foot{margin-top:22px;color:var(--muted);font-size:12px}
.saved{white-space:pre-wrap;overflow-wrap:anywhere}
.field-choice{font-size:14px;margin-top:8px;color:#285b58}.field-choice button{padding:6px 10px;margin-right:10px}.field-choice span{display:inline-block}
@media(max-width:760px){.grid:has(#comparison)>.stack{display:contents}#comparison{grid-row:2}}
@media(max-width:760px){.grid{grid-template-columns:1fr}.intro{align-items:start;flex-direction:column}header{padding:19px 20px}.header-note{display:none}main{padding:27px 16px 50px}h1{font-size:27px}}
"""


def editor(token: str, revision: str, fields: dict, *, confirm: bool = False) -> str:
    def textarea(key):
        # HTML discards the first newline immediately after a textarea start tag.
        value = fields[key]
        return ("\n" if value.startswith(("\r", "\n")) else "") + esc(value)

    return f'''<form method="post" action="/save" autocomplete="off" data-limit="{FORM_LIMIT}"><input type="hidden" name="token" value="{esc(token)}"><input type="hidden" name="revision" value="{esc(revision)}"><label for="goal">任务目标</label><input id="goal" name="goal" required maxlength="4000" placeholder="例如：修复缓存读取失败" value="{esc(fields['goal'])}">
<label for="next">下一步</label><input id="next" name="next" required maxlength="4000" placeholder="例如：检查失败的测试" value="{esc(fields['next'])}">
<label for="done">已完成 <span class="small">每行一项</span></label><textarea id="done" name="done" maxlength="8000" placeholder="记录已完成的工作">{textarea('done')}</textarea>
<label for="blocker">阻碍 <span class="small">每行一项</span></label><textarea id="blocker" name="blocker" maxlength="8000" placeholder="记录未解决的问题">{textarea('blocker')}</textarea>
<div class="notice" id="size-error" role="alert" hidden></div>
<div class="actions"><button type="submit">{"确认覆盖并保存" if confirm else "保存交接"}</button><span class="small">保存当前工作区快照</span></div></form>
<script>{SIZE_CHECK}</script>'''


def saved_rows(saved: dict) -> str:
    # Keep the empty-state label out of the text copied into the draft.
    rows = "".join(
        f'<div class="row" data-field="{key}"><div class="label">{label}</div>'
        f'<div class="saved">{esc(saved[key])}</div>{"" if saved[key] else "（空）"}</div>'
        for key, label in FIELDS.items())
    return f'<div class="rows">{rows}</div>'


def render(root: Path, token: str | None, *, draft: dict | None = None, error: str = "") -> str:
    data, revision = load_versioned(root, required=False)
    current, changed, metadata, drift = compare_snapshot(root, data["snapshot"] if data else None)
    status = '<span class="pill neutral">尚未保存</span>' if not data else (
        '<span class="pill warn">无法确认快照</span>' if drift is None else
        '<span class="pill warn">工作区已变化</span>' if drift else '<span class="pill ok">快照一致</span>')
    old_records = data.get("records", []) if data else []
    history = []
    for offset, rec in enumerate(reversed(old_records)):
        if warning := record_warning(rec, len(old_records) - offset):
            history.append(f'<div class="row"><div class="notice">{esc(warning)}</div></div>')
            continue
        code = rec.get("exit_code", "未知")
        badge = '<span class="pill ok">退出码 0</span>' if code == 0 else f'<span class="pill bad">退出码 {esc(code)}</span>'
        freshness = describe_record_freshness(rec, current)
        history.append(
            f'<div class="row"><div class="card-head">{badge}<span class="small">{esc(freshness)}</span></div>'
            f'<div class="mono">{esc(shlex.join(rec.get("command", [])))}</div>'
            f'<div class="mono" style="white-space:pre-wrap">执行目录：{esc(display_record_cwd(rec))}</div>'
            f'<div class="small">{esc(rec.get("recorded_at", ""))}</div></div>')
    records_html = ''.join(history) or '<p class="empty">还没有命令记录。使用 relay record 执行并记录验证命令。</p>'
    files_html = ''.join(f'<li class="mono">{esc(name)}</li>' for name in changed)
    details = ''.join(f'<li>{esc(item)}</li>' for item in metadata) + files_html
    detail_html = f'<ul class="list">{details}</ul>' if details else '<p class="empty">' + ("保存后可在这里查看变化。" if not data else "没有发现文件、分支或暂存区变化。") + '</p>'
    saved = {"goal": (data or {}).get("goal", ""), "next": (data or {}).get("next_action", ""),
             "done": "\n".join((data or {}).get("done_claims", [])),
             "blocker": "\n".join((data or {}).get("blockers", []))}
    comparison = ""
    if draft is not None:
        stale = revision != draft["revision"]
        if error:
            # A failed save cannot authorize overwriting a newer checkpoint.
            revision = draft["revision"]
            if stale:
                error += "交接记录已有更新，更正后提交仍需重新核对。"
        else:
            error = "交接已被其他窗口或命令行修改。"
        if data or stale:
            error += "请对照已保存内容编辑草稿。确认保存将用草稿覆盖已保存的四项内容，保留命令记录。"
            comparison = f'<section class="card" id="comparison"><h2>已保存内容</h2>{saved_rows(saved)}</section>'
            if data:
                comparison += f'<script type="module">{CONFLICT_SCRIPT}</script>'
    if token is None:
        subtitle = "只读模式 · 查看任务、命令记录和工作区变化"
        handoff = saved_rows(saved) if data else '<p class="empty">尚无交接记录。</p>'
    else:
        subtitle = "保存当前任务，让下一位接手者知道从哪里继续。"
        handoff = editor(token, revision, draft if draft is not None else saved, confirm=bool(comparison))
    notice = f'<div class="notice" role="alert">{esc(error)}</div>' if error else ''
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agent Relay · 任务交接</title><style>{STYLE}</style></head>
<body><header><div class="brand"><span>◈</span> Agent Relay</div><div class="header-note">本地工作区 · 任务交接</div></header><main>
<div class="intro"><div><div class="eyebrow">WORKSPACE / HANDOFF</div><h1>把工作交接清楚</h1><p class="subtitle">{subtitle}</p></div>{status}</div>
{notice}<div class="grid"><div class="stack"><section class="card"><div class="card-head"><div><h2>{"你的草稿" if draft else "任务交接"}</h2><div class="small">以下内容由填写者提供，尚未独立验证</div></div><span class="pill neutral">自述</span></div>
{handoff}</section>
<section class="card"><div class="card-head"><div><h2>命令记录</h2><div class="small">实际执行时的退出码；不会自动重新运行</div></div><span class="pill neutral">{len(old_records)} 条</span></div><div class="rows">{records_html}</div></section></div>
<div class="stack">{comparison}<section class="card"><div class="card-head"><div><h2>工作区状态</h2><div class="small">与上次保存的快照比较</div></div>{status}</div><div class="rows"><div class="row"><div class="label">仓库</div><div class="value">{esc(root.name)}</div><div class="mono small">{esc(root)}</div></div><div class="row"><div class="label">当前分支 / 提交</div><div class="value">{esc(current['branch'])} <span class="mono">{esc(current['head'][:12])}</span></div></div><div class="row"><div class="label">保存时间</div><div class="value">{esc(data.get('saved_at', '尚未保存') if data else '尚未保存')}</div></div></div></section>
<section class="card"><div class="card-head"><div><h2>变化明细</h2><div class="small">忽略文件和子模块内部未纳入比较</div></div></div>{detail_html}<div class="actions"><a class="button secondary" href="/">刷新状态</a></div></section>
<section class="card"><h2>怎样记录验证？</h2><p class="small">在目标仓库的终端执行命令，结果会出现在这里。网页不会执行命令。</p><div class="mono">relay record -- python -m unittest</div></section></div></div>
<div class="foot">仅在本机运行 · 不上传记录 · Git 观察不等于任务已完成</div></main></body></html>'''


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, root: Path, port: int = 0, *, read_only: bool = False):
        self.root = root
        self.read_only = read_only
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", port), Handler)


class Handler(BaseHTTPRequestHandler):
    server: RelayServer

    def log_message(self, format, *args):
        return

    def valid_host(self):
        return self.headers.get("Host", "") == f"127.0.0.1:{self.server.server_port}"

    def respond(self, body: str, status: int = 200):
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'sha256-{SCRIPT_HASH}' 'sha256-{CONFLICT_HASH}'; "
                         "style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if not self.valid_host():
            return self.respond("Invalid host", 403)
        if urlsplit(self.path).path != "/":
            return self.respond("Not found", 404)
        try:
            page = render(self.server.root, None if self.server.read_only else self.server.token)
        except FORM_ERRORS as exc:
            return self.respond(f"<p>无法读取交接：{esc(exc)}</p>", 500)
        self.respond(page)

    def do_POST(self):
        origin = self.headers.get("Origin")
        expected = f"http://127.0.0.1:{self.server.server_port}"
        if not self.valid_host() or (origin and origin != expected):
            return self.respond("Forbidden", 403)
        if self.path != "/save" or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self.respond("Not found", 404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= REQUEST_LIMIT:
                return self.respond("Invalid request size", 400)
            body = self.rfile.read(length)
            if len(body) != length:
                return self.respond("Incomplete request", 400)
            # Consume the bounded body first so closing the socket doesn't reset the response on Windows.
            if self.server.read_only:
                return self.respond("只读模式下无法保存。", 403)
            page, status = self.save_form(body)
        except FORM_ERRORS as exc:
            return self.respond(f"<p>保存失败：{esc(exc)}</p>", 400)
        if status != 303:
            return self.respond(page, status)
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def save_form(self, body: bytes) -> tuple[str, int]:
        data = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=6)
        token = data.get("token", [""])[0]
        if not secrets.compare_digest(token, self.server.token):
            return "Forbidden", 403
        if data.keys() - {"token", "revision", *FIELDS} or any(len(values) != 1 for values in data.values()):
            return "Invalid form fields", 400
        revision = data.get("revision", [""])[0]
        if not REVISION_PATTERN.fullmatch(revision):
            return "Invalid revision", 400
        draft = {key: data.get(key, [""])[0] for key in FIELDS}
        draft["revision"] = revision
        goal, next_action = draft["goal"].strip(), draft["next"].strip()
        error = ""
        # Only the canonical ASCII revision field is exempt from the original wire budget.
        if len(body) - len(REVISION_PREFIX + revision) > FORM_LIMIT:
            error = f"表单编码后超过 {FORM_LIMIT} 字节，请精简内容后再保存。"
        elif not goal or not next_action:
            error = "请填写任务目标和下一步。"
        elif len(goal) > 4000 or len(next_action) > 4000 or any(len(draft[k]) > 8000 for k in ("done", "blocker")):
            error = "任务目标和下一步各限 4000 字，已完成和阻碍各限 8000 字。"
        if error:
            return self.draft_response(draft, error)

        def lines(key):
            return [line.strip() for line in draft[key].splitlines() if line.strip()]

        args = argparse.Namespace(goal=goal, next_action=next_action, done=lines("done"), blocker=lines("blocker"))
        try:
            save(self.server.root, args, expected_revision=revision)
        except StaleCheckpoint:
            return self.draft_response(draft)
        except FORM_ERRORS as exc:
            return self.draft_response(draft, f"保存失败：{exc}。")
        return "", 303

    def draft_response(self, draft: dict, error: str = "") -> tuple[str, int]:
        token = self.server.token
        try:
            return render(self.server.root, token, draft=draft, error=error), 400 if error else 409
        except FORM_ERRORS as exc:
            # The same read or snapshot failure may also prevent rendering the dashboard.
            message = f"{error}暂时无法核对交接记录：{exc}。请保留草稿，恢复后重试。"
            page = (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>交接草稿</title><style>{STYLE}</style>'
                    f'<main><div class="notice" role="alert">{esc(message)}</div><h2>你的草稿</h2>'
                    f'{editor(token, draft["revision"], draft)}</main></html>')
            return page, 400


def serve(root: Path, port: int = 0, open_browser: bool = True, *, read_only: bool = False) -> int:
    if not 0 <= port <= 65535:
        raise RelayError("端口必须在 0 到 65535 之间。")
    server = RelayServer(root, port, read_only=read_only)
    url = f"http://127.0.0.1:{server.server_port}/"
    print_text(f"Agent Relay 已启动：{url}（按 Ctrl+C 停止）", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print_text("\nAgent Relay 已停止。")
    finally:
        server.server_close()
    return 0
