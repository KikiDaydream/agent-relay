"""Read-only diagnostics for a repository and its local checkpoint."""

import json
from pathlib import Path
import sys

from .cli import RelayError, load, path_for, snapshot


def doctor(root: Path, as_json: bool = False) -> int:
    checks = []
    try:
        state = snapshot(root)
        checks.append({"name": "git", "status": "ok", "detail": f"{state['branch']} @ {state['head'][:12]}"})
    except (RelayError, OSError, ValueError) as exc:
        checks.append({"name": "git", "status": "error", "detail": str(exc)})
    try:
        data = load(root, required=False)
        if data is None:
            checks.append({"name": "checkpoint", "status": "not_created", "detail": "尚未保存交接；首次使用请运行 relay save。"})
        else:
            for key in ("goal", "next_action"):
                if not isinstance(data.get(key), str) or not data[key].strip():
                    raise RelayError(f"交接记录缺少有效字段：{key}")
            for key in ("branch", "head", "index", "fingerprint"):
                if not isinstance(data["snapshot"].get(key), str):
                    raise RelayError(f"Git 快照缺少有效字段：{key}")
            if not isinstance(data["snapshot"].get("files"), dict):
                raise RelayError("Git 快照文件列表无效。")
            for rec in data["records"]:
                if (not isinstance(rec, dict) or not isinstance(rec.get("command"), list)
                    or not all(isinstance(arg, str) for arg in rec["command"])
                    or not isinstance(rec.get("exit_code"), int) or not isinstance(rec.get("recorded_at"), str)):
                    raise RelayError("交接记录中存在格式无效的命令记录。")
            checks.append({"name": "checkpoint", "status": "ok", "detail": str(path_for(root))})
    except (RelayError, OSError, ValueError, TypeError) as exc:
        checks.append({"name": "checkpoint", "status": "error", "detail": str(exc)})
    healthy = all(check["status"] != "error" for check in checks)
    report = {"healthy": healthy, "repository": str(root), "python": sys.version.split()[0], "checks": checks}
    if as_json:
        print(json.dumps(report, ensure_ascii=True))
    else:
        print(f"Agent Relay 诊断 · {root}")
        print(f"Python: {report['python']}")
        for check in checks:
            print(f"{check['name']}: {check['status']} — {check['detail']}")
        print("诊断仅检查当前环境和记录格式，不代表测试已通过。")
    return 0 if healthy else 1
