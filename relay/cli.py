from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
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
    branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).decode("utf-8", "replace").strip() or "(detached)"
    core = {"branch": branch, "head": head_proc.stdout.decode("ascii").strip(), "index": sha(b"\0".join(index_records)), "files": paths}
    core["fingerprint"] = sha(json.dumps(core, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode())
    return core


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
    resume_parser = sub.add_parser("resume", help="显示交接和 Git 状态变化")
    resume_parser.add_argument("--json", action="store_true", help="输出结构化交接数据")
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
    saved = data["snapshot"]
    current = snapshot(root)
    oldfiles, newfiles = saved.get("files", {}), current["files"]
    changed = sorted(n for n in set(oldfiles) | set(newfiles) if oldfiles.get(n) != newfiles.get(n))
    if as_json:
        records = []
        for rec in data["records"]:
            if type(rec.get("exit_code")) is not int:
                raise RelayError("交接记录中的命令退出码无效。")
            if "changed_during_run" in rec and rec["changed_during_run"] is not None and type(rec["changed_during_run"]) is not bool:
                raise RelayError("交接记录中的执行期间变化标记无效。")
            records.append({"command": rec["command"], "exit_code": rec["exit_code"],
                            "recorded_at": rec["recorded_at"], **record_freshness(rec, current)})
        result = {"schema_version": 1, "saved_at": data.get("saved_at"),
                  "self_reported": {"goal": data["goal"], "next_action": data["next_action"],
                                    "done": data.get("done_claims", []), "blockers": data.get("blockers", [])},
                  "git": {"branch": current["branch"], "head": current["head"],
                          "drifted": current["fingerprint"] != saved.get("fingerprint"),
                          "branch_changed": saved.get("branch") != current["branch"],
                          "head_changed": saved.get("head") != current["head"],
                          "index_changed": saved.get("index") != current["index"],
                          "changed_files": changed}, "records": records}
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
        return 0
    print("# Agent Relay 交接\n")
    print(f"目标（自述，未验证）：{data['goal']}\n下一步（自述，未验证）：{data['next_action']}")
    for title, key in (("已完成（自述，未验证）", "done_claims"), ("阻碍（自述，未验证）", "blockers")):
        print(f"\n{title}：")
        for value in data.get(key, []):
            print(f"- {value}")
        if not data.get(key):
            print("- 未提供")
    print(f"\nGit：{current['branch']} @ {current['head'][:12]}")
    drift = current["fingerprint"] != saved.get("fingerprint")
    print("相对保存时：" + ("已变化" if drift else "未发现变化"))
    if saved.get("head") != current["head"]:
        print("- 提交已变化")
    if saved.get("branch") != current["branch"]:
        print("- 分支已变化")
    if saved.get("index") != current["index"]:
        print("- 暂存区已变化")
    for name in changed:
        print(f"- 文件变化：{name}")
    print("\n命令记录（未重新执行）：")
    for rec in data["records"]:
        state = "通过" if rec.get("exit_code") == 0 else "失败"
        freshness = describe_record_freshness(rec, current)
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
        return resume(root, as_json=args.json)
    except RelayError as exc:
        print(f"relay: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"relay: 无法完成操作：{exc}", file=sys.stderr)
        return 2
