from __future__ import annotations

import argparse
from contextlib import contextmanager, suppress
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import NamedTuple

if os.name == "nt":
    import msvcrt
else:
    import fcntl

VERSION = 1
DIR = ".agent-relay"
MISSING_CHECKPOINT = "没有交接记录，请先运行 relay save。"
REVISION_PATTERN = re.compile(r"missing|[0-9a-f]{64}")
_checkpoint_mutex = threading.Lock()


class RelayError(Exception):
    pass


class StaleCheckpoint(RelayError):
    pass


def _stream_text(message: str, stream) -> str:
    """Escape unsupported characters before writing, without changing the caller's stream."""
    encoding = getattr(stream, "encoding", None)
    if isinstance(encoding, str):
        try:
            message.encode(encoding)
        except UnicodeEncodeError:
            message = message.encode(encoding, "backslashreplace").decode(encoding)
    return message


def print_text(message: str, *, file=None, end="\n", flush=False) -> None:
    stream = sys.stdout if file is None else file
    print(_stream_text(message, stream), file=stream, end=end, flush=flush)


class _RelayParser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        if message:
            print_text(message, file=sys.stderr if file is None else file, end="")


def git(root: Path, *args: str, check: bool = True) -> bytes:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if check and p.returncode:
        detail = p.stderr.decode("utf-8", "replace").strip()
        raise RelayError(f"git {' '.join(args)} 失败：{detail}")
    return p.stdout


def repo_root() -> Path:
    try:
        return Path(os.fsdecode(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())).resolve()
    except FileNotFoundError as exc:
        raise RelayError("未找到 Git，请先安装 Git。") from exc


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot_fingerprint(state: dict) -> str:
    # Schema 1 also covers old snapshots. An explicit null ref means detached HEAD.
    identity = "branch_ref" if "branch_ref" in state else "branch"
    core = {key: state[key] for key in (identity, "head", "index", "files")}
    return sha(json.dumps(core, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode())


# Git's CE_INTENT_TO_ADD bit is the only debug field used in the digest.
# The debug format is not a stable interface. Match each entire record at
# the current offset, so unexpected or truncated output fails closed.
INTENT_TO_ADD = 1 << 29
INDEX_RECORD = re.compile(
    rb"\? (?P<other>[^\0]+)\0"
    rb"|[HSM] (?P<entry>[0-7]{6} (?:[0-9a-f]{40}|[0-9a-f]{64}) [0-3]\t(?P<name>[^\0]+))\0"
    rb"  ctime: \d+:\d+\n  mtime: \d+:\d+\n"
    rb"  dev: \d+\tino: \d+\n  uid: \d+\tgid: \d+\n"
    rb"  size: \d+\tflags: (?P<flags>[0-9a-fA-F]{1,8})\n"
)


def read_index(root: Path) -> tuple[list[str], str, str]:
    # One Git process supplies names, all stages and intent from the same
    # index. No copy or temporary-directory probe can leak into git add -A.
    raw = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "--stage", "-t", "-z", "--debug")
    names = set()
    digest = hashlib.sha256(b"index-v2\0")
    legacy = []
    excluded = os.fsencode(DIR)
    offset = 0
    while offset < len(raw):
        record = INDEX_RECORD.match(raw, offset)
        if not record:
            raise RelayError("无法识别 git ls-files --stage -t -z --debug 的输出格式，无法确认暂存区状态。")
        offset = record.end()
        name = record["other"] or record["name"]
        if name == excluded or name.startswith(excluded + b"/"):
            continue
        names.add(os.fsdecode(name))
        if record["other"] is not None:
            continue
        entry = record["entry"]
        legacy.append(entry)
        digest.update(b"-" if int(record["flags"], 16) & INTENT_TO_ADD else b"+")
        digest.update(entry + b"\0")
    return sorted(names), digest.hexdigest(), sha(b"\0".join(legacy))


def read_branch_ref(root: Path) -> bytes | None:
    p = subprocess.run(["git", "-C", str(root), "symbolic-ref", "--quiet", "HEAD"], capture_output=True)
    if p.returncode == 1:
        return None
    if p.returncode:
        detail = p.stderr.decode("utf-8", "replace").strip()
        raise RelayError(f"git symbolic-ref --quiet HEAD 失败：{detail}")
    return p.stdout.removesuffix(b"\n")


