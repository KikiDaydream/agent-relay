import unittest


class WorkflowProbe(unittest.TestCase):
    def test_intentional_failure(self):
        self.assertEqual(4, 5)
