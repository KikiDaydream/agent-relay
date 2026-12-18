"""A local-only, server-rendered view of one repository's handoff."""

from __future__ import annotations

import argparse
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import shlex
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser

from .cli import RelayError, load, save, snapshot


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
@media(max-width:760px){.grid{grid-template-columns:1fr}.intro{align-items:start;flex-direction:column}header{padding:19px 20px}.header-note{display:none}main{padding:27px 16px 50px}h1{font-size:27px}}
"""


def revision(root: Path) -> str:
    path = root / ".agent-relay" / "checkpoint.json"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "missing"


def render(root: Path, token: str, message: str = "", draft: dict | None = None) -> str:
    data = load(root, required=False)
    current = snapshot(root)
    old = data["snapshot"] if data else None
    changed = sorted(n for n in set((old or {}).get("files", {})) | set(current["files"])
                     if (old or {}).get("files", {}).get(n) != current["files"].get(n)) if old else []
    drift = bool(old and old.get("fingerprint") != current["fingerprint"])
    status = '<span class="pill neutral">尚未保存</span>' if not data else (
        '<span class="pill warn">工作区已变化</span>' if drift else '<span class="pill ok">快照一致</span>')
    old_records = data.get("records", []) if data else []
    history = []
    for rec in reversed(old_records):
        code = rec.get("exit_code")
        fresh = rec.get("fingerprint") == current["fingerprint"] and not rec.get("changed_during_run")
        badge = '<span class="pill ok">退出码 0</span>' if code == 0 else f'<span class="pill bad">退出码 {esc(code)}</span>'
        freshness = '对应当前快照' if fresh else '可能过期或执行期间文件变化'
        history.append(f'<div class="row"><div class="card-head">{badge}<span class="small">{esc(freshness)}</span></div><div class="mono">{esc(shlex.join(rec.get("command", [])))}</div><div class="small">{esc(rec.get("recorded_at", ""))}</div></div>')
    records_html = ''.join(history) or '<p class="empty">还没有命令记录。使用 relay record 执行并记录验证命令。</p>'
    files_html = ''.join(f'<li class="mono">{esc(name)}</li>' for name in changed)
    metadata = []
    if old:
        if old.get("head") != current["head"]: metadata.append("提交已变化")
        if old.get("branch") != current["branch"]: metadata.append("分支已变化")
        if old.get("index") != current["index"]: metadata.append("暂存区已变化")
    details = ''.join(f'<li>{esc(item)}</li>' for item in metadata) + files_html
    detail_html = f'<ul class="list">{details}</ul>' if details else '<p class="empty">' + ("保存后可在这里查看变化。" if not data else "没有发现文件、分支或暂存区变化。") + '</p>'
    claims = draft['done'] if draft is not None else ('\n'.join(data.get('done_claims', [])) if data else '')
    blockers = draft['blocker'] if draft is not None else ('\n'.join(data.get('blockers', [])) if data else '')
    goal = draft['goal'] if draft is not None else (data.get('goal', '') if data else '')
    next_action = draft['next'] if draft is not None else (data.get('next_action', '') if data else '')
    notice = f'<div class="notice" role="alert">{esc(message)}</div>' if message else ''
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agent Relay · 任务交接</title><style>{STYLE}</style></head>
<body><header><div class="brand"><span>◈</span> Agent Relay</div><div class="header-note">本地工作区 · 任务交接</div></header><main>
<div class="intro"><div><div class="eyebrow">WORKSPACE / HANDOFF</div><h1>把工作交接清楚</h1><p class="subtitle">保存当前任务，让下一位接手者知道从哪里继续。</p></div>{status}</div>
{notice}<div class="grid"><div class="stack"><section class="card"><div class="card-head"><div><h2>任务交接</h2><div class="small">以下内容由填写者提供，尚未独立验证</div></div><span class="pill neutral">自述</span></div>
<form method="post" action="/save"><input type="hidden" name="token" value="{esc(token)}"><input type="hidden" name="revision" value="{esc(revision(root))}"><label for="goal">任务目标</label><input id="goal" name="goal" required maxlength="4000" placeholder="例如：修复缓存读取失败" value="{esc(goal)}">
<label for="next">下一步</label><input id="next" name="next" required maxlength="4000" placeholder="例如：检查失败的测试" value="{esc(next_action)}">
<label for="done">已完成 <span class="small">每行一项</span></label><textarea id="done" name="done" maxlength="8000" placeholder="记录已完成的工作">{esc(claims)}</textarea>
<label for="blocker">阻碍 <span class="small">每行一项</span></label><textarea id="blocker" name="blocker" maxlength="8000" placeholder="记录未解决的问题">{esc(blockers)}</textarea>
<div class="actions"><button type="submit">保存交接</button><span class="small">保存当前工作区快照</span></div></form></section>
<section class="card"><div class="card-head"><div><h2>命令记录</h2><div class="small">实际执行时的退出码；不会自动重新运行</div></div><span class="pill neutral">{len(old_records)} 条</span></div><div class="rows">{records_html}</div></section></div>
<div class="stack"><section class="card"><div class="card-head"><div><h2>工作区状态</h2><div class="small">与上次保存的快照比较</div></div>{status}</div><div class="rows"><div class="row"><div class="label">仓库</div><div class="value">{esc(root.name)}</div><div class="mono small">{esc(root)}</div></div><div class="row"><div class="label">当前分支 / 提交</div><div class="value">{esc(current['branch'])} <span class="mono">{esc(current['head'][:12])}</span></div></div><div class="row"><div class="label">保存时间</div><div class="value">{esc(data.get('saved_at', '尚未保存') if data else '尚未保存')}</div></div></div></section>
<section class="card"><div class="card-head"><div><h2>变化明细</h2><div class="small">忽略文件和子模块内部未纳入比较</div></div></div>{detail_html}<div class="actions"><a class="button secondary" href="/">刷新状态</a></div></section>
<section class="card"><h2>怎样记录验证？</h2><p class="small">在目标仓库的终端执行命令，结果会出现在这里。网页不会执行命令。</p><div class="mono">relay record -- python -m unittest</div></section></div></div>
<div class="foot">仅在本机运行 · 不上传记录 · Git 观察不等于任务已完成</div></main></body></html>'''


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, root: Path, port: int = 0):
        self.root = root
        self.token = secrets.token_urlsafe(32)
        self.save_lock = threading.RLock()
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
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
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
            with self.server.save_lock:
                self.respond(render(self.server.root, self.server.token))
        except (RelayError, OSError, ValueError, KeyError, TypeError) as exc:
            self.respond(f"<p>无法读取交接：{esc(exc)}</p>", 500)

    def do_POST(self):
        origin = self.headers.get("Origin")
        expected = f"http://127.0.0.1:{self.server.server_port}"
        if not self.valid_host() or (origin and origin != expected):
            return self.respond("Forbidden", 403)
        if self.path != "/save" or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self.respond("Not found", 404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 32768:
                return self.respond("Invalid request size", 400)
            data = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True, max_num_fields=8)
            token = data.get("token", [""])[0]
            if not secrets.compare_digest(token, self.server.token):
                return self.respond("Forbidden", 403)
            goal, next_action = data.get("goal", [""])[0].strip(), data.get("next", [""])[0].strip()
            if not goal or not next_action:
                return self.respond(render(self.server.root, self.server.token, "请填写任务目标和下一步。"), 400)
            if len(goal) > 4000 or len(next_action) > 4000 or any(len(data.get(k, [""])[0]) > 8000 for k in ("done", "blocker")):
                return self.respond("Input too long", 400)
            lines = lambda key: [line.strip() for line in data.get(key, [""])[0].splitlines() if line.strip()]
            draft = {key: data.get(key, [""])[0] for key in ("goal", "next", "done", "blocker")}
            with self.server.save_lock:
                if data.get("revision", [""])[0] != revision(self.server.root):
                    return self.respond(render(self.server.root, self.server.token, "交接已被其他窗口修改。已保留你的输入；请核对后再次保存。", draft), 409)
                save(self.server.root, argparse.Namespace(goal=goal, next_action=next_action, done=lines("done"), blocker=lines("blocker")))
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (RelayError, OSError, ValueError, UnicodeError, KeyError, TypeError) as exc:
            self.respond(f"<p>保存失败：{esc(exc)}</p>", 400)


def serve(root: Path, port: int = 0, open_browser: bool = True) -> int:
    if not 0 <= port <= 65535:
        raise RelayError("端口必须在 0 到 65535 之间。")
    server = RelayServer(root, port)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Agent Relay 已启动：{url}（按 Ctrl+C 停止）", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAgent Relay 已停止。")
    finally:
        server.server_close()
    return 0