def encode_branch_ref(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        # A full Git ref starts with refs/ and cannot contain a colon.
        return "hex:" + raw.hex()


def valid_branch_ref(ref: object) -> bool:
    if ref is None:
        return True
    if not isinstance(ref, str):
        return False
    try:
        raw = bytes.fromhex(ref[4:]) if ref.startswith("hex:") else ref.encode("utf-8")
    except ValueError:
        return False
    return valid_git_ref(raw) and encode_branch_ref(raw) == ref


def valid_git_ref(raw: bytes) -> bool:
    # Validate Git's own bytes before interpreting any checkpoint encoding.
    if not raw.startswith(b"refs/"):
        return False
    if raw.endswith(b".") or b".." in raw or b"@{" in raw:
        return False
    if any(c <= 32 or c == 127 or c in b"~^:?*[\\" for c in raw):
        return False
    return all(part and not part.startswith(b".") and not part.endswith(b".lock") for part in raw.split(b"/"))


def snapshot(root: Path) -> dict:
    return _snapshot_with_legacy_index(root)[0]


def _snapshot_with_legacy_index(root: Path) -> tuple[dict, str]:
    names, index, legacy_index = read_index(root)
    paths = {}
    for name in names:
        p = root / name
        try:
            if p.is_symlink():
                paths[name] = {"type": "symlink", "target_hash": sha(os.fsencode(os.readlink(p)))}
            elif p.is_file():
                h = hashlib.sha256()
                with p.open("rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                paths[name] = {"type": "file", "sha256": h.hexdigest(), "executable": bool(p.stat().st_mode & 0o111)}
            elif p.exists():
                paths[name] = {"type": "other"}
            else:
                paths[name] = {"type": "missing"}
        except OSError as exc:
            raise RelayError(f"无法读取 {name}：{exc}") from exc
    head_proc = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], capture_output=True)
    if head_proc.returncode:
        raise RelayError("仓库没有可用的 HEAD 提交，先创建初始提交再使用。")
    raw_ref = read_branch_ref(root)
    if raw_ref is not None and not valid_git_ref(raw_ref):
        raise RelayError("git symbolic-ref 返回的引用格式无效。")
    ref = encode_branch_ref(raw_ref)
    core = {"branch_ref": ref, "head": head_proc.stdout.decode("ascii").strip(), "index": index, "files": paths}
    core["fingerprint"] = snapshot_fingerprint(core)
    # The label is for display only. Git's --short can change when a tag is added.
    label = ("(detached HEAD)" if raw_ref is None else
             raw_ref.removeprefix(b"refs/heads/").decode("utf-8", "backslashreplace"))
    core["branch"] = label.encode("unicode_escape").decode("ascii") if label.isspace() else label
    return core, legacy_index


def branch_changed(saved: dict, current: dict) -> bool | None:
    # Explicit null means detached. A legacy short name cannot establish identity.
    if "branch_ref" not in saved or not valid_branch_ref(saved["branch_ref"]):
        return None
    return saved["branch_ref"] != current["branch_ref"]


def compare_snapshot(root: Path, saved: dict | None) -> tuple[dict, list[str], list[str], bool | None]:
    """Return the current snapshot, file changes, details and drift (None if unknown)."""
    current, metadata, changes = _snapshot_changes(root, saved)
    return current, changes["changed_files"], metadata, changes["drifted"]


