from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

VERSION = 1
DIR = ".agent-relay"


class RelayError(Exception):
    pass


def git(root: Path, *args: str, check: bool = True, index_file: Path | None = None) -> bytes:
    env = None if index_file is None else dict(os.environ, GIT_INDEX_FILE=str(index_file))
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, env=env)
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


def index_temp_directory(root: Path) -> tempfile.TemporaryDirectory:
    # A concurrent git add -A must never see the copy, even through a symlink
    # or junction. Use the resolved parent both for checking and for creation.
    def visible_in_worktree(directory: Path) -> bool:
        if directory.is_relative_to(worktree / ".git"):
            return False
        # WSL can preserve different spellings of the same directory on a
        # case-insensitive volume. Compare directory identities, not strings.
        return any(p.samefile(worktree) for p in (directory, *directory.parents))

    try:
        worktree = root.resolve(strict=True)
        parent = Path(tempfile.gettempdir()).resolve(strict=True)
        if visible_in_worktree(parent):
            # In a linked worktree .git is a file. An alternate index can
            # live anywhere, so its parent is not a safe fallback either.
            raw = git(root, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")
            admin = Path(os.fsdecode(raw))
            if not admin.is_absolute():
                raise RelayError("无法定位 Git 管理目录，需要 Git 支持 rev-parse --absolute-git-dir。")
            parent = admin.resolve(strict=True)
            if visible_in_worktree(parent):
                raise RelayError("无法安全存放索引副本，临时目录和 Git 管理目录均位于工作树可见区域。")
        return tempfile.TemporaryDirectory(prefix="relay-index-", dir=parent)
    except (OSError, RuntimeError) as exc:
        raise RelayError(f"无法安全创建索引副本的临时目录：{exc}") from exc


def read_index(root: Path) -> tuple[list[str], str, str]:
    # Git replaces the index atomically. Read one generation, even if another
    # process alternates between two states during the Git queries below.
    path = git(root, "rev-parse", "--git-path", "index").removesuffix(b"\n")
    # Older rev-parse versions can echo an unknown flag as a revision.
    if not path or path.startswith(b"--git-path\n"):
        raise RelayError("无法定位暂存区，需要 Git 支持 rev-parse --git-path index。")
    source = root / os.fsdecode(path)
    with index_temp_directory(root) as folder:
        index_file = Path(folder) / "index"
        try:
            stream = source.open("rb")
        except FileNotFoundError:
            # Git also treats a missing index as empty. Leave the copy absent.
            pass
        else:
            with stream, index_file.open("wb") as target:
                shutil.copyfileobj(stream, target)

        raw = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", index_file=index_file)
        # --stage alone cannot distinguish add -N from a staged empty blob.
        # Ask Git for the empty tree in this repository's object format, and
        # prevent refs/replace from turning that baseline into a nonempty tree.
        empty_tree = git(root, "hash-object", "-t", "tree", os.devnull).decode("ascii").strip()
        staged = git(root, "--no-replace-objects", "diff-index", "--cached", "--ita-invisible-in-index",
                     "--no-renames", "--ignore-submodules=none", "--name-only", "-z", empty_tree, "--",
                     index_file=index_file)
        entries = git(root, "ls-files", "--stage", "-z", index_file=index_file)

    names = {os.fsdecode(p) for p in raw.split(b"\0") if p}
    files = sorted(n for n in names if n != DIR and not n.startswith(DIR + "/"))
    index, legacy_index = index_digests(entries, staged)
    return files, index, legacy_index


def index_digests(entries: bytes, staged: bytes) -> tuple[str, str]:
    staged_paths = set(staged.split(b"\0"))
    digest = hashlib.sha256(b"index-v2\0")
    legacy = []
    excluded = os.fsencode(DIR)
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        _, name = entry.split(b"\t", 1)
        if name == excluded or name.startswith(excluded + b"/"):
            continue
        legacy.append(entry)
        digest.update(b"+" if name in staged_paths else b"-")
        digest.update(entry + b"\0")
    return digest.hexdigest(), sha(b"\0".join(legacy))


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
    branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).decode("utf-8", "replace").strip() or "(detached)"
    core = {"branch": branch, "head": head_proc.stdout.decode("ascii").strip(), "index": index, "files": paths}
    core["fingerprint"] = sha(json.dumps(core, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode())
    return core, legacy_index


def compare_snapshot(root: Path, saved: dict | None) -> tuple[dict, list[str], list[str], bool | None]:
    """Return the current snapshot, file changes, details and drift (None if unknown)."""
    current, legacy_index = _snapshot_with_legacy_index(root)
    if saved is None:
        return current, [], [], None

    metadata = []
    for key, label in (("head", "提交"), ("branch", "分支")):
        if saved.get(key) and saved[key] != current[key]:
            metadata.append(label + "已变化")
    oldfiles, newfiles = saved.get("files"), current["files"]
    changed = []
    if isinstance(oldfiles, dict):
        changed = sorted(n for n in set(oldfiles) | set(newfiles) if oldfiles.get(n) != newfiles.get(n))

    # A stage-only digest can prove a difference, never a match. Keep it out
    # of the saved snapshot and of the fingerprint used for command evidence.
    index = saved.get("index")
    if index and index not in (legacy_index, current["index"]):
        metadata.append("暂存区已变化")
    drift = bool(metadata or changed)
    warning = None
    if index == legacy_index:
        warning = "旧格式无法确认暂存区是否变化，请重新保存交接并重新记录验证命令。"
    elif not index:
        warning = "缺少暂存区摘要，无法确认暂存区是否变化。"
    elif not drift and (not isinstance(oldfiles, dict) or not saved.get("head") or not saved.get("branch")
                        or saved.get("fingerprint") != current["fingerprint"]):
        warning = "快照信息不完整，无法确认是否变化。"
    if warning:
        metadata.append(warning)
        if not drift:
            drift = None
    return current, changed, metadata, drift


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def path_for(root: Path) -> Path:
    return root / DIR / "checkpoint.json"


def load(root: Path, required: bool = True) -> dict | None:
    p = path_for(root)
    if not p.exists():
        if required:
            raise RelayError("没有交接记录，请先运行 relay save。")
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != VERSION or not isinstance(data.get("snapshot"), dict) or not isinstance(data.get("records"), list):
            raise ValueError("不支持的格式或版本")
        return data
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise RelayError(f"交接记录无法读取，未覆盖原文件：{exc}") from exc


def write(root: Path, data: dict) -> None:
    folder = root / DIR
    if folder.is_symlink():
        raise RelayError("交接目录不能是符号链接。")
    folder.mkdir(exist_ok=True)
    target = path_for(root)
    if target.is_symlink():
        raise RelayError("交接记录不能是符号链接。")
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, prefix=".relay-", suffix=".tmp", delete=False, newline="\n") as f:
            name = f.name
            f.write(payload)
        os.replace(name, target)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def list_arg(parser, name, help_text):
    parser.add_argument(name, action="append", default=None, metavar="文字", help=help_text)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="relay", description="离线保存和检查 Agent 交接记录")
    sub = p.add_subparsers(dest="action", required=True)
    s = sub.add_parser("save", help="保存任务和当前 Git 状态")
    s.add_argument("--goal", help="任务目标；首次保存必填")
    s.add_argument("--next", dest="next_action", help="下一步；首次保存必填")
    list_arg(s, "--done", "已完成的自述，可重复")
    list_arg(s, "--blocker", "阻碍，可重复")
    r = sub.add_parser("record", help="实际执行命令并记录退出码，不使用 shell")
    r.add_argument("command", nargs=argparse.REMAINDER, help="在 -- 后填写命令与参数")
    sub.add_parser("resume", help="显示交接和 Git 状态变化")
    ui = sub.add_parser("ui", help="在本机浏览器中打开交接界面")
    ui.add_argument("--port", type=int, default=0, help="本地端口，默认自动选择")
    ui.add_argument("--no-browser", action="store_true", help="只打印地址，不自动打开浏览器")
    return p


