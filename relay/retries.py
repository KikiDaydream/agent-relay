"""Trace failures and their next recorded outcomes without executing commands."""

import json
from pathlib import Path

from .checks import record_keys
from .cli import RelayError, load, print_text, record_freshness, snapshot


def retry_history(records: list, current: dict) -> list[dict]:
    groups = {}
    for number, (key, record) in enumerate(zip(record_keys(records), records), start=1):
        if key not in groups:
            groups[key] = {"command": record["command"], "cwd": key[1], "status": "no_failure", "attempts": []}
        group = groups[key]
        attempts = group["attempts"]
        # Keep every failure and only its immediate successor in this group.
        # A success closes the sequence even when its freshness is unknown.
        previous = attempts[-1] if attempts and attempts[-1]["exit_code"] != 0 else None
        failed = record["exit_code"] != 0
        if not failed and previous is None:
            continue

        facts = record_freshness(record, current)
        retry_of = previous["number"] if previous and previous["current"] and facts["current"] else None
        attempts.append({"number": number, "exit_code": record["exit_code"], "recorded_at": record["recorded_at"],
                         "retry_of": retry_of, **facts})
        if failed:
            group["status"] = "unrecovered" if facts["current"] else "unconfirmed"
        else:
            group["status"] = "recovered" if retry_of is not None else "unconfirmed"
    return list(groups.values())


def retries(root: Path, as_json: bool) -> int:
    try:
        data = load(root)
    except RecursionError as exc:
        raise RelayError("交接记录嵌套过深，无法读取。") from exc
    if type(data["schema_version"]) is not int:
        raise RelayError("交接记录版本无效。")
    groups = retry_history(data["records"], snapshot(root))
    if as_json:
        print(json.dumps({"schema_version": 1, "checks": groups}, ensure_ascii=True, allow_nan=False))
        return 0

    labels = {"no_failure": "无失败记录", "unrecovered": "未恢复", "recovered": "已恢复", "unconfirmed": "无法确认"}
    lines = ["检查历史（按追加顺序，状态针对各组最后一次失败，未重新执行）："]
    if not groups:
        lines.append("- 未记录；测试状态未知")
    for group in groups:
        lines.append(f"- {group['command']!r}（执行目录 {group['cwd']!r}；{labels[group['status']]}）")
        for item in group["attempts"]:
            freshness = "对应当前快照" if item["current"] else "可能过期"
            retry = f"重试第 {item['retry_of']} 条，" if item["retry_of"] is not None else ""
            lines.append(f"  第 {item['number']} 条：{retry}退出码 {item['exit_code']}（{freshness}；{item['recorded_at']}）")
    print_text("\n".join(lines))
    return 0