def _snapshot_changes(root: Path, saved: dict | None) -> tuple[dict, list[str], dict]:
    """Compute text details and nullable JSON fields from the same index read."""
    current, legacy_index = _snapshot_with_legacy_index(root)
    if saved is None:
        return current, [], {"changed_files": [], "drifted": None}

    metadata = []
    head_drift = saved["head"] != current["head"] if saved.get("head") else None
    branch_drift = branch_changed(saved, current)
    if head_drift:
        metadata.append("提交已变化")
    if branch_drift:
        metadata.append("分支已变化")
    oldfiles, newfiles = saved.get("files"), current["files"]
    changed = []
    if isinstance(oldfiles, dict):
        changed = sorted(n for n in set(oldfiles) | set(newfiles) if oldfiles.get(n) != newfiles.get(n))

    # A stage-only digest can prove a difference, never a match. Keep it out
    # of the saved snapshot and of the fingerprint used for command evidence.
    index = saved.get("index")
    index_drift = None if not index or index == legacy_index else index != current["index"]
    if index_drift:
        metadata.append("暂存区已变化")
    drift = bool(metadata or changed)
    # Keep uncertainty separate from proven differences in any other field.
    warnings = []
    if branch_drift is None:
        warnings.append("无法确认保存时的分支身份，请重新保存交接并重新记录验证命令。")
    if index == legacy_index:
        warnings.append("旧格式无法确认暂存区是否变化，请重新保存交接并重新记录验证命令。")
    elif not index:
        warnings.append("缺少暂存区摘要，无法确认暂存区是否变化。")
    if not drift and not warnings and (not isinstance(oldfiles, dict) or head_drift is None
                                       or saved.get("fingerprint") != current["fingerprint"]):
        warnings.append("快照信息不完整，无法确认是否变化。")
    if warnings and not drift:
        drift = None
    metadata.extend(warnings)
    return current, metadata, {"drifted": drift, "branch_changed": branch_drift,
                               "head_changed": head_drift, "index_changed": index_drift,
                               "changed_files": changed}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def path_for(root: Path) -> Path:
    return root / DIR / "checkpoint.json"


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    # The decoder has already unescaped the keys. Do not echo private content.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("同一 JSON 对象中有重复字段")
    return fields


def _finite_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("交接记录中的数值必须有限")
    return number


def _check_nesting(value, depth: int = 1) -> None:
    # The decoder may accept more levels than the indented writer can emit.
    # Check at load time, before record has launched a command with side effects.
    if depth > 128:
        raise RelayError("交接记录嵌套过深，无法读取。")
    for child in value.values() if isinstance(value, dict) else value:
        if isinstance(child, (dict, list)):
            _check_nesting(child, depth + 1)


def _read_checkpoint(root: Path) -> tuple[dict | None, str]:
    try:
        raw = path_for(root).read_bytes()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields,
                          parse_constant=_finite_number, parse_float=_finite_number)
        # True and 1.0 also compare equal to version 1.
        if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
                or data["schema_version"] != VERSION or not isinstance(data.get("snapshot"), dict)
                or not isinstance(data.get("records"), list)):
            raise ValueError("不支持的格式或版本")
        _check_nesting(data)
        return data, sha(raw)
    except FileNotFoundError:
        return None, "missing"
    except RecursionError as exc:
        raise RelayError("交接记录嵌套过深，无法读取。") from exc
    except (OSError, ValueError) as exc:
        raise RelayError(f"交接记录无法读取，未覆盖原文件：{exc}") from exc


def lock_exists(lock: Path) -> bool:
    """Allow an absent lock on old handoffs, but never follow a link or open a special file."""
    try:
        mode = lock.lstat().st_mode
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(mode):
        raise RelayError("交接锁不能是符号链接。")
    if not stat.S_ISREG(mode):
        raise RelayError("交接锁必须是普通文件。")
    return True


@contextmanager
def _locked_checkpoint(root: Path, *, read_only: bool = False):
    """Serialize Relay readers and writers, including open files that block replace on Windows."""
    folder = root / DIR
    if folder.is_symlink():
        raise RelayError("交接目录不能是符号链接。")
    if not read_only:
        folder.mkdir(exist_ok=True)
    # Keep the lock file in place: replacing the checkpoint changes its file identity.
    lock = folder / "checkpoint.lock"
    if not lock_exists(lock) and read_only:
        # Older checkpoints have no lock. Read one atomic file version without
        # creating anything in a potentially read-only repository.
        yield _read_checkpoint(root)
        return
    flags = os.O_RDONLY if read_only else os.O_RDWR | os.O_CREAT | os.O_APPEND
    if os.name == "posix":
        # A FIFO swapped in after lstat must not block open. flock still waits for writers.
        flags |= os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    with _checkpoint_mutex:
        try:
            fd = os.open(lock, flags, 0o666)
        except OSError as exc:
            raise RelayError(f"无法打开交接锁：{exc}") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode) or not lock_exists(lock):
                raise RelayError("交接锁必须是普通文件。")
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
            yield _read_checkpoint(root)
        except BaseException:
            # A close error must not hide an interrupt on either side of os.replace.
            with suppress(OSError):
                os.close(fd)
            raise
        else:
            os.close(fd)