def save(root: Path, args) -> int:
    previous = load(root, required=False)
    goal = args.goal if args.goal is not None else (previous or {}).get("goal")
    next_action = args.next_action if args.next_action is not None else (previous or {}).get("next_action")
    if not goal or not next_action:
        raise RelayError("首次保存需要 --goal 和 --next。")
    data = {"schema_version": VERSION, "saved_at": now(), "goal": goal, "next_action": next_action,
            "done_claims": args.done if args.done is not None else (previous or {}).get("done_claims", []),
            "blockers": args.blocker if args.blocker is not None else (previous or {}).get("blockers", []),
            "snapshot": snapshot(root), "records": (previous or {}).get("records", [])}
    write(root, data)
    print(f"交接已保存：{path_for(root)}")
    return 0


def record(root: Path, args) -> int:
    data = load(root)
    command = args.command[1:] if args.command and args.command[0] == "--" else args.command
    if not command:
        raise RelayError("请提供命令，例如 relay record -- python check.py。")
    before = snapshot(root)
    start = time.monotonic()
    try:
        proc = subprocess.run(command, cwd=root, check=False)
    except OSError as exc:
        raise RelayError(f"命令未能启动，没有记录为已执行：{exc}") from exc
    after = snapshot(root)
    # Do not silently overwrite a newer handoff if another writer changed it.
    if load(root) != data:
        raise RelayError("执行期间交接记录被其他进程修改；未覆盖，请重新核对。")
    data["records"].append({"command": command, "exit_code": proc.returncode, "recorded_at": now(),
                            "duration_seconds": round(time.monotonic() - start, 3),
                            "fingerprint": after["fingerprint"], "changed_during_run": before["fingerprint"] != after["fingerprint"]})
    write(root, data)
    print(f"已记录退出码 {proc.returncode}。", flush=True)
    return 0 if proc.returncode == 0 else 1


