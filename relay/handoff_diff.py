"""Compare only the changed parts of two retained self-reports."""

from collections import defaultdict, deque
from pathlib import Path

from .cli import print_text
from .history import load_history, resolve_version


def _lines(text: str) -> list[str]:
    # Trim outer blank lines, but don't strip indentation just because a
    # deletion or reorder made an otherwise unchanged line the first one.
    lines = []
    for line in text.rstrip().split("\n"):
        line = line.rstrip()
        if line or lines:
            lines.append(line)
    return lines


def _items(values: list[str]) -> list[str]:
    return [text.replace("\r\n", "\n") for item in values if (text := item.strip())]


def _line_changes(before: str, after: str) -> list[str]:
    left, right = _lines(before), _lines(after)
    # Both scalar fields are nonblank by history validation. Prefer exact
    # matches elsewhere over treating a move as a change in leading padding.
    a, b = left[0], right[0]
    if (a != b and a.lstrip() == b.lstrip()
            and left.count(a) > right.count(a) and right.count(b) > left.count(b)):
        left[0] = b
    return _changes(left, right)


def _extras(short: list[str], long: list[str], sign: str) -> list[str] | None:
    """Prefer a pure insertion/deletion when repeated items allow one."""
    matched = 0
    extra = []
    for index, item in enumerate(long, 1):
        if matched < len(short) and item == short[matched]:
            matched += 1
        else:
            extra.append(f"{sign} [{index}] {item!r}")
    return extra if matched == len(short) else None


def _order(indices: list[int]) -> str:
    """Show inclusive runs in either direction. Each source index occurs once."""
    parts = []
    start = 0
    while start < len(indices):
        end = start
        while end + 1 < len(indices) and abs(indices[end + 1] - indices[end]) == 1:
            end += 1
        if end - start >= 3:
            parts.append(f"{indices[start]}..{indices[end]}")
        else:
            parts.extend(map(str, indices[start:end + 1]))
        start = end + 1
    return ", ".join(parts)


def _changes(before: list[str], after: list[str]) -> list[str]:
    if before == after:
        return []
    if len(before) != len(after):
        extra = _extras(before, after, "+") if len(before) < len(after) else _extras(after, before, "-")
        if extra is not None:
            return extra

    # For mixed edits pair equal occurrences in order. Queues keep repeated
    # lines linear even for a near-limit handoff.
    positions = defaultdict(deque)
    for index, item in enumerate(before, 1):
        positions[item].append(index)

    shared = []
    added = []
    for index, item in enumerate(after, 1):
        if positions[item]:
            shared.append(positions[item].popleft())
        else:
            added.append(f"+ [{index}] {item!r}")

    matched = set(shared)
    removed = [f"- [{index}] {item!r}" for index, item in enumerate(before, 1) if index not in matched]
    changes = removed + added
    if any(a > b for a, b in zip(shared, shared[1:])):
        changes.append("  共同项顺序变化，按目标版本排列的原序号为 " + _order(shared))
    return changes


def diff(root: Path, before: str, after: str) -> int:
    entries = load_history(root)
    left = resolve_version(entries, before)["self_reported"]
    right = resolve_version(entries, after)["self_reported"]
    lines = []
    for field, label in (("goal", "目标"), ("done", "已完成"), ("blockers", "阻碍"), ("next_action", "下一步")):
        if field in ("goal", "next_action"):
            changes = _line_changes(left[field], right[field])
        else:
            changes = _changes(_items(left[field]), _items(right[field]))
        if changes:
            lines.extend([label, *changes])
    if not lines:
        lines.append("未发现自述变化。")
    print_text("\n".join(["交接自述差异（未验证）", f"--- {before}", f"+++ {after}", *lines]))
    return 0
