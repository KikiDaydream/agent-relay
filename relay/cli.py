from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

VERSION = 1
DIR = ".agent-relay"
class RelayError(Exception):
    pass


def git(root: Path, *args: str, check: bool = True) -> bytes:
    p = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode:
        raise RelayError(p.stderr.decode("utf-8", "replace").strip() or "Git 命令失败")
    return p.stdout


def repo_root() -> Path:
    try:
        return Path(os.fsdecode(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())).resolve()
    except FileNotFoundError as exc:
        raise RelayError("未找到 Git，请先安装 Git。") from exc


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
    # Git supplies names: ignored files are deliberately excluded. Relay's own
    # files are excluded even if somebody later stages them.
    raw = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    names = sorted({os.fsdecode(p) for p in raw.split(b"\0") if p})
    names = [n for n in names if n != DIR and not n.startswith(DIR + "/")]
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
    index_records = [x for x in git(root, "ls-files", "--stage", "-z").split(b"\0") if x]
    index_records = [x for x in index_records if b"\t" in x and not x.split(b"\t", 1)[1].startswith((DIR + "/").encode())]
    head_proc = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], capture_output=True)
    if head_proc.returncode:
        raise RelayError("仓库没有可用的 HEAD 提交，先创建初始提交再使用。")
    raw_ref = read_branch_ref(root)
    if raw_ref is not None and not valid_git_ref(raw_ref):
        raise RelayError("git symbolic-ref 返回的引用格式无效。")
    ref = encode_branch_ref(raw_ref)
    core = {"branch_ref": ref, "head": head_proc.stdout.decode("ascii").strip(), "index": sha(b"\0".join(index_records)), "files": paths}
    core["fingerprint"] = sha(json.dumps(core, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode())
    # The label is for display only. Git's --short can change when a tag is added.
    label = ("(detached HEAD)" if raw_ref is None else
             raw_ref.removeprefix(b"refs/heads/").decode("utf-8", "backslashreplace"))
    core["branch"] = label.encode("unicode_escape").decode("ascii") if label.isspace() else label
    return core


def branch_changed(saved: dict, current: dict) -> bool | None:
    # Explicit null means detached. A legacy short name cannot establish identity.
    if "branch_ref" not in saved or not valid_branch_ref(saved["branch_ref"]):
        return None
    return saved["branch_ref"] != current["branch_ref"]


def compare_snapshot(root: Path, saved: dict | None) -> tuple[dict, list[str], list[str], bool | None]:
    """Return the current snapshot, file changes, details and drift (None if unknown)."""
    current = snapshot(root)
    if saved is None:
        return current, [], [], None

    metadata = []
    if saved.get("head") and saved["head"] != current["head"]:
        metadata.append("提交已变化")
    branch_drift = branch_changed(saved, current)
    if branch_drift:
        metadata.append("分支已变化")
    if saved.get("index") and saved["index"] != current["index"]:
        metadata.append("暂存区已变化")
    oldfiles, newfiles = saved.get("files"), current["files"]
    changed = []
    if isinstance(oldfiles, dict):
        changed = sorted(n for n in set(oldfiles) | set(newfiles) if oldfiles.get(n) != newfiles.get(n))

    drift = bool(metadata or changed)
    if branch_drift is None:
        metadata.append("无法确认保存时的分支身份，请重新保存交接并重新记录验证命令。")
        if not drift:
            drift = None
    elif not drift and (not isinstance(oldfiles, dict) or not saved.get("head") or not saved.get("index")
                        or saved.get("fingerprint") != current["fingerprint"]):
        metadata.append("快照信息不完整，无法确认是否变化。")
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
    print(f"目标（自述，未验证）：{data['goal']}\n下一步（自述，未验证）：{data['next_action']}")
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
        fresh = rec.get("fingerprint") == current["fingerprint"] and rec.get("changed_during_run") is False
        state = "通过" if rec.get("exit_code") == 0 else "失败"
        freshness = "对应当前快照" if fresh else "可能过期或执行期间文件变化"
        print(f"- {shlex.join(rec['command'])}: {state}（退出码 {rec['exit_code']}；{freshness}；{rec['recorded_at']}）")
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
