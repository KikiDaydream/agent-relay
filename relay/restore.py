"""Preview a kept self-report or conditionally save it as the working draft."""

from argparse import Namespace
from pathlib import Path
import sys

from . import cli, history
from .doctor import _validate_checkpoint


def _expected_revision(args: Namespace) -> str | None:
    if args.apply == 0 and args.if_revision is None:
        return None
    if args.apply != 1 or not args.if_revision or len(args.if_revision) != 1:
        raise cli.RelayError("确认恢复时须同时指定 --apply 和 --if-revision，各一次。")
    revision = args.if_revision[0]
    if revision == "missing" or not cli.REVISION_PATTERN.fullmatch(revision):
        raise cli.RelayError("--if-revision 需要预览时的 64 位小写十六进制文件版本。")
    return revision


def restore(root: Path, args: Namespace) -> int:
    expected = _expected_revision(args)
    try:
        history._check_path(root)
        data, revision = cli.load_versioned(root)
        if expected is not None and revision != expected:
            raise cli.StaleCheckpoint("交接记录已被修改。")
        # doctor runs validate_history on this generation. Never reopen the
        # checkpoint to pair another generation's entry with this revision.
        _validate_checkpoint(data)
        entry = history.resolve_version(data.get("handoff_history", []), args.version)
        fields = entry["self_reported"]
        if expected is None:
            cli.print_text(
                f"只读预览 {entry['version']}  {entry['saved_at']}（自述，未验证）\n"
                f"目标：{fields['goal']!r}\n下一步：{fields['next_action']!r}\n"
                f"已完成：{fields['done']!r}\n阻碍：{fields['blockers']!r}\n"
                f"当前交接文件 revision：{revision}\n"
                "恢复会替换以上四项，空列表会清空对应字段。当前草稿不会自动留存。\n"
                "确认后用同一版本加上 --apply --if-revision 和本次预览的 revision。"
            )
            return 0

        # The revision covers the entire file, including the selected entry.
        # save rechecks it under the write lock after taking the Git snapshot.
        draft = Namespace(goal=fields["goal"], next_action=fields["next_action"],
                          done=fields["done"], blocker=fields["blockers"], restored_version=entry["version"])
        return cli.save(root, draft, expected_revision=expected)
    except cli.StaleCheckpoint as exc:
        cli.print_text(f"relay: {exc}未恢复，请重新预览并核对当前草稿。", file=sys.stderr)
        return 3
    except RecursionError as exc:
        raise cli.RelayError("交接记录嵌套过深，无法恢复。") from exc
