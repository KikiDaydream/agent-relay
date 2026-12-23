"""Read-only diagnostics for a repository and its local checkpoint."""

import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from .cli import (DIR, RelayError, git, load, lock_exists, path_for, print_text, repo_root,
                  snapshot, snapshot_fingerprint, valid_branch_ref, valid_record_command, valid_record_time)


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _sha256(value) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _valid_file(name: str, entry) -> bool:
    if not isinstance(entry, dict) or "\0" in name:
        return False
    if os.name == "nt" and ("\\" in name or ":" in name):
        return False
    kind = entry.get("type")
    # Git can list an untracked nested repository as "directory/".
    parts = (name.removesuffix("/") if kind == "other" else name).split("/")
    if parts[0] == DIR or any(part in ("", ".", "..", ".git") for part in parts):
        return False
    if kind == "file":
        return _sha256(entry.get("sha256")) and isinstance(entry.get("executable"), bool)
    if kind == "symlink":
        return _sha256(entry.get("target_hash"))
    return kind in ("missing", "other")


def _validate_snapshot(saved: dict) -> None:
    if not _text(saved.get("branch")):
        raise RelayError("Git 快照缺少有效字段：branch")
    if "branch_ref" in saved and not valid_branch_ref(saved["branch_ref"]):
        raise RelayError("Git 快照缺少有效字段：branch_ref")
    head = saved.get("head")
    if not isinstance(head, str) or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise RelayError("Git 快照缺少有效字段：head")
    for key in ("index", "fingerprint"):
        if not _sha256(saved.get(key)):
            raise RelayError(f"Git 快照缺少有效字段：{key}")
    if not isinstance(saved.get("files"), dict):
        raise RelayError("Git 快照文件列表无效。")
    for name, entry in saved["files"].items():
        if not _valid_file(name, entry):
            raise RelayError(f"Git 快照文件条目无效：{name!r}")
    if saved["fingerprint"] != snapshot_fingerprint(saved):
        raise RelayError("Git 快照指纹与保存的内容不符。")


def _validate_checkpoint(data: dict) -> None:
    # load checks the version value, but True and 1.0 also compare equal to 1.
    if type(data["schema_version"]) is not int:
        raise RelayError("交接记录版本无效。")
    for key in ("goal", "next_action"):
        if not _text(data.get(key)):
            raise RelayError(f"交接记录缺少有效字段：{key}")
    if "saved_at" in data and not _text(data["saved_at"]):
        raise RelayError("交接记录保存时间无效。")
    for key in ("done_claims", "blockers"):
        if not _strings(data.get(key, [])):
            raise RelayError(f"交接记录字段必须为字符串列表：{key}")
    _validate_snapshot(data["snapshot"])
    for number, rec in enumerate(data["records"], start=1):
        if not isinstance(rec, dict):
            raise RelayError(f"第 {number} 条命令记录无效。")
        if not valid_record_command(rec.get("command")):
            raise RelayError(f"第 {number} 条命令参数无效。")
        if type(rec.get("exit_code")) is not int or not isinstance(rec.get("changed_during_run"), bool):
            raise RelayError(f"第 {number} 条命令的退出码或变化标记无效。")
        if not _sha256(rec.get("fingerprint")) or not valid_record_time(rec.get("recorded_at")):
            raise RelayError(f"第 {number} 条命令的指纹或记录时间无效。")
        duration = rec.get("duration_seconds", 0)
        if type(duration) not in (int, float) or not 0 <= duration < math.inf:
            raise RelayError(f"第 {number} 条命令的耗时无效。")


def _check_checkpoint(root: Path) -> dict:
    path = path_for(root)
    try:
        # Match the writer's refusal to follow links at either location.
        if not stat.S_ISDIR(path.parent.lstat().st_mode):
            raise RelayError(f"交接目录路径无效：{path.parent}")
        lock_exists(path.with_suffix(".lock"))
        if not stat.S_ISREG(path.lstat().st_mode):
            raise RelayError(f"交接记录路径无效：{path}")
    except FileNotFoundError:
        return {"name": "checkpoint", "status": "not_created", "detail": "尚未保存交接；首次使用请运行 relay save。"}
    try:
        _validate_checkpoint(load(root))
    except RecursionError as exc:
        raise RelayError("交接记录嵌套过深，无法读取。") from exc
    return {"name": "checkpoint", "status": "ok", "detail": str(path)}


def _checkpoint_spelling(root: Path) -> str:
    # Git may match rules case-sensitively on a case-insensitive volume.
    current = root
    for part in path_for(root).relative_to(root).parts:
        target = current / part
        if target.is_symlink():
            raise RelayError("交接路径不能是符号链接。")
        if target.exists():
            names = os.listdir(current)
            if part not in names:
                match = next((n for n in names if n.lower() == part and target.samefile(current / n)), None)
                if match is None:
                    raise RelayError("无法确认交接路径的大小写。")
                target = current / match
        current = target
    return current.relative_to(root).as_posix()


