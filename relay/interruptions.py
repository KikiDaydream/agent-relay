"""Evidence that a later record attempt was interrupted after launch."""

from pathlib import Path

UNMARKED_WARNING = "无法排除另一次运行的成功仍显示为有效。请勿沿用旧结果。"


def valid_interruptions(record: dict) -> bool:
    if "interruptions" not in record:
        return True
    items = record["interruptions"]
    if not isinstance(items, list) or not items:
        return False
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"interrupted_at", "observed_exit_code"}:
            return False
        when = item["interrupted_at"]
        code = item["observed_exit_code"]
        if not isinstance(when, str) or not when.strip() or not when.isprintable():
            return False
        if code is not None and type(code) is not int:
            return False
    return True


def describe_interruption(record: dict) -> str:
    last = record["interruptions"][-1]
    code = last["observed_exit_code"]
    status = "退出码未知，命令可能仍在运行" if code is None else f"观察到退出码 {code}"
    return f"后续记录中断（{last['interrupted_at']}，{status}），不能沿用原结果"


def mark_interruption(root: Path, revision: str, command: list[str], cwd: str,
                      exit_code: int | None, here) -> str:
    """Best effort only. Never wait for a competing writer while handling Ctrl+C."""
    from . import cli

    try:
        cli._check_here(root, here)
        path = cli.path_for(root)
        if path.is_symlink() or not path.is_file():
            return "交接文件已变化，未追加中断标记。" + UNMARKED_WARNING
        with cli._locked_checkpoint(root, blocking=False) as (data, current):
            # A changed version could even be our own successful os.replace.
            if current != revision:
                return "交接版本已变化，未追加中断标记。" + UNMARKED_WARNING
            for record in reversed(data["records"]):
                if (isinstance(record, dict) and record.get("command") == command
                        and record.get("cwd", ".") == cwd):
                    if not valid_interruptions(record):
                        return "原中断标记无效，未覆盖。" + UNMARKED_WARNING
                    record.setdefault("interruptions", []).append(
                        {"interrupted_at": cli.now(), "observed_exit_code": exit_code})
                    cli._write_checkpoint(root, data)
                    return "已在上次结果旁标明本次中断。"
    except (Exception, KeyboardInterrupt) as exc:
        # Includes errors releasing the lock after replacement. The original
        # interrupt must propagate even if writing this annotation also failed.
        return f"无法确认中断标记是否已写入：{exc}。" + UNMARKED_WARNING
    return ""
