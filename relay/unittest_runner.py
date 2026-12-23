"""Run unittest normally and return only completed case counts to relay record."""

import os
import unittest

from .unittest_evidence import MAGIC, REPORT, REPORT_ENV


class _Result(unittest.TextTestResult):
    passed = 0
    case_skips = 0
    active = None

    def startTest(self, test):
        self.active = test
        super().startTest(test)

    def stopTest(self, test):
        self.active = None
        super().stopTest(test)

    def addSuccess(self, test):
        self.passed += 1
        super().addSuccess(test)

    def addSkip(self, test, reason):
        # unittest also reports fixture and subtest skips outside the case count.
        if test is self.active:
            self.case_skips += 1
        super().addSkip(test, reason)


class _Runner(unittest.TextTestRunner):
    resultclass = _Result
    report_path = None

    def run(self, test):
        result = super().run(test)
        problems = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
        if (self.report_path and not result.expectedFailures and result.case_skips == len(result.skipped)
                and (problems or not result.shouldStop)):
            try:
                with open(self.report_path, "r+b") as report:
                    report.write(REPORT.pack(MAGIC, result.testsRun, result.passed, result.case_skips, problems))
            except OSError:
                # A missing report means unknown. Leave the native unittest exit code intact.
                pass
        return result


if __name__ == "__main__":
    # Do not pass the channel to nested commands started by the tests.
    _Runner.report_path = os.environ.pop(REPORT_ENV, None)
    unittest.main(module=None, testRunner=_Runner)
