"""Read-only view of the most recently appended result per command and directory."""

import json
from pathlib import Path
import re

from .cli import RelayError, load, print_text, record_freshness, snapshot
from .interruptions import describe_interruption, valid_interruptions


def _text(value: object) -> bool:
    return isinstance(value, str) and not re.search(r"[\x00\ud800-\udfff]", value)


def _record_key(record: object, number: int) -> tuple[tuple[str, ...], str]:
    label = f"第 {number} 条命令记录"
    if not isinstance(record, dict):
        raise RelayError(f"{label}无效，应为对象。")
    command = record.get("command")
    if (not isinstance(command, list) or not command or not command[0]
            or not all(_text(arg) for arg in command)):
        raise RelayError(f"{label}的命令参数无效。")

    # Only '/' separates recorded components. A backslash or colon can be
    # literal POSIX data. Reject rooted and parent forms even with mixed slashes.
    cwd = record.get("cwd", ".")
    if (not _text(cwd) or cwd.startswith(("/", "\\")) or re.match(r"[A-Za-z]:[/\\]", cwd)
            or re.search(r"(?:^|[/\\])\.\.(?:[/\\]|\Z)", cwd)
            or (cwd != "." and any(part in ("", ".") for part in cwd.split("/")))):
        raise RelayError(f"{label}的执行目录 cwd 无效。")
    if type(record.get("exit_code")) is not int:
        raise RelayError(f"{label}的退出码无效。")
    changed = record.get("changed_during_run")
    if changed is not None and type(changed) is not bool:
        raise RelayError(f"{label}的执行期间变化标记无效。")
    if not valid_interruptions(record):
        raise RelayError(f"{label}的中断标记无效。")
    when = record.get("recorded_at")
    if not _text(when) or not when.strip() or not when.isprintable():
        raise RelayError(f"{label}的记录时间无效。")
    return tuple(command), cwd


def latest_checks(records: list, current: dict) -> list[dict]:
    # Validate in original order, including superseded records, before grouping.
    keys = [_record_key(record, number) for number, record in enumerate(records, start=1)]
    latest = {}
    for key, record in zip(reversed(keys), reversed(records)):
        latest.setdefault(key, record)

    # Only the last append for each exact argv and historical cwd is evaluated.
    result = []
    for (_, cwd), record in latest.items():
        facts = record_freshness(record, current)
        result.append({"command": record["command"], "cwd": cwd, "exit_code": record["exit_code"],
                       "recorded_at": record["recorded_at"], "changed_during_run": facts["changed_during_run"],
                       "current": facts["current"],
                       **({"interruptions": record["interruptions"]} if "interruptions" in record else {})})
    return result


def checks(root: Path, as_json: bool, *, required: list[str] | None = None, cwd: str = ".") -> int:
    data = load(root)
    latest = latest_checks(data["records"], snapshot(root))
    status = 0
    if required is not None:
        # Select only after validating the whole history and resolving the last append.
        latest = [row for row in latest if row["command"] == required and row["cwd"] == cwd]
        if not latest or latest[0]["exit_code"] != 0 or not latest[0]["current"]:
            status = 1
    if as_json:
        print(json.dumps({"schema_version": 1, "latest_checks": latest}, ensure_ascii=True, allow_nan=False))
        return status

    lines = ["最近检查（每组最后一条记录，未重新执行）："]
    if not latest:
        lines.append("- 未找到匹配的检查记录。" if required is not None else "- 未记录；测试状态未知")
    for entry in latest:
        freshness = "对应当前快照" if entry["current"] else "可能过期"
        if "interruptions" in entry:
            lines.append(f"- {entry['command']!r}（执行目录 {entry['cwd']!r}；{describe_interruption(entry)}；"
                         f"上次完整记录的退出码 {entry['exit_code']}；{entry['recorded_at']}）")
            continue
        lines.append(f"- {entry['command']!r}（执行目录 {entry['cwd']!r}；退出码 {entry['exit_code']}；"
                     f"{freshness}；{entry['recorded_at']}）")
    print_text("\n".join(lines))
    return status