def _tracked_checkpoint(root: Path, target: bytes, entries: list[bytes]) -> bool:
    if target in entries:
        return True
    aliases = [name for name in entries if name.lower() == target.lower()]
    if aliases and git(root, "config", "--bool", "--default=false", "--get", "core.ignoreCase").strip() == b"true":
        return True
    if os.name == "nt":
        # A deleted index entry can become the generated 8.3 name of either
        # component on the next save. Do not assume a particular numeric suffix.
        short = re.compile(rb"(?:\.agent-relay|ag[^./~]*~[1-9][0-9]*)/"
                           rb"(?:checkpoint\.json|ch[^./~]*~[1-9][0-9]*\.jso)", re.I)
        for name in entries:
            if b"~" in name and short.fullmatch(name):
                folder, file = name.split(b"/")
                if (b"~" not in folder or len(folder) <= 8) and (b"~" not in file or len(file) <= 12):
                    aliases.append(name)
    # One missing alias must not hide a second, confirmed match.
    unresolved = False
    path = root / os.fsdecode(target)
    for name in aliases:
        other = root / os.fsdecode(name)
        try:
            if other.samefile(path):
                return True
        except FileNotFoundError:
            # A name already occupied by another file cannot be generated
            # for a new checkpoint. A missing index name could reappear.
            unresolved |= not other.exists()
        except OSError:
            unresolved = True
    if unresolved:
        raise RelayError("无法确认索引中的交接文件别名。")
    return False


def _check_ignore(root: Path) -> dict:
    """Ask Git about the checkpoint path even before the first save."""
    path = path_for(root).relative_to(root).as_posix()
    check = {"name": "checkpoint_ignore", "status": "error", "state": "unknown",
             "detail": f"无法确认 Git 是否忽略 {path}。"}
    try:
        actual = _checkpoint_spelling(root)
        # A pathspec may select tracked descendants or miss an alias. Compare
        # the entire relative name and keep skip-worktree flags for sparse Git.
        target = os.fsencode(actual)
        tagged = git(root, "ls-files", "--cached", "-t", "-z").split(b"\0")
        entries = [row[2:] for row in tagged if row]
        if _tracked_checkpoint(root, target, entries):
            check.update(state="tracked", detail=f"Git 已跟踪 {path}，仅添加忽略规则无法停止跟踪。")
            return check
        args = ["git", "-C", str(root), "check-ignore", "-q"]
        if any(name.startswith(target + b"/") for name in entries):
            # check-ignore treats a former directory as a tracked file. Bypass
            # the index only if it cannot supply sparse ignore rules.
            if any(row.startswith(b"S ") for row in tagged):
                return check
            args.append("--no-index")
        result = subprocess.run([*args, "--", actual], capture_output=True)
        if result.returncode == 0:
            check.update(status="ok", state="ignored", detail=f"Git 已忽略 {path}。")
        elif result.returncode == 1:
            check.update(state="not_ignored", detail=f"Git 未忽略 {path}，请检查 .gitignore 或本地排除规则。")
    except (OSError, RelayError):
        pass
    return check


def doctor(root: Path | None = None, as_json: bool = False, *, check_ignore: bool = False) -> int:
    checks = []
    try:
        if root is None:
            root = repo_root()
        state = snapshot(root)
        checks.append({"name": "git", "status": "ok", "detail": f"{state['branch']} @ {state['head'][:12]}"})
    except (RelayError, OSError, ValueError) as exc:
        checks.append({"name": "git", "status": "error", "detail": str(exc)})
    if root is None:
        checks.append({"name": "checkpoint", "status": "skipped", "detail": "无法定位仓库，未检查交接记录。"})
    else:
        try:
            checks.append(_check_checkpoint(root))
        except (RelayError, OSError, ValueError, TypeError) as exc:
            checks.append({"name": "checkpoint", "status": "error", "detail": str(exc)})
    if check_ignore:
        if root is None:
            checks.append({"name": "checkpoint_ignore", "status": "skipped", "state": "unknown",
                           "detail": "无法定位仓库，未检查 Git 忽略规则。"})
        else:
            checks.append(_check_ignore(root))
    healthy = all(check["status"] != "error" for check in checks)
    report = {"healthy": healthy, "repository": str(root) if root else None, "python": sys.version.split()[0], "checks": checks}
    if as_json:
        print(json.dumps(report, ensure_ascii=True))
    else:
        print_text(f"Agent Relay 诊断 · {root or '未知仓库'}")
        print_text(f"Python: {report['python']}")
        for check in checks:
            print_text(f"{check['name']}: {check['status']} — {check['detail']}")
        print_text("诊断仅检查当前环境和记录格式，不代表测试已通过。")
    return 0 if healthy else 1
