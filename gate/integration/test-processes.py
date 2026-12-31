"""What the kernel knows of other processes: the lock on a directory, who is alive, and what a killed run left."""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from labrack import state


class Processes(unittest.TestCase):
    def start(self, *command, **options):
        child = subprocess.Popen(command, **options)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def test_a_lock_is_one_process_s_and_leaves_no_file(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        code = ("import sys; sys.path.insert(0, sys.argv[1])\nfrom labrack import state\n"
                "with state.locked(sys.argv[2]):\n    print('in', flush=True); sys.stdin.read()")
        modules = str(Path(state.__file__).parents[1])
        child = self.start(sys.executable, "-B", "-c", code, modules, directory, stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE)
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.stdout.close)
        child.stdout.readline()
        entered = threading.Event()

        def enter():
            with state.locked(directory):
                entered.set()
        threading.Thread(target=enter, daemon=True).start()
        self.assertFalse(entered.wait(0.3))
        child.kill()
        self.assertTrue(entered.wait(5), "a killed process kept its lock")
        self.assertEqual(os.listdir(directory), [])

    def test_an_operation_ends_with_its_process(self):
        child = self.start("sleep", "60")
        operation = {"owner": {**state.owner(), "pid": child.pid, "started": state._started(child.pid)}}
        self.assertTrue(state.is_active(operation))
        child.kill()
        child.wait()
        self.assertFalse(state.is_active(operation))

    def test_orphans_end(self):
        orphan = self.start("sh", "-c", "sleep 60; :", env={**os.environ, state.MARK: "one"}, start_new_session=True)
        other = self.start("sleep", "60", env={**os.environ, state.MARK: "other"})
        state.kill_orphans("one")
        self.assertEqual(orphan.wait(5), -9)
        self.assertIsNone(other.poll())
