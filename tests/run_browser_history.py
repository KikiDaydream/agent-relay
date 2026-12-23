"""Run browser regressions and require a real pass for each existing case."""

from pathlib import Path
import sys
import unittest


REQUIRED = {
    "browser_history.HistoryTests.test_back_after_leaving",
    "browser_history.HistoryTests.test_back_after_save",
    "browser_history.HistoryTests.test_back_with_page_cache_enabled",
    "browser_history.HistoryTests.test_correct_conflict_after_validation_error",
    "browser_history.HistoryTests.test_oversize_stays_editable_through_exact_boundary_and_conflict",
    "browser_history.HistoryTests.test_write_lock_error_preserves_stale_draft_for_review_and_resubmit",
}


class HistoryResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.missing = REQUIRED.copy()

    def addSuccess(self, test):
        super().addSuccess(test)
        self.missing.discard(test.id())


if __name__ == "__main__":
    tests = Path(__file__).resolve().parent
    sys.path.insert(0, str(tests.parent))
    suite = unittest.TestLoader().discover(str(tests), pattern="browser_history.py")
    result = unittest.TextTestRunner(verbosity=2, resultclass=HistoryResult).run(suite)
    if result.missing:
        print("Required browser tests did not pass:", *sorted(result.missing), sep="\n  ", file=sys.stderr)
    sys.exit(0 if result.wasSuccessful() and not result.missing else 1)