def load_versioned(root: Path, required: bool = True) -> tuple[dict | None, str]:
    with _locked_checkpoint(root, read_only=True) as (data, revision):
        if required and data is None:
            raise RelayError(MISSING_CHECKPOINT)
        return data, revision


def load(root: Path, required: bool = True) -> dict | None:
    return load_versioned(root, required)[0]


def _write_checkpoint(root: Path, data: dict) -> None:
    folder = root / DIR
    target = path_for(root)
    if target.is_symlink():
        raise RelayError("交接记录不能是符号链接。")
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, prefix=".relay-", suffix=".tmp", delete=False, newline="\n") as f:
            name = f.name
            f.write(payload)
        # A reader of a legacy checkpoint can still have it open when the
        # first writer creates the lock. Windows may report this as access
        # denied. Retry only the atomic replacement, still under the lock.
        for attempt in range(6):
            try:
                os.replace(name, target)
                break
            except OSError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                    raise
                time.sleep(0.01 * 2**attempt)
    except BaseException:
        # A failed cleanup must not replace an interrupt at the commit boundary.
        if name:
            with suppress(OSError):
                os.unlink(name)
        raise


def list_arg(parser, name, help_text):
    parser.add_argument(name, action="append", default=None, metavar="文字", help=help_text)


def parser() -> argparse.ArgumentParser:
    p = _RelayParser(prog="relay", description="离线保存和检查 Agent 交接记录")
    sub = p.add_subparsers(dest="action", required=True)
    s = sub.add_parser("save", help="保存任务和当前 Git 状态")
    s.add_argument("--history", choices=("keep", "clear"), action="append",
                   help="keep 另存本次完整自述（以后删除文字仍会保留），clear 清空已留版本，默认维持原历史")
    s.add_argument("--goal", help="任务目标；首次保存必填")
    s.add_argument("--next", dest="next_action", help="下一步；首次保存必填")
    done = s.add_mutually_exclusive_group()
    list_arg(done, "--done", "已完成的自述，可重复")
    done.add_argument("--clear-done", dest="done", action="store_const", const=[], help="清空已完成的自述")
    blockers = s.add_mutually_exclusive_group()
    list_arg(blockers, "--blocker", "阻碍，可重复")
    blockers.add_argument("--clear-blockers", dest="blocker", action="store_const", const=[], help="清空阻碍列表")
    s.add_argument("--if-revision", action="append", metavar="版本",
                   help="仅在版本与 relay read 的结果一致时保存，missing 表示仅首次创建")
    sub.add_parser("read", help="以 JSON 读取供编辑的任务内容和版本")
    r = sub.add_parser("record", help="实际执行命令并记录退出码，不使用 shell", allow_abbrev=False)
    r.add_argument("--here", action="store_true", help="在仓库内的当前目录执行，默认在仓库根目录执行")
    r.add_argument("command", nargs=argparse.REMAINDER, help="在 -- 后填写命令与参数")
    restore_parser = sub.add_parser("restore", help="预览或确认恢复一版交接自述为草稿", allow_abbrev=False)
    restore_parser.add_argument("version", metavar="版本", help="relay history 列出的完整版本")
    restore_parser.add_argument("--apply", action="count", default=0, help="确认替换四项自述，须同时指定 --if-revision")
    restore_parser.add_argument("--if-revision", action="append", metavar="revision",
                                help="预览时的当前交接文件版本，须与 --apply 一起使用")
    history_parser = sub.add_parser("history", help="列出或只读查看明确保留的交接版本", allow_abbrev=False)
    history_parser.add_argument("version", nargs="?", metavar="版本", help="history 列出的完整版本，省略时只列版本和时间")
    history_parser.add_argument("--json", action="store_true", help="输出结构化版本信息")
    resume_parser = sub.add_parser("resume", help="显示交接和 Git 状态变化")
    resume_parser.add_argument("--json", action="store_true", help="输出结构化交接数据")
    checks_parser = sub.add_parser("checks", help="按命令参数和执行目录查看最近一次记录")
    checks_parser.add_argument("--json", action="store_true", help="输出结构化的最近检查结果")
    ui = sub.add_parser("ui", help="在本机浏览器中打开交接界面")
    ui.add_argument("--port", type=int, default=0, help="本地端口，默认自动选择")
    ui.add_argument("--no-browser", action="store_true", help="只打印地址，不自动打开浏览器")
    ui.add_argument("--read-only", action="store_true", help="仅查看交接，禁止通过此网页服务保存")
    doctor_parser = sub.add_parser("doctor", help="检查当前仓库和交接记录是否可用")
    doctor_parser.add_argument("--json", action="store_true", help="输出结构化检查结果")
    return p


