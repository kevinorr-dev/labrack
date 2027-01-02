"""gate/run.py as a program, on small gates in a temporary directory."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUN = Path(__file__).resolve().parents[1] / "run.py"


class Run(unittest.TestCase):
    def gate(self, body, tier="unit"):
        """Run a gate whose only test has this body."""
        with tempfile.TemporaryDirectory() as temp:
            gate = Path(temp) / "gate"
            for name in {tier, "proofs"}:
                (gate / name).mkdir(parents=True)
            (gate / "proofs/active").touch()
            shutil.copy(RUN, gate)
            (gate / tier / "test-it.py").write_text(
                "import os, socket, subprocess, sys, unittest\n"
                f"class It(unittest.TestCase):\n    def test_it(self):\n        {body}\n")
            return subprocess.run([sys.executable, str(gate / "run.py")], capture_output=True, text=True,
                                  input="typed\n", env={**os.environ, "LABRACK_LAB_DIR": "/private"})

    def test_exit_status_says_whether_tests_passed(self):
        self.assertEqual(self.gate("pass").returncode, 0)
        self.assertEqual(self.gate("self.fail()").returncode, 1)

    def test_a_unit_test_cannot_reach_outside_even_when_it_hides_the_error(self):
        for call in ("subprocess.run(['true'])", "os.system('true')",
                     "socket.create_connection(('127.0.0.1', 9), 1)"):
            with self.subTest(call):
                done = self.gate(f"\n        try: {call}\n        except Exception: pass")
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("reached outside the process in", done.stderr)

    def test_an_integration_test_can_start_a_program(self):
        done = self.gate("subprocess.run(['true'], check=True)", "integration")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_no_test_is_told_where_the_lab_is(self):
        done = self.gate("self.assertNotIn('LABRACK_LAB_DIR', os.environ)", "integration")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_no_test_reads_what_is_typed(self):
        done = self.gate("self.assertEqual(sys.stdin.read(), '')")
        self.assertEqual(done.returncode, 0, done.stderr)
