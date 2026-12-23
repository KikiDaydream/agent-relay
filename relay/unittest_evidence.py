"""A private, single-run channel for the opt-in unittest runner."""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import re
import struct
import tempfile


REPORT_ENV = "_RELAY_UNITTEST_REPORT"
REPORT = struct.Struct("!4s4I")
MAGIC = b"UT01"
FIELDS = ("ran", "passed", "skipped", "problems")


def _runner_interpreter(command: list[str]) -> str | None:
    """Distinguish other commands (None) from ambiguous runner invocations ('')."""
    executable = Path(command[0])
    launcher = re.fullmatch(r"py(?:\.exe)?", executable.name, re.I)
    if not launcher and not re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", executable.name, re.I):
        return None
    args = command[1:]
    if launcher and args and re.fullmatch(r"-3(?:\.\d+)?", args[0]):
        args = args[1:]
    if args[:1] == ["-B"]:
        args = args[1:]
    if args[:2] != ["-m", "relay.unittest_runner"]:
        return None
    # On Windows an unqualified python can select the base interpreter even
    # with a venv first on PATH. Resolving symlinks can bypass a POSIX venv.
    return command[0] if not launcher and executable.is_absolute() else ""


@contextmanager
def capture(command: list[str]):
    interpreter = _runner_interpreter(command)
    if interpreter is None:
        yield {}, None
        return
    if not interpreter:
        raise ValueError("relay.unittest_runner 需要目标 Python 解释器的绝对路径，不能使用裸命令或 py 启动器。")

    # Keep the original descriptor. Never reopen a path supplied by a test or look
    # for leftover reports. delete=False allows a second open on Windows.
    report = tempfile.NamedTemporaryFile(delete=False)
    try:
        with report:
            yield {"env": {**os.environ, REPORT_ENV: report.name}}, report
    finally:
        # A cleanup error must not mask an interrupt or discard the child's exit.
        with suppress(OSError):
            Path(report.name).unlink()


def read_counts(report) -> dict | None:
    try:
        raw = report.read(REPORT.size + 1)
    except OSError:
        return None
    if len(raw) != REPORT.size:
        return None
    magic, *counts = REPORT.unpack(raw)
    return dict(zip(FIELDS, counts)) if magic == MAGIC else None


def summary(record: dict, current: bool) -> dict:
    """Recheck counts against the command, exit and snapshot on every read."""
    interpreter = _runner_interpreter(record["command"])
    if interpreter is None and "unittest" not in record:
        return {}
    unknown = {"unittest": {"status": "unknown"}}
    counts = record.get("unittest")
    if (not interpreter or not current or "cwd" not in record or not isinstance(counts, dict)
            or counts.keys() != set(FIELDS)
            or not all(type(n) is int and 0 <= n <= 0xFFFFFFFF for n in counts.values())):
        return unknown
    ran, passed, skipped, problems = (counts[key] for key in FIELDS)
    code = record["exit_code"]
    if passed + skipped > ran:
        return unknown
    if problems:
        # Fixture errors can occur before startTest, with no cases counted.
        if code != 1 and not (code == 5 and ran == 0):
            return unknown
        status = "failed"
    elif passed + skipped != ran:
        return unknown
    elif ran == 0 and code in (0, 5):
        status = "no_tests"
    elif code != 0:
        return unknown
    elif passed == 0:
        status = "all_skipped"
    else:
        status = "partial" if skipped else "passed"
    return {"unittest": {"status": status, **counts}}


def describe(entry: dict) -> str:
    if "unittest" not in entry:
        return ""
    tests = entry["unittest"]
    if tests["status"] == "unknown":
        return "unittest 结果未知"
    label = {"no_tests": "零用例", "all_skipped": "全部跳过", "partial": "部分跳过",
             "passed": "通过", "failed": "失败"}[tests["status"]]
    return (f"unittest {label}（计入 {tests['ran']}，成功 {tests['passed']}，"
            f"跳过 {tests['skipped']}，问题 {tests['problems']}）")
