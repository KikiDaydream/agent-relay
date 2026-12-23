"""Compare an explicit checklist with one snapshot and one read of the command history."""

import json
from pathlib import Path

from .checks import check_key, latest_checks
from .cli import RelayError, load, print_text, snapshot


def _unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise RelayError("清单中的 JSON 对象含有重复字段。")
    return fields


def _read_manifest(path: Path) -> list[tuple[tuple[str, ...], str]]:
    try:
        if not path.is_file():
            raise RelayError(f"检查清单不存在或不是普通文件：{str(path)!r}")
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_fields)
    except (OSError, ValueError, RecursionError) as exc:
        raise RelayError(f"无法读取检查清单 {str(path)!r}：{exc}") from exc
    if (not isinstance(data, dict) or data.keys() != {"schema_version", "checks"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1
            or not isinstance(data["checks"], list) or not data["checks"]):
        raise RelayError("检查清单必须仅包含整数 schema_version 1 和非空数组 checks。")

    required = {}
    for number, item in enumerate(data["checks"], start=1):
        label = f"清单第 {number} 项"
        if not isinstance(item, dict) or item.keys() != {"command", "cwd"}:
            raise RelayError(f"{label}必须且只能包含 command 和 cwd。")
        key = check_key(item["command"], item["cwd"], label)
        if key in required:
            raise RelayError(f"{label}与第 {required[key]} 项重复。")
        required[key] = number
    return list(required)


def _results(root: Path, manifest: Path) -> list[dict]:
    required = _read_manifest(manifest)
    try:
        data = load(root)
    except RecursionError as exc:
        raise RelayError("交接记录嵌套过深，无法读取。") from exc
    if type(data["schema_version"]) is not int:
        raise RelayError("交接记录版本无效。")

    latest = latest_checks(data["records"], snapshot(root))
    by_key = {(tuple(row["command"]), row["cwd"]): row for row in latest}
    results = []
    for command, cwd in required:
        entry = by_key.get((command, cwd))
        if entry is None:
            results.append({"command": list(command), "cwd": cwd, "status": "missing",
                            "exit_code": None, "current": None, "recorded_at": None, "changed_during_run": None})
            continue
        if entry["exit_code"] != 0:
            status = "failed"
        else:
            status = "passed" if entry["current"] else "stale"
        results.append({**entry, "status": status})
    return results


def verify(root: Path, manifest: Path, as_json: bool) -> int:
    results = _results(root, manifest)
    count = sum(row["status"] == "passed" for row in results)
    passed = count == len(results)
    if as_json:
        report = {"schema_version": 1, "passed": passed, "checks": results}
        print(json.dumps(report, ensure_ascii=True, allow_nan=False))
    else:
        labels = {"passed": "通过", "failed": "失败", "missing": "缺失", "stale": "可能过期"}
        lines = [f"清单核对（{count}/{len(results)} 项通过，未重新执行）："]
        for row in results:
            line = f"- {labels[row['status']]}：{row['command']!r}（执行目录 {row['cwd']!r}"
            if row["status"] != "missing":
                line += f"；退出码 {row['exit_code']}；{row['recorded_at']}"
                if row["status"] == "failed":
                    line += "；对应当前快照" if row["current"] else "；可能过期"
            lines.append(line + "）")
        print_text("\n".join(lines))
    return 0 if passed else 1