def read(root: Path) -> int:
    data, revision = load_versioned(root, required=False)
    fields = None
    if data is not None:
        goal, next_action = data.get("goal"), data.get("next_action")
        done, blockers = data.get("done_claims", []), data.get("blockers", [])
        if not all(isinstance(value, str) and value for value in (goal, next_action)):
            raise RelayError("交接记录中的任务目标或下一步无效。")
        for items in (done, blockers):
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise RelayError("交接记录中的已完成或阻碍列表无效。")
        fields = {"goal": goal, "next_action": next_action, "done": done, "blockers": blockers}
    print(json.dumps({"revision": revision, "self_reported": fields}, ensure_ascii=True, allow_nan=False))
    return 0


def save(root: Path, args, *, expected_revision: str | None = None) -> int:
    # A deleted checkpoint is a conflict for an editor holding its previous revision.
    if expected_revision in (None, "missing") and not (args.goal and args.next_action) and not path_for(root).exists():
        raise RelayError("首次保存需要 --goal 和 --next。")
    current = snapshot(root)
    from .history import history_mode, update_history
    mode = history_mode(root, getattr(args, "history", None))
    restored_version = getattr(args, "restored_version", None)
    check_confirmation = mode is not None or restored_version is not None
    with _locked_checkpoint(root) as (previous, revision):
        if expected_revision is not None and revision != expected_revision:
            raise StaleCheckpoint("交接记录已被修改。")
        previous = previous or {}
        goal = args.goal if args.goal is not None else previous.get("goal")
        next_action = args.next_action if args.next_action is not None else previous.get("next_action")
        if not goal or not next_action:
            raise RelayError("首次保存需要 --goal 和 --next。")
        data = {"schema_version": VERSION, "saved_at": now(), "goal": goal, "next_action": next_action,
                "done_claims": args.done if args.done is not None else previous.get("done_claims", []),
                "blockers": args.blocker if args.blocker is not None else previous.get("blockers", []),
                "snapshot": current, "records": previous.get("records", [])}
        notice = update_history(previous, data, mode)
        try:
            _write_checkpoint(root, data)
        except (OSError, ValueError) as exc:
            if not check_confirmation:
                raise
            raise RelayError("交接文件写入失败，未保存。请检查文件和目录。") from exc
    label = "交接已保存"
    if restored_version is not None:
        label = f"已恢复交接草稿 {restored_version}（自述，未验证）。命令记录保持不变。\n交接文件"
    message = f"{label}：{path_for(root)}{notice}"
    if not check_confirmation:
        print_text(message)
    else:
        try:
            _write_confirmation(message)
        except (OSError, ValueError) as exc:
            raise RelayError("交接已保存，但确认信息输出失败。请先用 relay history 和 relay read 核对，勿直接重试。") from exc
    return 0


def display_cwd(cwd: str | None, stream=None) -> str:
    if cwd is None:
        return "未知（记录中的 cwd 为 null）"
    if cwd == ".":
        return ".（仓库根目录）"
    # Quote every subdirectory, including names identical to the labels above.
    label = repr(cwd)
    encoding = getattr(stream, "encoding", None)
    return label.encode(encoding, "backslashreplace").decode(encoding) if encoding else label


def display_record_cwd(rec: dict, stream=None) -> str:
    if "cwd" not in rec:
        return ".（旧版固定在仓库根目录执行）"
    return display_cwd(rec["cwd"], stream)


class _HereLocation(NamedTuple):
    root: str
    root_id: tuple[int, int]
    caller_id: tuple[int, int]
    relative: str


