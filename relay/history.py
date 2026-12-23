"""Bounded, opt-in handoff versions within the atomic checkpoint."""

from datetime import datetime
import json
from pathlib import Path
import re
import secrets
import stat

from .cli import VERSION as CHECKPOINT_VERSION, RelayError, load, path_for, print_text, sha


MAX_VERSIONS = 20
MAX_BYTES = 64 * 1024
INVALID = "交接历史损坏或格式不支持，无法确认版本。"
VERSION = re.compile(r"h1-[0-9a-f]{64}")


def _version(payload: dict) -> str:
    # Bind the ID to the text, time and a fresh nonce, even for identical saves
    # in the same second. It must never look like a writable file revision.
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "h1-" + sha(encoded.encode("ascii"))


def _text(value: object) -> bool:
    return isinstance(value, str) and not re.search(r"[\0\ud800-\udfff]", value)


def _validate_payload(payload: dict) -> None:
    if payload.keys() != {"saved_at", "nonce", "self_reported"}:
        raise RelayError(INVALID)
    stamp, nonce, fields = payload["saved_at"], payload["nonce"], payload["self_reported"]
    if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce):
        raise RelayError(INVALID)
    if not isinstance(stamp, str) or not stamp.endswith("+00:00"):
        raise RelayError(INVALID)
    try:
        if datetime.fromisoformat(stamp).isoformat(timespec="seconds") != stamp:
            raise RelayError(INVALID)
    except ValueError as exc:
        raise RelayError(INVALID) from exc
    _validate_fields(fields)


def _validate_fields(fields: object) -> None:
    if not isinstance(fields, dict) or fields.keys() != {"goal", "next_action", "done", "blockers"}:
        raise RelayError(INVALID)
    for key in ("goal", "next_action"):
        if not _text(fields[key]) or not fields[key].strip():
            raise RelayError(INVALID)
    for key in ("done", "blockers"):
        if not isinstance(fields[key], list) or not all(_text(item) for item in fields[key]):
            raise RelayError(INVALID)


def _too_large(entry: dict) -> bool:
    # Include indentation, escaping and the surrounding container in the budget.
    encoded = json.dumps({"handoff_history": [entry]}, indent=2, ensure_ascii=False)
    return len(encoded.encode("utf-8")) > MAX_BYTES


def _check_schema(data: dict) -> None:
    # An empty dict represents the first save. True and 1.0 compare equal to 1.
    if data and (type(data.get("schema_version")) is not int or data["schema_version"] != CHECKPOINT_VERSION):
        raise RelayError("交接记录版本无效，无法处理交接历史。")


def validate_history(data: dict) -> list[dict]:
    """Check the retained entries in the caller's already decoded checkpoint."""
    _check_schema(data)
    entries = data.get("handoff_history", [])
    if not isinstance(entries, list) or len(entries) > MAX_VERSIONS:
        raise RelayError(INVALID)
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise RelayError(INVALID)
        payload = entry.copy()
        version = payload.pop("version", None)
        _validate_payload(payload)
        if version != _version(payload) or version in seen or _too_large(entry):
            raise RelayError(INVALID)
        seen.add(version)
    return entries


def history_mode(root: Path, options: list[str] | None) -> str | None:
    if options is None:
        return None
    if len(options) != 1 or options[0] not in ("keep", "clear"):
        raise RelayError("--history 只能指定一次，值为 keep 或 clear。")
    _check_path(root)
    return options[0]


def update_history(previous: dict, data: dict, mode: str | None) -> str:
    """Stage the history change on the new checkpoint under save's write lock."""
    if mode is None:
        if "handoff_history" not in previous:
            return ""
        entries = validate_history(previous)
        if entries:
            data["handoff_history"] = entries
            return "\n已保留原交接历史，本次自述未另存为历史版本。"
        return ""

    fields = {"goal": data["goal"], "next_action": data["next_action"],
              "done": data["done_claims"], "blockers": data["blockers"]}
    if mode == "clear":
        # Only the discarded history may be damaged. Check the merged draft so
        # explicit replacements can repair inherited fields in the same save.
        _check_schema(previous)
        try:
            _validate_fields(fields)
        except RelayError as exc:
            raise RelayError("本次自述无效，未保存，也未清空历史。请核对目标、下一步和列表内容。") from exc
        return "\n已清空交接历史。"

    entries = validate_history(previous)
    payload = {"saved_at": data["saved_at"], "nonce": secrets.token_hex(16), "self_reported": fields}
    try:
        _validate_payload(payload)
    except RelayError as exc:
        raise RelayError("本次自述或时间无效，未保存。请核对目标、下一步和列表内容。") from exc
    version = _version(payload)
    entry = {"version": version, **payload}
    if _too_large(entry):
        raise RelayError("本次交接历史版本超过 64 KiB，未保存。请精简自述或省略 --history keep。")
    if any(old["version"] == version for old in entries):
        raise RelayError("交接历史版本重复，未保存。")
    data["handoff_history"] = [*entries, entry][-MAX_VERSIONS:]
    return f"\n已保留交接版本 {version}（最近 {MAX_VERSIONS} 版，修改当前文字不会删除历史）。"


def _check_path(root: Path) -> None:
    """Reject special files, links and Windows junctions before opening them."""
    path = path_for(root)
    for target, valid in ((path.parent, stat.S_ISDIR), (path, stat.S_ISREG)):
        try:
            info = target.lstat()
        except FileNotFoundError:
            return
        if (not valid(info.st_mode)
                or hasattr(info, "st_file_attributes") and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise RelayError("交接历史路径无效。")


def load_history(root: Path) -> list[dict]:
    """Load one validated generation, oldest first, without creating a lock."""
    _check_path(root)
    try:
        data = load(root, required=False)
    except RecursionError as exc:
        raise RelayError(INVALID) from exc
    if data is None:
        return []
    return validate_history(data)


def resolve_version(entries: list[dict], version: str) -> dict:
    """Select an exact ID from load_history, never the live checkpoint."""
    if not VERSION.fullmatch(version):
        raise RelayError("请指定 relay history 列出的完整交接版本。")
    for entry in entries:
        if entry["version"] == version:
            return entry
    raise RelayError("找不到该交接版本，可能未保留、已淘汰或已清空。")


def history(root: Path, version: str | None, as_json: bool) -> int:
    entries = load_history(root)
    if version is None:
        rows = [{"version": e["version"], "saved_at": e["saved_at"]} for e in reversed(entries)]
        if as_json:
            print(json.dumps({"schema_version": 1, "versions": rows}))
        elif rows:
            print_text("\n".join(f"{row['version']}  {row['saved_at']}" for row in rows))
        else:
            print_text("没有保留的交接版本。可在保存时加上 --history keep。")
        return 0

    entry = resolve_version(entries, version)
    fields = entry["self_reported"]
    if as_json:
        print(json.dumps({"schema_version": 1, "version": version, "saved_at": entry["saved_at"],
                          "self_reported": fields}, ensure_ascii=True, allow_nan=False))
    else:
        print_text(f"历史交接 {version}  {entry['saved_at']}（自述，未验证）\n"
                   f"目标：{fields['goal']!r}\n下一步：{fields['next_action']!r}\n"
                   f"已完成：{fields['done']!r}\n阻碍：{fields['blockers']!r}")
    return 0
