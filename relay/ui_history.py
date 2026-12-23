"""In-page lookup over the web view's newest-first command history."""

import base64
import hashlib
import html

from .checks import _record_key
from .cli import RelayError


def search_attributes(record: dict, number: int, commands: dict) -> str:
    # The web view also displays unknown directories and legacy warnings.
    # Only index rows that could individually participate in relay checks.
    try:
        argv, cwd = _record_key(record, number)
    except RelayError:
        return ""
    # Match the original argument boundaries, independent of HTML whitespace.
    key = commands.setdefault(argv, number)
    directory = "." if cwd == "." else html.escape(repr(cwd))
    failed = " data-failed" if record["exit_code"] != 0 else ""
    return f' data-command="{key}" data-directory="{directory}"{failed}'


STYLE = """
#history-filters{background:var(--bg);padding:14px;border-radius:10px;margin-bottom:16px}
#history-filters label{margin:0;min-width:0}
#history-filters input,#history-filters select{display:block;width:100%;margin-top:5px;font-size:14px;font-weight:400}
#history-filters select{padding:9px;border:1px solid #cbd9dd;border-radius:9px;background:white;color:inherit}
#history-filters .actions{margin:12px 0 8px;font-size:14px}
#history-filters button:disabled{background:#dfe7eb;color:#516375;cursor:default}
.history-choices{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:10px;margin-top:10px}
#history-rows .mono{white-space:pre-wrap}
#history-rows .row[tabindex]{outline:2px solid var(--red);outline-offset:5px;scroll-margin-top:16px}
#history-return:not([hidden]){display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;color:var(--red);font-weight:700;font-size:14px}
#history-return button{padding:6px 10px}
@media(max-width:520px){.history-choices{grid-template-columns:minmax(0,1fr)}}
"""

CONTROLS = """
<div id="history-filters" role="search" aria-label="查找命令记录" hidden>
<label id="history-query">命令关键词</label>
<div class="history-choices">
<label>完整命令<select id="history-command" autocomplete="off"></select></label>
<label>执行目录<select id="history-directory" autocomplete="off"><option value="">全部目录</option></select></label>
</div>
<div class="actions">
<button type="button" id="history-jump">定位最近一次失败</button>
<button type="button" class="button secondary" id="history-clear">清除筛选</button>
</div>
<div id="history-status" class="small" role="status"></div>
</div>
<div id="history-return" hidden><span></span><button type="button" class="button secondary">返回筛选</button></div>
"""

SCRIPT = r"""
const filters = document.getElementById("history-filters");
const query = document.createElement("input");
query.type = "search";
query.placeholder = "输入部分命令或参数，按 Enter 定位";
query.autocomplete = "off";
query.spellcheck = false;
document.getElementById("history-query").append(query);
const command = document.getElementById("history-command");
const directory = document.getElementById("history-directory");
const jump = document.getElementById("history-jump");
const status = document.getElementById("history-status");
const marker = document.getElementById("history-return");
marker.remove();

// Native options collapse whitespace even when it distinguishes two arguments.
function choice(text, value) {
    if (/[\t\n\r\f]|  /.test(text)) {
        text = JSON.stringify(text).replace(/  +/g, spaces => "\\u0020".repeat(spaces.length));
    }
    return new Option(text, value);
}

const commands = new Map();
const directories = new Set();
const rows = Array.from(document.querySelectorAll("#history-rows > .row"), (row, index) => {
    const item = row.querySelector("[data-command]");
    if (!item) return {row};
    const {command, directory} = item.dataset;
    commands.set(command, item.textContent);
    directories.add(directory);
    return {row, index, command, directory, failed: item.hasAttribute("data-failed")};
});
for (const cwd of directories) directory.add(choice(cwd, cwd));
const skipped = rows.filter(entry => !entry.command).length;
let latest;

function filter() {
    if (marker.parentElement) {
        marker.parentElement.removeAttribute("tabindex");
        marker.remove();
    }
    latest = null;
    let matches = 0, failures = 0;
    const keyword = query.value, selected = command.value, cwd = directory.value;
    const active = keyword || selected || cwd;
    for (const entry of rows) {
        const match = entry.command && (!selected || selected === entry.command)
            && (!cwd || cwd === entry.directory) && commands.get(entry.command).includes(keyword);
        entry.row.hidden = !!active && !match;
        if (!match) continue;
        matches++;
        if (entry.failed) {
            failures++;
            if (!latest) latest = entry;
        }
    }
    jump.disabled = !latest;
    const result = !matches ? "没有匹配的有效记录。" :
        "匹配 " + matches + " 条，" + (failures ? "失败 " + failures + " 条。" : "没有失败记录。");
    status.textContent = result + (skipped ? "另有 " + skipped + " 条记录无法核对，未参与筛选。" : "");
}

function search() {
    // Typing a keyword must never silently broaden an exact selection.
    const selected = command.value;
    const options = document.createDocumentFragment();
    options.append(new Option("全部命令", ""));
    for (const [key, text] of commands) {
        if (key === selected || text.includes(query.value)) options.append(choice(text, key));
    }
    command.replaceChildren(options);
    command.value = selected;
    filter();
}

function locate() {
    if (!latest) return;
    const number = rows.length - latest.index;
    marker.querySelector("span").textContent = "最近一次失败 · 第 " + number + " 条";
    latest.row.prepend(marker);
    marker.hidden = false;
    latest.row.tabIndex = -1;
    latest.row.focus({preventScroll: true});
    latest.row.scrollIntoView({block: "start"});
}

query.addEventListener("input", search);
query.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        locate();
    }
});
command.addEventListener("change", search);
directory.addEventListener("change", filter);
jump.addEventListener("click", locate);
marker.querySelector("button").addEventListener("click", () => query.focus());
document.getElementById("history-clear").addEventListener("click", () => {
    query.value = command.value = directory.value = "";
    search();
    query.focus();
});
search();
filters.hidden = false;
"""

SCRIPT_HASH = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