def _directory_id(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


def _here_location(root: Path) -> _HereLocation:
    # Check the process's actual working directory against its resolved name.
    caller_id = _directory_id(Path("."))
    real_root = root.resolve(strict=True)
    caller = Path.cwd().resolve(strict=True)
    try:
        relative = caller.relative_to(real_root)
    except ValueError as exc:
        raise RelayError("--here 只能在当前 Git 仓库内使用。") from exc
    if _directory_id(real_root / relative) != caller_id:
        raise RelayError("--here 无法确认当前目录的实际位置。")
    path = relative.as_posix()
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RelayError("--here 执行目录无法以 UTF-8 写入交接记录，未启动命令。") from exc
    return _HereLocation(str(real_root), _directory_id(real_root), caller_id, path)


def _check_here(root: Path, expected: _HereLocation | None, *, before_launch: bool = False,
                snapshot_error: Exception | None = None) -> None:
    if expected is None:
        return
    try:
        if _here_location(root) == expected:
            return
    except (OSError, RelayError, RuntimeError):
        # A removed directory or a symlink loop also invalidates the check.
        pass
    if before_launch:
        raise RelayError("--here 当前目录或仓库根目录已变化，未启动命令。")
    reason = "当前目录或仓库根目录已变化。"
    if snapshot_error is not None:
        reason += f"末次快照失败：{snapshot_error}"
    raise RelayError(f"{reason}\n请先核对命令效果，勿直接重跑。") from snapshot_error


def _command_status(proc: subprocess.Popen | None) -> str:
    if proc is None:
        return "无法确认命令是否已启动，退出码未知"
    if proc.returncode is None:
        return "命令已启动，可能仍在运行，退出码未知"
    return f"命令已执行（退出码 {proc.returncode}）"


def _write_confirmation(message: str) -> None:
    out = sys.stdout
    message = _stream_text(message, out)
    if out is sys.__stdout__ and isinstance(out, io.TextIOWrapper) and not out.isatty():
        # A failed BufferedWriter.flush() leaves bytes for Python to retry at
        # shutdown, replacing the CLI's exit code with 120. Bypass it for this line.
        out.flush()
        line = (message.replace("\n", os.linesep) + os.linesep).encode(out.encoding, out.errors)
        out = out.buffer.raw if isinstance(out.buffer, io.BufferedWriter) else out.buffer
    else:
        line = message + "\n"
    if out is None or out.write(line) != len(line):
        raise OSError("记录确认信息输出不完整。")
    out.flush()


def _confirm_record(exit_code: int) -> None:
    _write_confirmation(f"已记录退出码 {exit_code}。")


def record(root: Path, args) -> int:
    here = _here_location(root) if getattr(args, "here", False) else None
    command = args.command[1:] if args.command and args.command[0] == "--" else args.command
    if not command:
        raise RelayError("请提供命令，例如 relay record -- python check.py。")
    target = path_for(root)
    if not target.exists():
        raise RelayError(MISSING_CHECKPOINT)
    with _locked_checkpoint(root) as (data, expected_revision):
        if data is None:
            raise RelayError(MISSING_CHECKPOINT)
        if "handoff_history" in data:
            from .history import validate_history
            validate_history(data)
        if target.is_symlink():
            raise RelayError("交接记录不能是符号链接。")
    # The command itself may use Relay, so hold no lock across either snapshot or execution.
    relative_cwd = here.relative if here else "."
    show_cwd = relative_cwd != "." if here else not Path(".").samefile(root)
    before = snapshot(root)
    _check_here(root, here, before_launch=True)
    if show_cwd:
        print_text(f"执行目录：{display_cwd(relative_cwd, sys.stderr)}", file=sys.stderr, flush=True)
    start = time.monotonic()
    proc = None
    recorded: bool | None = False
    try:
        # Keep the handle so an interrupted wait can report what we actually observed.
        # Inherit the verified directory. Its old pathname may have been reused.
        proc = subprocess.Popen(command, cwd=None if here else root)
        try:
            proc.wait()
        except BaseException:
            # No pipes to close. Popen.__exit__ could wait again and mask the
            # original interrupt, so bound the cleanup wait here instead.
            if proc.returncode is None:
                with suppress(OSError):
                    proc.kill()
                try:
                    proc.wait(timeout=0.25)
                except (OSError, subprocess.TimeoutExpired):
                    with suppress(OSError):
                        proc.poll()
            raise
        _check_here(root, here)
        try:
            after = snapshot(root)
        except (RelayError, OSError, ValueError) as exc:
            # A moved root can make Git fail before the normal post-snapshot check.
            _check_here(root, here, snapshot_error=exc)
            raise
        _check_here(root, here)
        entry = {"command": command, "cwd": relative_cwd, "exit_code": proc.returncode, "recorded_at": now(),
                 "duration_seconds": round(time.monotonic() - start, 3),
                 "fingerprint": after["fingerprint"], "changed_during_run": before["fingerprint"] != after["fingerprint"]}
        with _locked_checkpoint(root) as (data, revision):
            if revision != expected_revision:
                raise StaleCheckpoint("执行期间交接记录被其他进程修改，未覆盖，请重新核对。")
            data["records"].append(entry)
            # An interrupt inside the writer can fall on either side of os.replace.
            recorded = None
            _write_checkpoint(root, data)
            recorded = True
        _confirm_record(proc.returncode)
    except KeyboardInterrupt:
        if recorded is None:
            state = "无法确认结果是否已写入"
        else:
            state = "结果已记录" if recorded else "未记录结果"
        with suppress(OSError, ValueError):
            print_text(f"relay: 操作中断。{_command_status(proc)}，{state}。请先核对命令影响和交接记录。", file=sys.stderr)
        raise
    except (RelayError, OSError, ValueError, KeyError, TypeError) as exc:
        if proc is None:
            raise RelayError(f"命令未能启动，没有记录为已执行：{exc}") from exc
        if recorded:
            raise RelayError(f"{_command_status(proc)}，结果已记录，但后续操作失败：{exc}") from exc
        raise RelayError(f"{_command_status(proc)}，但未记录结果：{exc}") from exc
    return 0 if proc.returncode == 0 else 1


def record_freshness(rec: dict, current: dict) -> dict:
    """Compare the command's end fingerprint independently of the last save and exit code."""
    changed = rec.get("changed_during_run")
    if type(changed) is not bool:
        changed = None
    recorded, live = rec.get("fingerprint"), current.get("fingerprint")
    matches = None
    if all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in (recorded, live)):
        matches = recorded == live
    return {"current": matches is True and changed is False,
            "changed_during_run": changed, "fingerprint_matches": matches}