def resume(root: Path) -> int:
    data = load(root)
    current, changed, metadata, drift = compare_snapshot(root, data["snapshot"])
    print("# Agent Relay 交接\n")
    print(f"目标（自述，未验证）：{data.get('goal', '未提供')}\n下一步（自述，未验证）：{data.get('next_action', '未提供')}")
    for title, key in (("已完成（自述，未验证）", "done_claims"), ("阻碍（自述，未验证）", "blockers")):
        print(f"\n{title}：")
        for value in data.get(key, []):
            print(f"- {value}")
        if not data.get(key):
            print("- 未提供")
    print(f"\nGit：{current['branch']} @ {current['head'][:12]}")
    print("相对保存时：" + {True: "已变化", False: "未发现变化", None: "无法确认"}[drift])
    for item in metadata:
        print(f"- {item}")
    for name in changed:
        print(f"- 文件变化：{name}")
    print("\n命令记录（未重新执行）：")
    for rec in data["records"]:
        fresh = rec.get("fingerprint") == current["fingerprint"] and not rec.get("changed_during_run")
        code = rec.get("exit_code")
        state = "未知" if code is None else ("通过" if code == 0 else "失败")
        freshness = "对应当前快照" if fresh else "可能过期或执行期间文件变化"
        command = shlex.join(rec.get("command", [])) or "未提供命令"
        print(f"- {command}: {state}（退出码 {rec.get('exit_code', '未知')}；{freshness}；{rec.get('recorded_at', '时间未知')}）")
    if not data["records"]:
        print("- 未记录；测试状态未知")
    return 0


def main(argv=None) -> int:
    try:
        args = parser().parse_args(argv)
        root = repo_root()
        if args.action == "save":
            return save(root, args)
        if args.action == "record":
            return record(root, args)
        if args.action == "ui":
            from .ui import serve
            return serve(root, args.port, open_browser=not args.no_browser)
        return resume(root)
    except RelayError as exc:
        print(f"relay: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"relay: 无法完成操作：{exc}", file=sys.stderr)
        return 2
