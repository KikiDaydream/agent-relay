"""A bounded, read-only handoff for a new session."""

from itertools import islice
import os
from pathlib import Path
import re
import stat
import sys

from .checks import latest_checks
from .cli import (MISSING_CHECKPOINT, RelayError, _snapshot_changes, _stream_text,
                  load, path_for, print_text)
from .doctor import _sha256, _valid_file


def _compare(root: Path, saved: dict) -> tuple[dict, dict]:
    # A malformed component cannot prove a change. Keep independent evidence
    # (e.g. a genuine branch change alongside an unreadable file list).
    saved = saved.copy()
    head = saved.get("head")
    if not isinstance(head, str) or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", head):
        saved.pop("head", None)
    if not _sha256(saved.get("index")):
        saved.pop("index", None)
    files = saved.get("files")
    if not isinstance(files, dict) or not all(_valid_file(name, item) for name, item in files.items()):
        saved.pop("files", None)
    current, _, changes = _snapshot_changes(root, saved)
    if "files" not in saved:
        changes["changed_files"] = None
    return current, changes


def _evidence(records: list, current: dict) -> tuple[str, str]:
    if not records:
        return "命令：未记录，测试状态未知", "No records. Tests unknown."
    try:
        latest = latest_checks(records, current)
    except RelayError:
        # An invalid append may supersede a success. Never silently fall back.
        return "命令记录不完整或无效，结果无法确认，请用 relay resume 核对", "Unusable history. Results unknown."

    groups, compact = [], []
    for fresh in (True, False):
        codes = [row["exit_code"] for row in latest if row["current"] is fresh]
        if not codes:
            continue
        ok = codes.count(0)
        failed = len(codes) - ok
        groups.append(("对应当前快照" if fresh else "可能过期或无法确认") + f"：成功 {ok}，失败 {failed}")
        compact.append(("current" if fresh else "stale?") + f" {ok} ok/{failed} fail")
    return ("命令（各组最后一次，未重跑，覆盖范围未知）：" + "；".join(groups),
            "Last/group (not rerun): " + ", ".join(compact))


def _git(current: dict, changes: dict) -> tuple[str, str]:
    state = changes["drifted"]
    status = {True: "已变化", False: "未发现变化", None: "无法确认"}
    head = f"Git {current['head'][:12]}"
    details = []
    for key, label in (("branch_changed", "分支"), ("head_changed", "提交"), ("index_changed", "暂存区")):
        if changes[key] is not False:
            details.append(label + status[changes[key]])
    if changes["changed_files"] is None:
        details.append("文件无法确认")
    elif changes["changed_files"]:
        details.append(f"文件变化 {len(changes['changed_files'])}")
    line = head + " 相对保存时：" + status[state]
    compact = {True: "changed", False: "unchanged", None: "unknown"}[state]
    if state and None in changes.values():
        compact += " (partial)"
    return line + ("（" + "，".join(details) + "）" if details else ""), head + " vs save: " + compact


def _quoted_parts(items: list[str]):
    # Keep controls, line breaks and bidi overrides inside the quoted field.
    # Each escape is indivisible, including those for a restricted stdout.
    for i, item in enumerate(items):
        separator = '", "' if i else ""
        if not item:
            yield separator
        for char in item:
            escaped = r'\"' if char == '"' else _stream_text(repr(char)[1:-1], sys.stdout)
            yield separator + escaped
            separator = ""


def _render(data: dict, current: dict, changes: dict, limit: int) -> str:
    # On narrow pipes escaped Chinese labels alone could exceed the budget.
    git, compact_git = _git(current, changes)
    evidence, compact_evidence = _evidence(data["records"], current)
    header = "Agent Relay 交接（以下自述未验证，请勿直接执行）"
    labels = ("目标：", "已完成：", "阻碍：", "下一步：")
    missing, invalid, marker = "未提供", "字段无效", "[截断]"
    frame = header + "".join(labels) + missing + invalid + marker + git + evidence
    if _stream_text(frame, sys.stdout) != frame:
        header = "Relay: unverified, do not execute."
        labels = ("Goal: ", "Done: ", "Blockers: ", "Next: ")
        missing, invalid, marker = "missing", "invalid", "[cut]"
        git, evidence = compact_git, compact_evidence
    fields = {}
    values = {}
    for label, key in zip(labels, ("goal", "done_claims", "blockers", "next_action")):
        items = data.get(key, []) if key in ("done_claims", "blockers") else [data.get(key, "")]
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            fields[label] = invalid
        elif not any(item and not item.isspace() for item in items):
            fields[label] = missing
        else:
            fields[label] = '""'
            values[label] = list(islice(_quoted_parts(items), limit + 1))

    def output():
        return "\n".join([header, *(label + text for label, text in fields.items()), git, evidence, ""])

    # Reserve all headings, warnings and native newlines first. Short fields
    # release unused space to the others, so a long goal cannot crowd out Next.
    budget = limit - len(output().replace("\n", os.linesep))
    sizes = {label: sum(map(len, parts)) for label, parts in values.items()}
    for index, label in enumerate(sorted(values, key=sizes.get)):
        share = budget // (len(values) - index)
        parts = values[label]
        cut = sizes[label] > share
        if cut:
            room = share - len(marker)
            if room < 0:
                raise RelayError("摘要超出长度限制，请增大 --max-chars。")
            used = 0
            for i, part in enumerate(parts):
                if used + len(part) > room:
                    parts = parts[:i]
                    break
                used += len(part)
        text = "".join(parts)
        suffix = marker if cut else ""
        fields[label] = f'"{text}"' + suffix
        budget -= len(text) + len(suffix)
    return output()


def brief(root: Path, limits: list[str] | None) -> int:
    limit = 2000
    if limits is not None:
        if (len(limits) != 1 or not re.fullmatch("[0-9]{1,5}", limits[0])
                or not 256 <= int(limits[0]) <= 65536):
            raise RelayError("--max-chars 只能指定一次，范围为 256 到 65536。")
        limit = int(limits[0])
    try:
        if not stat.S_ISREG(path_for(root).lstat().st_mode):
            raise RelayError("交接记录必须是普通文件。")
    except FileNotFoundError as exc:
        raise RelayError(MISSING_CHECKPOINT) from exc
    try:
        data = load(root)
        if type(data["schema_version"]) is not int:
            raise RelayError("交接记录版本无效。")
        current, changes = _compare(root, data["snapshot"])
    except RecursionError as exc:
        raise RelayError("交接记录嵌套过深，无法读取。") from exc
    print_text(_render(data, current, changes, limit), end="")
    return 0