def describe_record_freshness(rec: dict, current: dict) -> str:
    facts = record_freshness(rec, current)
    status = "对应当前快照" if facts["current"] else "可能过期"
    during = {False: "执行前后指纹一致", True: "执行前后指纹不同",
              None: "执行前后是否变化未知"}[facts["changed_during_run"]]
    after = {True: "结束指纹与当前匹配", False: "结束指纹与当前不匹配",
             None: "缺少有效指纹，无法与当前比较"}[facts["fingerprint_matches"]]
    return f"{status}，{during}，{after}"


def resume(root: Path, as_json: bool = False) -> int:
    data = load(root)
    current, metadata, changes = _snapshot_changes(root, data["snapshot"])
    if as_json:
        records = []
        for number, rec in enumerate(data["records"], start=1):
            if warning := record_warning(rec, number):
                raise RelayError(warning)
            records.append({"command": rec["command"], "exit_code": rec["exit_code"],
                            "recorded_at": rec["recorded_at"], **record_freshness(rec, current),
                            **({"cwd": rec["cwd"]} if "cwd" in rec else {})})
        result = {"schema_version": 1, "saved_at": data.get("saved_at"),
                  "self_reported": {"goal": data["goal"], "next_action": data["next_action"],
                                    "done": data.get("done_claims", []), "blockers": data.get("blockers", [])},
                  "git": {"branch": current["branch"], "head": current["head"], **changes},
                  "records": records}
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
        return 0
    print_text("# Agent Relay 交接\n")
    print_text(f"目标（自述，未验证）：{data.get('goal', '未提供')}\n下一步（自述，未验证）：{data.get('next_action', '未提供')}")
    for title, key in (("已完成（自述，未验证）", "done_claims"), ("阻碍（自述，未验证）", "blockers")):
        print_text(f"\n{title}：")
        for value in data.get(key, []):
            print_text(f"- {value}")
        if not data.get(key):
            print_text("- 未提供")
    print_text(f"\nGit：{current['branch']} @ {current['head'][:12]}")
    print_text("相对保存时：" + {True: "已变化", False: "未发现变化", None: "无法确认"}[changes["drifted"]])
    for item in metadata:
        print_text(f"- {item}")
    for name in changes["changed_files"]:
        print_text(f"- 文件变化：{name}")
    print_text("\n命令记录（未重新执行）：")
    for number, rec in enumerate(data["records"], start=1):
        if warning := record_warning(rec, number):
            print_text(f"- {warning}")
            continue
        code = rec.get("exit_code")
        state = "未知" if code is None else ("通过" if code == 0 else "失败")
        freshness = describe_record_freshness(rec, current)
        command = shlex.join(rec.get("command", [])) or "未提供命令"
        print_text(f"- {command}: {state}（退出码 {rec.get('exit_code', '未知')}；{freshness}；"
                   f"执行目录：{display_record_cwd(rec, sys.stdout)}；{rec.get('recorded_at', '时间未知')}）")
    if not data["records"]:
        print_text("- 未记录；测试状态未知")
    return 0


