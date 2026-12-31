"""Which tests gate/run.py picks, from plain lists of names."""
import unittest

from run import plan


class Plan(unittest.TestCase):
    def test_runs_unit_integration_and_listed_proofs(self):
        found = ["unit/test-a.py", "integration/test-b.py", "proofs/issue-1/test-c.py", "proofs/issue-2/test-d.py"]
        active = ["# a comment", "", " proofs/issue-2/test-d.py ", "proofs/issue-2/test-d.py"]
        self.assertEqual(plan(found, active),
                         (["unit/test-a.py"], ["integration/test-b.py", "proofs/issue-2/test-d.py"], []))

    def test_refuses_a_test_outside_the_tiers(self):
        for name in ("test-a.py", "fake/test-a.py"):
            with self.subTest(name):
                self.assertIn(f"gate/{name}", "".join(plan([name], [])[2]))

    def test_refuses_an_active_line_that_is_no_proof(self):
        for line in ("proofs/issue-1/test-gone.py", "unit/test-a.py", "../test-a.py"):
            with self.subTest(line):
                self.assertIn(line, "".join(plan(["unit/test-a.py"], [line])[2]))