def _is_record_text(value: object) -> bool:
    # JSON decoding combines valid pairs. Any remaining surrogate is unpaired.
    return isinstance(value, str) and not any("\ud800" <= char <= "\udfff" for char in value)


def valid_record_command(command: object) -> bool:
    return (isinstance(command, list) and bool(command) and bool(command[0])
            and all(_is_record_text(arg) and "\0" not in arg for arg in command))


def valid_record_time(value: object) -> bool:
    return _is_record_text(value) and bool(value.strip())


def record_warning(rec: object, number: int) -> str | None:
    """Describe an unusable entry without claiming success or a snapshot match."""
    label = f"第 {number} 条命令记录"
    if not isinstance(rec, dict):
        return f"{label}无效，应为对象。"
    code = rec.get("exit_code")
    if type(code) is not int:
        return f"{label}的退出码无效。"
    # Older entries may contain only a historical exit code.
    if "command" not in rec or "recorded_at" not in rec:
        return f"{label}不完整（退出码 {code}）。"
    if not valid_record_command(rec["command"]):
        return f"{label}的参数无效（原退出码 {code}）。"
    if not valid_record_time(rec["recorded_at"]):
        return f"{label}的时间无效（原退出码 {code}）。"
    changed = rec.get("changed_during_run")
    if changed is not None and not isinstance(changed, bool):
        return f"{label}的变化标记无效（原退出码 {code}），结果可能过期。"
    return None


def main(argv=None) -> int:
    try:
        args = parser().parse_args(argv)
        if args.action == "doctor":
            from .doctor import doctor
            return doctor(as_json=args.json)
        root = repo_root()
        if args.action == "read":
            return read(root)
        if args.action == "save":
            revisions = args.if_revision
            if revisions and (len(revisions) != 1 or not REVISION_PATTERN.fullmatch(revisions[0])):
                raise RelayError("--if-revision 只能指定一次，值为 missing 或 64 位小写十六进制版本。")
            try:
                return save(root, args, expected_revision=revisions[0] if revisions else None)
            except StaleCheckpoint as exc:
                print_text(f"relay: {exc}未保存，请重新运行 relay read，核对并合并后再试。", file=sys.stderr)
                return 3
            except RecursionError as exc:
                raise RelayError("交接记录嵌套过深，无法保存。") from exc
        if args.action == "restore":
            from .restore import restore
            return restore(root, args)
        if args.action == "record":
            return record(root, args)
        if args.action == "checks":
            from .checks import checks
            return checks(root, as_json=args.json)
        if args.action == "ui":
            from .ui import serve
            return serve(root, args.port, open_browser=not args.no_browser, read_only=args.read_only)
        if args.action == "history":
            from .history import history
            return history(root, args.version, as_json=args.json)
        return resume(root, as_json=args.json)
    except RelayError as exc:
        print_text(f"relay: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print_text(f"relay: 无法完成操作：{exc}", file=sys.stderr)
        return 2
